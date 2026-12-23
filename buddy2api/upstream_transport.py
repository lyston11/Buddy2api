"""上游出站兜底：直连建连失败时，换本机代理重发一次。

排障背景（2026-09-24）：本机到 www.workbuddy.ai（43.160.158.125:443）的 TCP 建连会
成串黑洞 —— 实测连续 60 次 SYN 全部超时、curl 直连返回 000，而同时段 DNS 正常
（p50 3ms）、国内站 p50 0.02s、github 正常。网关日志里的表现就是成串
`[upstream_disconnect] ConnectTimeout` 502（当日 313 条）。同一时刻系统代理
（Clash Verge 写在 Wi-Fi 上的 127.0.0.1:7897）那条出口是通的 —— 用户手动开
WorkBuddy 客户端走的正是它。

所以这里给聊天转发加一层兜底：**直连建连失败**时，换本机代理重发同一个请求。

为什么只兜「建连」：请求体是 bytes（httpx.ByteStream），可以安全重发；一旦上游已经
回包就不能重试 —— 流式正文可能已经下发给客户端，重发会重复执行工具调用。建连类失败
发生在拿到响应之前，所以是安全的。

代理地址候选（都不写死端口，端口常变）：
1. `CB_GATEWAY_UPSTREAM_PROXY`：显式配置；
2. `CODEBUDDY_SERVICE_PROXY_URL`：WorkBuddy 桌面端自己写的服务代理；
3. 系统代理（macOS `scutil --proxy`）。

三者都没有时不做兜底，行为与以前完全一致。

国际站默认一律走代理（2026-09-27）：本机直连出口是运营商 IP，而代理出口在海外。
多个国际版账号在直连出口下被上游按账号拒绝（403 + code 11140，官方客户端同样报错），
逐项排除请求体/模型/token/指纹头后，出站 IP 是唯一未被排除的变量。见 `transport_for`。
用 `CB_GATEWAY_INTL_PROXY=off` 可关掉，退回原来的「直连优先」。
"""

from __future__ import annotations

import os
import ssl
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Optional
import ctypes
import ctypes.util
import struct

import httpx

import buddy2api.sites as sites

EXPLICIT_PROXY_VAR = "CB_GATEWAY_UPSTREAM_PROXY"
CLIENT_PROXY_VAR = "CODEBUDDY_SERVICE_PROXY_URL"
# 国际站出站代理开关：设为 off/none/false/0 时退回原来的「直连优先」。
INTL_PROXY_DISABLED_VAR = "CB_GATEWAY_INTL_PROXY"
_DISABLED_VALUES = {"off", "none", "false", "0", ""}

# 建连类失败。注意 httpx 的 ConnectTimeout 继承 TimeoutException 而**不是** ConnectError，
# 两个都要接；ReadTimeout/WriteTimeout 不在此列（那是拿到连接之后的事）。
CONNECT_FAILURES = (httpx.ConnectError, httpx.ConnectTimeout)

# 官方客户端的 TLS 参数（2026-12-23 复测）。
#
# 发 `/v2/chat/completions` 的是内置 CLI：axios + `https.Agent({keepAlive:true,
# keepAliveMsecs:2000})`，即 **Node + OpenSSL**、只走 HTTP/1.1，没有 ALPN 扩展。
# 客户端自带的 Node 运行时现在落在 WorkBuddy 的 binaries 目录里
# （Windows 上 `%USERPROFILE%/.workbuddy/binaries/node/versions/22.23.4-6/node.exe`，
# v22.23.4 / OpenSSL 3.5.9）；下面这串就是它的 `tls.DEFAULT_CIPHERS` 原文。
#
# 实测（抓 ClientHello 算 JA3，带 SNI 的真实握手）：
#   - 官方 Node v22.23.4：`2ac9eae9a20a38f37e5ef7dc09ad4b8f`
#     （扩展集：65281, 0, 11, 10, 35, 22, 23, 13, 43, 45, 51 —— 没有 27）；
#   - 本项目的 Python（OpenSSL 3.5.6+）默认会多带 27（compress_certificate），
#     且旧基准 `46648fde…` 是「不带 SNI」时才算出来的值，两者都不是真客户端形态。
# 所以这里除了 cipher 串/no-ALPN 之外，还要把 OpenSSL 3.5+ 的 compress_certificate
# 扩展关掉，并让自检用带 SNI 的握手去比 `NODE_JA3_MD5`。
NODE_DEFAULT_CIPHERS = (
    "TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256:TLS_AES_128_GCM_SHA256:"
    "ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES128-GCM-SHA256:"
    "ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-AES256-GCM-SHA384:"
    "DHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-SHA256:DHE-RSA-AES128-SHA256:"
    "ECDHE-RSA-AES256-SHA384:DHE-RSA-AES256-SHA384:ECDHE-RSA-AES256-SHA256:"
    "DHE-RSA-AES256-SHA256:HIGH:!aNULL:!eNULL:!EXPORT:!DES:!RC4:!MD5:!PSK:!SRP:!CAMELLIA"
)

# 官方 Node v22.23.4（OpenSSL 3.5.9）在**带 SNI** 的真实握手下的 JA3 指纹，作为
# 启动自检与探针的基准线。
NODE_JA3_MD5 = "2ac9eae9a20a38f37e5ef7dc09ad4b8f"


class _NoAlpnContext(ssl.SSLContext):
    """对齐官方 Node 运行时的 TLS 上下文：cipher 串、无 ALPN、无 compress_certificate。

    httpcore 在建连时一定会调 `ssl_context.set_alpn_protocols(["http/1.1"])`，
    而 Node 的 `https.Agent` 不带 ALPNProtocols —— 握手包里多一个 ALPN 扩展
    （JA3 里多一个 16）就是「这不是 Node 客户端」的直接证据。这里把该调用变
    no-op，保住 JA3。
    """

    def set_alpn_protocols(self, protocols) -> None:  # noqa: D401 - 故意空实现
        return None


def _disable_cert_compression(context: ssl.SSLContext) -> bool:
    """让 ClientHello 不带 compress_certificate(27) 扩展（OpenSSL 3.5+ 默认会发）。

    官方客户端的 Node/OpenSSL 3.5.9 不发这个扩展；CPython 的 ssl 模块没有把它
    暴露成开关，只能通过 libssl 的 `SSL_CTX_set1_cert_comp_preference(ctx, NULL, 0)`
    关掉。拿 `SSL_CTX*` 靠的是 CPython `_ssl._SSLContext` 的固定布局
    （PyObject_HEAD 之后紧跟 `SSL_CTX *`）。任何一步失败都返回 False（不抛异常），
    指纹对不对由启动自检报出来。
    """
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("ssl") or "libssl.so.3")
        setter = lib.SSL_CTX_set1_cert_comp_preference
    except (OSError, AttributeError):
        return False
    setter.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    setter.restype = ctypes.c_int
    try:
        raw = ctypes.c_void_p.from_address(
            id(context) + 2 * struct.calcsize("P")
        ).value
        if not raw:
            return False
        return bool(setter(raw, None, 0))
    except Exception:  # pragma: no cover - 拿不到指针就不关，交给自检
        return False


def build_ssl_context(verify: bool = True) -> ssl.SSLContext:
    """造一个与官方客户端运行时同指纹的 TLS 上下文（cipher 串 + 无 ALPN + 无压缩证书扩展）。

    `verify=False` 只给离线探针/测试用（对端是本地自签证书）。
    """
    context = _NoAlpnContext(ssl.PROTOCOL_TLS_CLIENT)
    if verify:
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        # load_default_certs 认 SSL_CERT_FILE / SSL_CERT_DIR，与 httpx 默认行为一致
        context.load_default_certs()
    else:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    context.set_ciphers(NODE_DEFAULT_CIPHERS)
    _disable_cert_compression(context)
    return context


@lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """出站统一使用的 TLS 上下文（校验对端证书）。"""
    return build_ssl_context(True)

# 同一代理的兜底日志最多每分钟一行：故障窗口里每个请求都会触发，不节流会刷屏。
_REPORT_INTERVAL_SECONDS = 60.0
_last_report_at = 0.0
_fallback_count = 0

_system_proxy_cache: Optional[list[str]] = None


def fallback_count() -> int:
    """累计触发过多少次「直连失败 → 走代理」。"""
    return _fallback_count


def _scutil_value(text: str, key: str) -> str:
    prefix = f"{key} : "
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return ""


def _system_proxies() -> list[str]:
    """macOS 系统代理（Clash 这类工具会写在这里）。非 macOS 或读不到时返回空列表。"""
    global _system_proxy_cache
    if _system_proxy_cache is not None:
        return _system_proxy_cache
    found: list[str] = []
    try:
        completed = subprocess.run(
            ["scutil", "--proxy"], capture_output=True, text=True, timeout=5
        )
        text = completed.stdout
    except (OSError, subprocess.SubprocessError):
        text = ""
    for kind in ("HTTPS", "HTTP"):
        if f"{kind}Enable : 1" not in text:
            continue
        host = _scutil_value(text, f"{kind}Proxy")
        port = _scutil_value(text, f"{kind}Port")
        if host and port:
            found.append(f"http://{host}:{port}")
    _system_proxy_cache = list(dict.fromkeys(found))
    return _system_proxy_cache


def proxy_for_retry() -> Optional[str]:
    """直连失败时用来兜底的代理地址；没有可用候选时返回 None。"""
    for candidate in (
        os.environ.get(EXPLICIT_PROXY_VAR, "").strip(),
        os.environ.get(CLIENT_PROXY_VAR, "").strip(),
        *_system_proxies(),
    ):
        if candidate:
            return candidate
    return None


def intl_proxy_enabled() -> bool:
    """国际站是否强制走代理（默认是，可用 CB_GATEWAY_INTL_PROXY 关闭）。"""
    value = os.environ.get(INTL_PROXY_DISABLED_VAR)
    if value is None:
        return True
    return value.strip().lower() not in _DISABLED_VALUES


def report_fallback(proxy: str, exc: BaseException) -> None:
    """记录一次兜底（节流到每分钟一行）。"""
    global _last_report_at, _fallback_count
    _fallback_count += 1
    now = time.monotonic()
    if now - _last_report_at < _REPORT_INTERVAL_SECONDS:
        return
    _last_report_at = now
    print(
        f"[upstream] 直连建连失败（{type(exc).__name__}: {exc}），改用代理重试: {proxy}",
        file=sys.stderr,
    )


class FallbackTransport(httpx.AsyncBaseTransport):
    """直连优先；建连失败时改用代理把同一个请求重发一次。

    放在传输层而不是客户端层，是为了让「新建一个 AsyncClient」的写法保持不变 ——
    聊天转发的流式与非流式两条路径都只是换了个 transport。
    """

    def __init__(self, direct: httpx.AsyncBaseTransport, proxy: str):
        self._direct = direct
        self._proxy = proxy
        self._proxy_transport: Optional[httpx.AsyncBaseTransport] = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._direct.handle_async_request(request)
        except CONNECT_FAILURES as exc:
            report_fallback(self._proxy, exc)
        if self._proxy_transport is None:
            self._proxy_transport = httpx.AsyncHTTPTransport(
                proxy=self._proxy, verify=ssl_context()
            )
        return await self._proxy_transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._direct.aclose()
        if self._proxy_transport is not None:
            await self._proxy_transport.aclose()


def direct_transport() -> httpx.AsyncHTTPTransport:
    """直连传输层（TLS 指纹对齐官方客户端）。"""
    return httpx.AsyncHTTPTransport(verify=ssl_context())


def tls_fingerprint_for(server_hostname: Optional[str]) -> str:
    """给指定 SNI（None = 不发 SNI）算当前 TLS 上下文会发出的 JA3 md5（纯内存）。"""
    import buddy2api.wire_probe as wire_probe

    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    context = ssl_context()
    obj = context.wrap_bio(
        incoming, outgoing, server_side=False, server_hostname=server_hostname
    )
    try:
        obj.do_handshake()
    except ssl.SSLWantReadError:
        pass
    return wire_probe.ja3(outgoing.read())["ja3_md5"]


def tls_fingerprint_md5(server_hostname: str = "www.workbuddy.cn") -> str:
    """现算当前解释器/OpenSSL 组合下真实握手（**带 SNI**）的 JA3 md5（纯内存，不联网）。

    基准 `NODE_JA3_MD5` 是官方 Node 运行时带 SNI 的握手算出来的；不带 SNI 时的
    JA3（少一个扩展 0）与它不同，不能拿来比。自检、探针、测试都走这一条。
    """
    return tls_fingerprint_for(server_hostname)


def tls_fingerprint_ok() -> bool:
    """JA3 是否与官方客户端运行时一致。"""
    try:
        return tls_fingerprint_md5() == NODE_JA3_MD5
    except Exception:  # pragma: no cover - 自检不能拖垮启动
        return False


def fingerprint_warning() -> Optional[str]:
    """启动时该打的指纹告警（一致就返回 None）。"""
    try:
        actual = tls_fingerprint_md5()
    except Exception as exc:  # pragma: no cover
        return f"TLS 指纹自检失败：{exc}"
    if actual == NODE_JA3_MD5:
        return None
    return (
        f"TLS 指纹与官方客户端不一致：当前 {actual}，应为 {NODE_JA3_MD5}。\n"
        f"      当前解释器链接的是 {ssl.OPENSSL_VERSION}。\n"
        f"      JA3 取决于 OpenSSL 版本（cipher/ec_point_formats）以及是否关闭了\n"
        f"      compress_certificate 扩展（3.5+ 默认发，官方 Node 不发）。\n"
        f"      请用项目自带的 Python 启动，并确认 libssl 的 SSL_CTX_set1_cert_comp_preference 可用。"
    )


def fallback_transport() -> Optional[FallbackTransport]:
    """有代理候选时返回兜底传输层；没有候选返回 None（调用方保持原样直连）。"""
    proxy = proxy_for_retry()
    if proxy is None:
        return None
    return FallbackTransport(direct_transport(), proxy)


class AlwaysProxyTransport(httpx.AsyncBaseTransport):
    """一律走代理，不做直连。

    给国际站用：本机直连出口是运营商 IP，代理出口在海外。多个国际版账号在直连出口下
    被上游按账号拒绝（403 + code 11140，官方客户端同样报错），而请求体、模型、token、
    指纹头逐项排除后都不成立 —— 出站 IP 是唯一未被排除的变量。

    与 FallbackTransport 的区别是**不先直连**：直连那一次本身就是被拒绝的那一次，
    先试一遍只是白白多一次失败往返。
    """

    def __init__(self, proxy: str):
        self._proxy = proxy
        self._transport: httpx.AsyncBaseTransport = httpx.AsyncHTTPTransport(
            proxy=proxy, verify=ssl_context()
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._transport.aclose()


def transport_for(account: Optional[dict] = None) -> Optional[httpx.AsyncBaseTransport]:
    """按账号站点选出站传输层。

    - 国际版账号：有代理候选就一律走代理（见 AlwaysProxyTransport）；
    - **国内版账号：永远直连，绝不用代理兜底**；
    - 自定义 relay / 无名 domain：保持直连优先 + 建连失败兜底；
    - 没有代理候选：返回 None，调用方照旧直连。

    为什么国内号绝不能兜底代理（2026-11-09 事故后加固）：`proxy_for_retry()` 拿到的是
    系统代理，而本机那个出口是**美国 Oracle 机房 IP**（实测 129.146.198.122 / US /
    Oracle Corporation）。一个平时从杭州电信住宅 IP（125.122.2.115）发请求的国内账号
    一旦建连失败、静默从美国机房 IP 重打，就变成「账号定位在中国、请求来自境外 VPS」
    —— 这正是上游判定 `11140 unusual activity` 的典型画像。日志里国内账号已经出现过
    `upstream_disconnect` / `ConnectTimeout`，也就是说这条路径**真的会被走到**。
    代价只是断网期间国内请求直接失败（客户端可重试），远小于把账号搭进去。
    """
    proxy = proxy_for_retry()
    if proxy is None:
        return None
    domain = (account or {}).get("domain")
    if sites.is_cn_domain(domain):
        # 国内站：只直连。不发代理、也不兜底代理，避免跨地区出口切换。
        return None
    if intl_proxy_enabled() and sites.is_intl_domain(domain):
        return AlwaysProxyTransport(proxy)
    return FallbackTransport(direct_transport(), proxy)


# ============================================================
# 出站客户端：复用连接（对齐官方客户端的 keep-alive agent）
# ============================================================

class _NoCookies(httpx.Cookies):
    """不做 cookie 存储的 jar（永远是空的）。

    官方客户端是 axios / Node fetch，没有 cookie jar —— 真实客户端从不带 Cookie 头。
    网关这边客户端是共享的：如果沿用 httpx 的 jar，A 账号响应里的 Set-Cookie 会跟着
    B 账号发出去（既是串号风险，也是「这不像官方客户端」的特征）。
    """

    def extract_cookies(self, response) -> None:  # noqa: D401 - 故意空实现
        return None

    def set_cookie_header(self, request) -> None:
        return None


class _SharedClient(httpx.AsyncClient):
    """共享出站客户端，形态对齐官方客户端（axios / Node fetch）发出的报文。

    两处刻意的偏差，都在线上报文里看得见：

    - httpx 默认会带 `Accept-Encoding` / `Accept` / `User-Agent`，而官方客户端一个都
      不发（Node 的 http 模块不加 accept-encoding，UA 由调用方给）。这里把默认值摘掉，
      头全由 `fingerprint` 显式给；
    - httpx 把客户端默认头排在请求头**前面**，官方客户端（Node）是请求头在前、
      `Host`/`Connection`/`Content-Length` 这些自动头在后。这里把合并顺序反过来，
      只剩 `Host` 的位置差异（h11 强制 Host 打第一行，见 docs/design/fingerprint.md）。
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("headers", {})
        super().__init__(**kwargs)
        self._cookies = _NoCookies()
        for name in ("accept", "accept-encoding", "user-agent"):
            self.headers.pop(name, None)
        # 连接头留着（Node 自己也发），但要排在请求头之后
        connection = self.headers.pop("connection", None)
        self.headers.pop("connection", None)
        if connection is not None:
            self.headers["Connection"] = connection

    def _merge_headers(self, headers=None):
        merged = httpx.Headers(headers)
        merged.update(self.headers)
        return merged


# 官方客户端是一个 `https.Agent({keepAlive:true, keepAliveMsecs:2000})`：连接复用、
# 空闲约 2s 回收。以前网关每条上游请求新建一个 AsyncClient，等于每个请求都做一次
# 完整 TCP+TLS 握手（真实的官方客户端不会这样，流量特征上也很显眼）。
_CLIENT_LIMITS = httpx.Limits(
    max_connections=64, max_keepalive_connections=16, keepalive_expiry=4.0
)
_CLIENTS: "dict[tuple, httpx.AsyncClient]" = {}


def _client_key(account: Optional[dict], timeout) -> tuple:
    domain = (account or {}).get("domain")
    return (
        sites.site_group(domain),
        sites.is_intl_domain(domain),
        proxy_for_retry(),
        intl_proxy_enabled(),
        str(timeout),
    )


def build_client(
    timeout=httpx.Timeout(300.0),
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    verify=None,
) -> httpx.AsyncClient:
    """按生产口径造一个出站客户端（共享客户端与离线探针共用同一份配置）。"""
    kwargs = {"timeout": timeout, "headers": {}, "limits": _CLIENT_LIMITS}
    if transport is not None:
        kwargs["transport"] = transport
    else:
        kwargs["verify"] = ssl_context() if verify is None else verify
    return _SharedClient(**kwargs)


def shared_client(account: Optional[dict] = None, timeout=httpx.Timeout(300.0)) -> httpx.AsyncClient:
    """按（站点、代理、超时）复用同一个出站客户端。

    - 头一律由调用方给全：`headers={}` 关掉 httpx 的默认头（`accept-encoding` /
      `user-agent` / `connection` 这些真实客户端都不发）；
    - 没有代理候选时把 `verify` 传进去，让 httpx 自建直连传输层时也用对齐过的
      TLS 上下文（要保留 `trust_env` 认环境代理的旧行为）。
    """
    key = _client_key(account, timeout)
    cached = _CLIENTS.get(key)
    if cached is not None:
        return cached
    client = build_client(timeout, transport=transport_for(account))
    _CLIENTS[key] = client
    return client


@asynccontextmanager
async def client_scope(account: Optional[dict] = None, timeout=httpx.Timeout(300.0)):
    """`async with` 形式拿到共享客户端（退出时不关，连接留给下一个请求）。"""
    yield shared_client(account, timeout)


async def aclose_clients() -> None:
    """关闭所有共享客户端（测试/退出用）。"""
    clients = list(_CLIENTS.values())
    _CLIENTS.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:  # pragma: no cover - 关闭失败不影响退出
            pass
