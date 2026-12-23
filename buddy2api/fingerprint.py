"""fingerprint.py — WorkBuddy / CodeBuddy 出站请求头（官方客户端伪装）。

上游有**渠道校验**：不是「官方客户端发出的」请求会在后端被拒。2026-10-24 实测在
`POST /v2/chat/completions` 上摸清了它今天到底认什么（逐个删头做的对照实验）：

1. **首条消息必须是 system**。缺了返回 `400 {"code":11128,"msg":"first message is
   not system prompt"}`，displayTips 明说「这次调用没通过渠道校验，可能不是官方
   客户端发出的」。网关侧由 `proxy._ensure_leading_system_message` 补一条兜住。
2. **必须带三个会话头**：`X-Conversation-ID` / `X-Conversation-Request-ID` /
   `X-Conversation-Message-ID`。删掉任意一个（哪怕别的头全在）都会变成
   `400 {"code":11128,"msg":"request illegal"}`。
3. **User-Agent 决定落到哪条后端流水线**：`WorkBuddy/<app> ...` 走桌面端会话流水线
   （回包首行多一条 `: heartbeat` 注释、chunk id 带短横线），`CLI/<cli> CodeBuddy/<cli>`
   走 CLI 流水线。两条流水线今天都 200，用量（usage/credit）完全一致。

## 2026-10-27：按官方客户端源码逐字节对齐（不再只是「那几个头在不在」）

对齐依据是 `app.asar` 里官方客户端的**真实实现**，不是猜测：

- `cli/dist/codebuddy-headless.js`：真正发 `/v2/chat/completions` 的是内置 CLI，
  走 **axios 1.16.1 + `https.Agent({keepAlive:true, keepAliveMsecs:2000})`**，
  即 **Node/OpenSSL 的 TLS 栈**（不是 Chromium，也不是 HTTP/2），TLS 层的对齐见
  `upstream_transport.ssl_context()`。
- `main/daemon-bootstrap.js` 的 `Jr()` / `Yr()` / `Zr()` 是桌面端主进程那条 fetch
  路径的头拼装（`WorkBuddy/<app> WorkBuddy/<app> CLI/<cli>` UA 就出自这里）。
- `main/module.app-server.js` 的 `AuthStateHeaderProvider` 提供
  `X-Custom-Channel-Id: unknown` 与 `X-Device-Id-List: {"qimei36":...}`；
  `main/code-cache.js` 里 `X-No-*` 标记的真实取值是 `"true"`（不是 `"1"`）。
- 会话 id 生成器 `nH = uuidv7`：`X-Conversation-ID`、`X-Request-ID`、
  `X-Conversation-Message-ID` 全是 **uuid 版本 7**（前 48 位是毫秒时间戳）。
  之前网关发的是 uuid5（会话 id，含 version=5 的确定位）和 uuid4（消息 id），
  版本位和「时间戳与请求时刻是否对得上」两条都能被一眼看穿，这里改成 uuid7。
- `X-Request-ID` 与 `X-Conversation-Message-ID` 同值（CLI 的
  `buildConversationHeaders`：`REQUEST_ID_HEADER = messageId`），而
  `X-Conversation-Request-ID` 是**一轮 prompt** 的 id，同一轮里的多次模型调用
  共用一个值（工具循环），不是每条 HTTP 请求换一个。

### 头名大小写与顺序

官方客户端的头名实际是**全小写**的：axios 的 `AxiosHeaders` 用 `normalizeHeader`
把 key 统一转小写，Electron 那条 fetch 路径的 `Headers.set()` 同样小写；只有 Node
自己补的 `Host` / `Connection` / `Content-Length` 是首字母大写且排在最后（实测见
`scripts/fingerprint_probe.py` 的基线）。所以本模块所有头名一律小写、按官方拼装
顺序插入 —— 之前那种 `X-IDE-Type` 的 Title-Case 是任何真实客户端都不会出现的形态。

## 两套 profile

- `app`（默认）：桌面端 WorkBuddy。UA `WorkBuddy/<app> WorkBuddy/<app> CLI/<cli>`，
  带 `x-requested-with` / `acp-connection-id` / `x-codebuddy-request` /
  `traceparent`+`b3` 家族（桌面端主进程的 fetch 路径就是这么发的）。
- `cli`：内置 CLI（axios）的形态。UA `CLI/<cli> CodeBuddy/<cli>`，没有
  `acp-connection-id` / `x-codebuddy-request` / `x-requested-with` / 追踪头
  （OTel 默认不开），`accept` 用 axios 的默认值。

渠道校验失败（11128）时 `proxy` 会调 `switch_channel()` 换另一套 profile 重试一次
（见 `_plan_channel_retry`）：11128 说的是「你这次的头/体不像官方客户端」，跟账号本身
无关，所以既不该给账号记失败，也不该耗掉换号额度。

## 环境变量

  CB_GATEWAY_CHANNEL=app|cli              默认身份（默认 app）
  CB_GATEWAY_APP_VERSION                  桌面端版本，覆盖自动探测
  CB_GATEWAY_CLI_VERSION                  CLI 版本，覆盖自动探测（旧名 CB_GATEWAY_IDE_VERSION）
  CB_GATEWAY_USER_AGENT                   整体覆盖 User-Agent（最高优先级）
  CB_GATEWAY_CONVERSATION_ID=stable|random  会话 id 是否按会话稳定（默认 stable）
  CB_GATEWAY_QIMEI36                      设备标识；默认按站点读官方客户端的缓存文件，
                                          off/none 可整个摘掉这个头
  CB_GATEWAY_STAINLESS_OS                 历史兼容开关，可忽略
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import plistlib
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from contextvars import ContextVar
from functools import lru_cache
from typing import Optional

import buddy2api.sites as sites
from buddy2api.paths import PROJECT_ROOT

# 桌面端 / CLI 版本：优先读本机装的官方客户端，读不到才用这两个回退值。
# 2026-12-23 的实测值（WorkBuddy 5.13.2 + 内置 CLI 2.185.0）。
DEFAULT_APP_VERSION = "5.13.2"
DEFAULT_CLI_VERSION = "2.185.0"

_GLOBAL_ORIGIN = "https://www.workbuddy.ai"

# 站点 → 官方客户端安装位置（版本号与内置 CLI 都在里面读）。
# 国内和国际是分开装的；旧版客户端各版本的层级不同（v5.13.2 起是
# `versions/<ver>/resources/app.asar.unpacked`，之前的版本在
# `resources/app.asar.unpacked` 下）。每个站点按顺序试，macOS 的 .app 也在其中。
_CLIENT_INSTALL_CANDIDATES = {
    sites.SITE_INTERNATIONAL: (
        "/Applications/WorkBuddy AI.app",
        "~/.workbuddy-ai",
    ),
    sites.SITE_DOMESTIC: (
        "/Applications/WorkBuddy.app",
        "~/.workbuddy",
    ),
}

# 站点 → macOS 客户端安装路径（保留给已有调用方/测试引用）。
_MAC_APP_BUNDLES = {
    sites.SITE_INTERNATIONAL: "/Applications/WorkBuddy AI.app",
    sites.SITE_DOMESTIC: "/Applications/WorkBuddy.app",
}

# 站点 → 官方客户端的设备标识缓存（`X-Device-Id-List: {"qimei36": ...}` 的来源）。
# 两个 app 是独立 product，qimei36 不能跨站复用：国际版客户端今天是 cache miss
# （日志里 `qimei36 from cache: miss`），所以国际账号本来就不该带这个头。
_QIMEI_CACHE_FILES = {
    sites.SITE_DOMESTIC: "~/.workbuddy/qimei-cache.json",
    sites.SITE_INTERNATIONAL: "~/.workbuddy-ai/qimei-cache.json",
}

# 渠道校验必需的三个会话头。头名按官方客户端形态写小写；HTTP 头大小写不敏感，
# `CONVERSATION_HEADERS` 保持原有名字给调用方/测试做大小写不敏感查找用。
CONVERSATION_HEADERS = (
    "X-Conversation-ID",
    "X-Conversation-Request-ID",
    "X-Conversation-Message-ID",
)

CHANNEL_APP = "app"
CHANNEL_CLI = "cli"
CHANNELS = (CHANNEL_APP, CHANNEL_CLI)
_DEFAULT_CHANNEL = CHANNEL_APP

_DISABLED_VALUES = {"off", "none", "false", "0", ""}

# 官方内置 CLI 的 axios 在每次请求上都会自己补这个头（axios 1.16.1 的
# `httpAdapter`：`headers.set("Accept-Encoding", "gzip, compress, deflate")`）。
# 网关此前完全不发（为了模仿 Node 的裸 http 模块），但 chat 请求走的是 axios，
# 缺这个头本身就是可识别的差异。
ACCEPT_ENCODING = "gzip, compress, deflate"

# 官方 `getCustomHeaders()`：`x-private-data = enableModelOptimization ? "false" : "true"`。
# 该设置未配置时默认 enabled，所以真实客户端发的是 "false"。可用环境变量钉住。
_PRIVATE_DATA_DEFAULT = "false"

# qimei36 现算：进程内缓存 + 落盘缓存（`.debug/qimei36.json`）+ 一次性后台探测。
_QIMEI_RUNTIME: dict[str, str] = {}
_QIMEI_PENDING: set[str] = set()
_QIMEI_LOCK = threading.Lock()
_QIMEI_CACHE_PATH = PROJECT_ROOT / ".debug" / "qimei36.json"
_QIMEI_HELPER_TIMEOUT_SECONDS = 8.0

# 单请求的上下文：渠道覆盖（11128 时切换）、会话 id、本轮 prompt 的 request id。
# 用 ContextVar 是为了让 auth_manager.build_headers 不必多带参数，同时请求之间互不串味。
_channel_override: ContextVar[Optional[str]] = ContextVar(
    "buddy2api_fingerprint_channel", default=None
)
_conversation_id: ContextVar[Optional[str]] = ContextVar(
    "buddy2api_fingerprint_conversation", default=None
)
_conversation_request_id: ContextVar[Optional[str]] = ContextVar(
    "buddy2api_fingerprint_conversation_request", default=None
)
_root_request_id: ContextVar[Optional[str]] = ContextVar(
    "buddy2api_fingerprint_root_request", default=None
)


# ============================================================
# uuid v7
# ============================================================

# 官方客户端用的是 uuidv7（`uuidv7` npm 包，`nH()`）。与 uuid4 的区别是对外的：
# 版本位是 7，且高 48 位是毫秒时间戳 —— 拿 uuid4 冒充会被「版本位」或「时间戳与请求
# 时刻对不上」直接识破，所以这里按 RFC 9562 自己实现一个单调版本。
_UUID7_LOCK = threading.Lock()
_uuid7_last_ms = -1
_uuid7_counter = 0


def uuid7() -> uuid.UUID:
    """RFC 9562 uuid v7（48 位毫秒时间戳 + 单调计数器 + 随机尾部）。"""
    global _uuid7_last_ms, _uuid7_counter
    with _UUID7_LOCK:
        now_ms = time.time_ns() // 1_000_000
        if now_ms > _uuid7_last_ms:
            _uuid7_last_ms = now_ms
            _uuid7_counter = secrets.randbits(12)
        else:
            now_ms = _uuid7_last_ms
            _uuid7_counter += 1
            if _uuid7_counter > 0xFFF:
                # 同一毫秒内计数器用尽：把时间戳推到下一毫秒，保持单调
                _uuid7_last_ms += 1
                now_ms = _uuid7_last_ms
                _uuid7_counter = 0
        rand_a = _uuid7_counter & 0xFFF
        rand_b = secrets.randbits(62)
    value = (now_ms & 0xFFFFFFFFFFFF) << 80
    value |= 0x7 << 76
    value |= rand_a << 64
    value |= 0b10 << 62
    value |= rand_b
    return uuid.UUID(int=value)


def uuid7_hex() -> str:
    """uuid7 去掉短横线（官方客户端的 message id 就是 `uuidv7().replace(/-/g,'')`）。"""
    return uuid7().hex


# ============================================================
# 版本探测
# ============================================================

def _version_key(name: str) -> tuple:
    parts = []
    for piece in str(name).replace("-", ".").split("."):
        parts.append((0, int(piece)) if piece.isdigit() else (1, piece))
    return tuple(parts)


def _latest_version_dir(root: str) -> Optional[str]:
    """Windows 版 WorkBuddy 的版本目录：`<root>/versions/<ver>/`，取最高的一个。"""
    versions = os.path.join(root, "versions")
    try:
        names = [
            name
            for name in os.listdir(versions)
            if not name.startswith(".") and os.path.isdir(os.path.join(versions, name))
        ]
    except OSError:
        return None
    names.sort(key=_version_key, reverse=True)
    return os.path.join(versions, names[0]) if names else None


def _client_layouts(install: str) -> list[tuple[str, str]]:
    """把安装位 → [(app_version, cli_version_dir)]，一次调用只 stat 一轮。"""
    root = os.path.expanduser(install)
    layouts: list[tuple[str, str]] = []
    if os.path.isdir(os.path.join(root, "Contents")):
        # macOS .app
        version = _bundle_app_version_from_plist(
            os.path.join(root, "Contents", "Info.plist")
        )
        if version:
            cli_dir = os.path.join(root, "Contents", "Resources", "app.asar.unpacked")
            layouts.append((version, cli_dir))
        return layouts
    # Windows：versions/<ver>/ 下才是 resources/app.asar.unpacked
    latest = _latest_version_dir(root)
    if latest:
        name = os.path.basename(latest)
        cli_dir = os.path.join(latest, "resources", "app.asar.unpacked")
        layouts.append((name, cli_dir))
    # 旧版布局：resources/app.asar.unpacked 直接在安装根下
    legacy = os.path.join(root, "resources", "app.asar.unpacked")
    if os.path.isdir(legacy):
        layouts.append(("", legacy))
    return layouts


@lru_cache(maxsize=8)
def _bundle_app_version(app_dir: str) -> Optional[str]:
    """macOS .app 的 CFBundleShortVersionString。"""
    return _bundle_app_version_from_plist(os.path.join(app_dir, "Contents", "Info.plist"))


@lru_cache(maxsize=8)
def _bundle_app_version_from_plist(plist_path: str) -> Optional[str]:
    try:
        with open(plist_path, "rb") as fh:
            info = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException):
        return None
    value = str(info.get("CFBundleShortVersionString") or "").strip()
    return value or None


def _cli_version_from_unpacked_dir(unpacked_dir: str) -> Optional[str]:
    """从 `.../app.asar.unpacked/cli/package.json` 读内置 CLI 版本。

    新版 CLI（>=2.18x）把版本放在顶层 `version`（`"2.185.0"`），
    旧版放在 `publishConfig.customPackage.version`；两个都认，顶层优先。
    """
    path = os.path.join(unpacked_dir, "cli", "package.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    top = str(data.get("version") or "").strip()
    if top and top != "0.0.0":
        return top
    custom = (data.get("publishConfig") or {}).get("customPackage") or {}
    value = str(custom.get("version") or "").strip()
    return value or None


@lru_cache(maxsize=8)
def _bundle_cli_version(app_dir: str) -> Optional[str]:
    """内置 CLI 的版本（兼容 macOS .app 与 Windows versions 布局）。"""
    for _app_ver, unpacked in _client_layouts(app_dir):
        value = _cli_version_from_unpacked_dir(unpacked)
        if value:
            return value
    # 兼容旧调用方直接传 app.asar.unpacked 目录的情况
    return _cli_version_from_unpacked_dir(app_dir)


def _bundle_for(domain: Optional[str]) -> Optional[str]:
    """按站点返回首个在磁盘上存在的安装位（没有返回原 macOS 路径，保持旧语义）。"""
    group = sites.site_group(domain)
    candidates = _CLIENT_INSTALL_CANDIDATES.get(group) or ()
    for candidate in candidates:
        if os.path.isdir(os.path.expanduser(candidate)):
            return candidate
    return _MAC_APP_BUNDLES.get(group)


def app_version(domain: Optional[str] = None) -> str:
    """桌面端版本号（x-ide-version / UA 的第一段）。"""
    override = (os.environ.get("CB_GATEWAY_APP_VERSION") or "").strip()
    if override:
        return override
    group = sites.site_group(domain)
    for candidate in _CLIENT_INSTALL_CANDIDATES.get(group) or ():
        for version, _unpacked in _client_layouts(candidate):
            if version:
                return version
    return DEFAULT_APP_VERSION


def cli_version(domain: Optional[str] = None) -> str:
    """内置 CLI 版本号。CB_GATEWAY_IDE_VERSION 是历史名，继续认。"""
    override = (
        os.environ.get("CB_GATEWAY_CLI_VERSION")
        or os.environ.get("CB_GATEWAY_IDE_VERSION")
        or ""
    ).strip()
    if override:
        return override
    group = sites.site_group(domain)
    for candidate in _CLIENT_INSTALL_CANDIDATES.get(group) or ():
        detected = _bundle_cli_version(candidate)
        if detected:
            return detected
    return DEFAULT_CLI_VERSION


def stainless_os() -> str:
    """官方 CLI 上报的操作系统（旧字段，保留给 billing/refresh 的兼容路径）。"""
    override = (os.environ.get("CB_GATEWAY_STAINLESS_OS") or "").strip()
    if override:
        return override
    system = platform.system()
    if system == "Windows":
        return "Windows"
    if system == "Darwin":
        return "macOS"
    return "Linux"


def user_agent(domain: Optional[str] = None, channel: Optional[str] = None) -> str:
    """官方客户端 User-Agent。可用 CB_GATEWAY_USER_AGENT 整体覆盖。

    桌面端是 `WorkBuddy/<app> WorkBuddy/<app> CLI/<cli>`（官方 `Jr()` 里就是这么拼的，
    两段 WorkBuddy 是原样重复）；CLI 是 `CLI/<cli> CodeBuddy/<cli>`。
    实测 UA 决定后端走哪条流水线，所以它是渠道判定里最重要的一个头。
    """
    override = (os.environ.get("CB_GATEWAY_USER_AGENT") or "").strip()
    if override:
        return override
    current = channel or channel_name()
    if current == CHANNEL_CLI:
        version = cli_version(domain)
        return f"CLI/{version} CodeBuddy/{version}"
    app = app_version(domain)
    return f"WorkBuddy/{app} WorkBuddy/{app} CLI/{cli_version(domain)}"


def origin_for(domain: str) -> str:
    """按账号域给出站点 origin。

    保留给需要 Origin/Referer 的路径（chat 已不再发送：官方客户端的 chat 请求里
    没有这两个头，Node/Electron 主进程的 fetch 也不会自动加）。
    """
    return sites.site_url(domain) or _GLOBAL_ORIGIN


# ============================================================
# 设备标识（X-Device-Id-List / X-Custom-Channel-Id）
# ============================================================

@lru_cache(maxsize=8)
def _qimei_from_file(path: str, stamp: float) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    value = str(data.get("qimei36") or "").strip()
    return value or None


def _unpacked_dir_containing(app_dir: str, *relative: str) -> Optional[str]:
    """在安装位里找包含 `relative` 那个文件的 app.asar.unpacked 目录。

    兼容 macOS .app（`Contents/Resources/app.asar.unpacked`）与 Windows 的
    `versions/<ver>/resources/app.asar.unpacked` / 旧版 `<root>/resources/...`。
    """
    for _version, unpacked in _client_layouts(app_dir):
        if os.path.exists(os.path.join(unpacked, *relative)):
            return unpacked
    return None


@lru_cache(maxsize=8)
def _qimei_from_helper(app_dir: str, stamp: float) -> Optional[str]:
    """用官方客户端自带的 qimei SDK 现算一次设备标识（结果按 app_dir 缓存）。"""
    unpacked = _unpacked_dir_containing(app_dir, "main", "qimei-helper.js")
    if not unpacked:
        return None
    helper = os.path.join(unpacked, "main", "qimei-helper.js")
    app_key = _product_qimei_app_key(app_dir)
    if not app_key:
        return None
    node = _bundled_node()
    if not node:
        return None
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "WORKBUDDY_QIMEI_APP_KEY": app_key,
        "NODE_OPTIONS": "",  # 官方 helper 同样清掉，避免继承调试参数
    }
    try:
        completed = subprocess.run(
            [node, helper],
            capture_output=True,
            timeout=_QIMEI_HELPER_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in reversed(completed.stdout.decode("utf-8", "replace").strip().splitlines()):
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("ok"):
            value = str(payload.get("qimei36") or "").strip()
            return value or None
    return None


def qimei36(domain: Optional[str] = None) -> Optional[str]:
    """本机 qimei36 设备标识（`X-Device-Id-List: {"qimei36":…}` 的来源）。

    按可靠性依次尝试，都拿不到就不发这个头（真实客户端在拿不到值时同样不发，发一个
    编造的值反而比不发送更像伪造）：

    1. `CB_GATEWAY_QIMEI36` 显式覆盖（`off`/`none` 用来整个摘掉这个头）；
    2. 站点客户端自己写的缓存文件（国内版 `~/.workbuddy/qimei-cache.json`）；
    3. **官方自带的 qimei SDK 现算**（见下）。

    第 3 条是为了国际版：它的 `product.json` 里根本没有 `qimei36AppKey`，客户端日志
    一直是 `[QimeiDetector] appKey missing, skip`，所以永远不会写缓存文件。但
    qimei36 是**设备级** id —— 实测把 HOME 指到空目录、用国内版 appKey 跑国际版自带
    的 helper，返回的仍是这台机器原来那个 `c918e83b…` —— 所以国际版缺 appKey 时回退
    用另一款客户端 product.json 里的 appKey 现算，拿到的是同一台设备的**真实** Turing
    设备号，不是编造值；算出来会落到 `.debug/qimei36.json`，后续进程直接用。

    计算走后台线程、超时即放弃：组装请求头是同步路径，不能为了一个头把事件循环卡 1 秒
    多；刚启动的那几条请求会像官方客户端 backfill 之前一样不带这个头。
    """
    override = (os.environ.get("CB_GATEWAY_QIMEI36") or "").strip()
    if override:
        # off/none/空 用来摘掉这个头（排障时的开关），其余值当显式覆盖
        return None if override.lower() in _DISABLED_VALUES else override
    group = sites.site_group(domain)
    cached = _QIMEI_RUNTIME.get(group)
    if cached:
        return cached

    template = _QIMEI_CACHE_FILES.get(group)
    if template:
        path = os.path.expanduser(template)
        try:
            stamp = os.stat(path).st_mtime
        except OSError:
            stamp = None
        if stamp is not None:
            value = _qimei_from_file(path, stamp)
            if value:
                _QIMEI_RUNTIME[group] = value
                _persist_qimei(group, value)
                return value

    persisted = _load_persisted_qimei(group)
    if persisted:
        _QIMEI_RUNTIME[group] = persisted
        return persisted

    _kick_off_qimei_detection(group)  # 后台算一次，这次先不带这个头
    return None


def _persist_qimei(group: Optional[str], value: str) -> None:
    """把 qimei36 落到 `.debug/qimei36.json`（重启后不必再 spawn 一次 SDK）。"""
    try:
        payload = _load_qimei_file()
        if payload.get(group or "") == value:
            return
        payload[group or ""] = value
        path = _QIMEI_CACHE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _load_qimei_file() -> dict:
    try:
        data = json.loads(_QIMEI_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_persisted_qimei(group: Optional[str]) -> Optional[str]:
    value = str(_load_qimei_file().get(group or "") or "").strip()
    return value or None


def _kick_off_qimei_detection(group: Optional[str]) -> None:
    """后台线程里跑一次 SDK 现算（每个站点每进程只尝试一次）。"""
    with _QIMEI_LOCK:
        if group in _QIMEI_PENDING:
            return
        _QIMEI_PENDING.add(group)

    def worker() -> None:
        value = None
        try:
            value = detect_qimei_via_sdk(group)
        finally:
            with _QIMEI_LOCK:
                _QIMEI_PENDING.discard(group)
            if value:
                _QIMEI_RUNTIME[group] = value
                _persist_qimei(group, value)

    threading.Thread(target=worker, name=f"qimei-{group}", daemon=True).start()


def detect_qimei_via_sdk(group: Optional[str] = None) -> Optional[str]:
    """按站点找客户端自带的 SDK 现算 qimei36（本机没装客户端时返回 None）。

    先试本站点那款客户端，它的 product.json 没有 appKey（国际版）再试另一款 ——
    qimei36 是设备级 id，用哪个 appKey 算出来都是同一台机器的那一个。
    """
    order = [group] + [other for other in _CLIENT_INSTALL_CANDIDATES if other != group]
    for site_group in order:
        if not site_group:
            continue
        for candidate in _CLIENT_INSTALL_CANDIDATES.get(site_group) or ():
            app_dir = os.path.expanduser(candidate)
            if not os.path.isdir(app_dir):
                continue
            try:
                stamp = os.stat(app_dir).st_mtime
            except OSError:
                continue
            value = _qimei_from_helper(app_dir, stamp)
            if value:
                return value
    return None


def _product_qimei_app_key(app_dir: str) -> Optional[str]:
    """从客户端 product.json 读 qimei SDK 的 appKey（国际版没有，由调用方回退）。"""
    unpacked = _unpacked_dir_containing(app_dir, "cli", "product.json")
    if not unpacked:
        return None
    path = os.path.join(unpacked, "cli", "product.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    keys = (data.get("config") or {}).get("qimei36AppKey") or {}
    platform_key = {"Darwin": "darwin", "Windows": "win32"}.get(platform.system())
    if not platform_key:
        return None
    value = str(keys.get(platform_key) or "").strip()
    return value or None


def _bundled_node() -> Optional[str]:
    """找官方客户端自带的 node 运行时（官方 helper 就是用它跑的）。

    Windows 版在 `%USERPROFILE%/.workbuddy/binaries/node/versions/<ver>/node.exe`；
    macOS/Linux 版在 `.../versions/<ver>/bin/node`。版本目录取最新的。
    """
    roots = [
        "~/.workbuddy-ai/binaries/node",
        "~/.workbuddy/binaries/node",
    ]
    for root in roots:
        base = os.path.expanduser(root)
        for rel in ("current/bin/node", "current/node.exe"):
            path = os.path.join(base, rel)
            if os.path.exists(path):
                return path
        best = None
        versions_dir = os.path.join(base, "versions")
        try:
            names = sorted(os.listdir(versions_dir), key=_version_key, reverse=True)
        except OSError:
            continue
        for name in names:
            for rel in ("bin/node", "node.exe"):
                path = os.path.join(versions_dir, name, rel)
                if os.path.exists(path):
                    best = path
                    break
            if best:
                return best
    # 没有打包运行时就用系统 node（版本差异不影响 SDK 行为）
    return shutil.which("node")


def _json_compact(payload: dict) -> str:
    """与 Node 的 `JSON.stringify` 同形（无空格、保持插入顺序）。"""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


# ============================================================
# 请求上下文（渠道 / 会话 id / 本轮 request id）
# ============================================================

def private_data_value() -> str:
    """`x-private-data` 的取值：厂商默认 "false"，可用 CB_GATEWAY_PRIVATE_DATA 覆盖。

    只有把客户端设置里的「模型优化」显式关掉，真实客户端才发 "true"。
    """
    override = (os.environ.get("CB_GATEWAY_PRIVATE_DATA") or "").strip().lower()
    if override in {"true", "false"}:
        return override
    return _PRIVATE_DATA_DEFAULT


def channel_name() -> str:
    """当前生效的身份：app（桌面端）或 cli（命令行）。"""
    override = _channel_override.get()
    if override in CHANNELS:
        return override
    value = (os.environ.get("CB_GATEWAY_CHANNEL") or "").strip().lower()
    return value if value in CHANNELS else _DEFAULT_CHANNEL


def switch_channel() -> str:
    """切到另一套 profile 并返回它（渠道校验失败时的重试依据）。"""
    target = CHANNEL_CLI if channel_name() == CHANNEL_APP else CHANNEL_APP
    _channel_override.set(target)
    return target


def reset_channel() -> None:
    _channel_override.set(None)


def _stable_conversation_ids() -> bool:
    value = os.environ.get("CB_GATEWAY_CONVERSATION_ID")
    if value is None:
        return True
    return value.strip().lower() not in _DISABLED_VALUES | {"random", "per-request"}


def conversation_key(messages, api_key_id=None) -> Optional[str]:
    """从请求体里算会话指纹：首条 system 文案 + 第一条 user 文案。

    多轮续聊时这段前缀不变（历史是往后追加的），所以同一段对话稳定映射到同一个
    X-Conversation-ID；不同对话哪怕换了模型也还是不同 id。密钥只用于把这批会话与
    别的 API Key 隔开，不出现在任何出站头里。
    """
    if not isinstance(messages, list):
        return None
    system_text = ""
    user_text = ""
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if not user_text and role in ("system", "developer"):
            system_text = str(message.get("content") or "")
        elif role == "user":
            user_text = str(message.get("content") or "")
            break
    if not user_text and not system_text:
        return None
    digest = hashlib.sha256(
        f"{api_key_id or ''}\x00{system_text}\x00{user_text}".encode("utf-8", "replace")
    ).hexdigest()
    return digest


# 会话键 → 已发出的 X-Conversation-ID。存的是 uuid7（而不是按内容哈希出 uuid5）：
# 版本位要对，而且同一个会话在多次请求里必须复用同一个 id（真实客户端一个会话一个
# id），所以这里缓存首次生成的值。进程重启后同一段对话会换 id —— 真实客户端的会话
# 也随客户端重启换 id，属于同类行为。
_CONVERSATION_CACHE: "OrderedDict[str, str]" = OrderedDict()
_CONVERSATION_CACHE_MAX = 512


def _conversation_id_for(key: Optional[str]) -> str:
    if not key or not _stable_conversation_ids():
        return str(uuid7())
    cached = _CONVERSATION_CACHE.get(key)
    if cached:
        _CONVERSATION_CACHE.move_to_end(key)
        return cached
    value = str(uuid7())
    _CONVERSATION_CACHE[key] = value
    while len(_CONVERSATION_CACHE) > _CONVERSATION_CACHE_MAX:
        _CONVERSATION_CACHE.popitem(last=False)
    return value


def begin_request(key: Optional[str] = None) -> None:
    """每个客户端请求开始时调用：清渠道覆盖，定会话 id 与本轮 request id。

    一轮 prompt 里的多次模型调用（工具循环、停转重打）必须共用同一个
    X-Conversation-Request-ID —— 官方客户端就是这么发的，每条 HTTP 一个 uuid
    是「这个 id 不是客户端自己生成的」的明显特征。
    """
    reset_channel()
    _conversation_id.set(_conversation_id_for(key))
    request_id = uuid7_hex()
    _conversation_request_id.set(request_id)
    # 5.13.2 起官方 CLI 还发 x-root-request-id：新会话第一轮时它就等于本轮的
    # conversation-request-id（之后跨轮保持第一轮那个值）；网关不跨轮记忆，按本轮值发。
    _root_request_id.set(request_id)

def current_conversation_id() -> str:
    value = _conversation_id.get()
    return value or str(uuid7())


def current_conversation_request_id() -> str:
    value = _conversation_request_id.get()
    return value or uuid7_hex()


# ============================================================
# 请求头
# ============================================================

def _trace_id() -> str:
    return uuid.uuid4().hex


def _span_id() -> str:
    return secrets.token_hex(8)


def _identity_headers(account: dict) -> dict:
    """账号身份头：x-user-id / x-enterprise-id / x-tenant-id / x-domain / x-userinfo。

    缺字段时按官方客户端的约定发 `x-no-*: true`（`main/code-cache.js` 里
    `"X-No-User-Id": "true"` —— 之前网关发的是 `1`，形态不对）。
    `x-userinfo` 是 `runIdentityHeaders()` 的产物：base64(JSON{uin, owner_uin,
    id_source, token_source})，只有企业账号才带（个人号 uid 有了但既没企业 id、
    也没有 idSource/method，官方实现同样不发）。
    """
    headers: dict = {}
    uid = str(account.get("uid") or "").strip()
    enterprise_id = str(account.get("enterprise_id") or "").strip()
    domain = (account.get("domain") or "").strip()

    headers["x-user-id" if uid else "x-no-user-id"] = uid or "true"
    headers["x-enterprise-id" if enterprise_id else "x-no-enterprise-id"] = (
        enterprise_id or "true"
    )
    if enterprise_id:
        headers["x-tenant-id"] = enterprise_id
        claim = {"uin": uid}
        if enterprise_id:
            claim["owner_uin"] = enterprise_id
        headers["x-userinfo"] = base64.b64encode(
            _json_compact(claim).encode("utf-8")
        ).decode("ascii")
    headers["x-domain" if domain else "x-no-department-info"] = domain or "true"
    return headers


def _chat_identity_headers(account: dict) -> dict:
    """chat 请求的身份头：只有真正存在的字段，**不发** `x-no-*` 兜底标记。

    官方内置 CLI 在 chat 路径上用 `runIdentityHeaders()`（5.7.6）或
    `getCustomHeaders()` + `applyIOADefaultHeaders()`（5.5.6），两者都只在字段存在时
    才写头：`x-user-id` / `x-enterprise-id` / `x-tenant-id` / `x-userinfo`。
    `x-no-user-id` 之类是 `/auth/state` 首次拉取时用的「我先声明这些字段为空」标记，
    `x-domain` 只在 iOA 环境才由 `applyIOADefaultHeaders` 补 —— 个人号真实请求里
    一个都没有。网关此前把它们一起塞进 chat，等于每个请求都自报「我不是官方客户端」。
    """
    headers: dict = {}
    uid = str(account.get("uid") or "").strip()
    enterprise_id = str(account.get("enterprise_id") or "").strip()
    if uid:
        headers["x-user-id"] = uid
    if enterprise_id:
        headers["x-enterprise-id"] = enterprise_id
        headers["x-tenant-id"] = enterprise_id
    if uid and enterprise_id:
        # 与 runIdentityHeaders() 的 x-userinfo 同形（仅有 uid 但无企业/来源时官方不发）
        headers["x-userinfo"] = base64.b64encode(
            _json_compact({"uin": uid, "owner_uin": enterprise_id}).encode("utf-8")
        ).decode("ascii")
    return headers


def _device_headers(account: dict) -> dict:
    """设备标识头（`AuthStateHeaderProvider` 的产物）。"""
    headers: dict = {"x-custom-channel-id": "unknown"}
    device_id = qimei36((account.get("domain") or "").strip() or None)
    if device_id:
        headers["x-device-id-list"] = _json_compact({"qimei36": device_id})
    return headers


def _trace_headers() -> dict:
    """桌面端主进程的追踪头：traceparent + B3（多个变体同时发）。

    官方实现里 `x-b3-parentspanid` 只在有父 span 时才出现；网关没有上游父 span，
    所以只发 `b3` 的三段式（trace-span-sampled），不再硬塞一个编出来的父 span。
    """
    trace = _trace_id()
    span = _span_id()
    return {
        "traceparent": f"00-{trace}-{span}-01",
        "b3": f"{trace}-{span}-1",
        "x-b3-traceid": trace,
        "x-b3-spanid": span,
        "x-b3-sampled": "1",
        "x-trace-id": trace,
    }


def _authorization(account: dict) -> dict:
    token = str(account.get("access_token") or "").strip()
    if token:
        return {"authorization": f"Bearer {token}"}
    return {"x-no-authorization": "true"}


def common_headers(account: dict, channel: Optional[str] = None) -> dict:
    """所有 API 共享的通用指纹头（身份 + 设备 + 产品 + UA）。

    头名一律小写、按官方拼装顺序插入：真实客户端（axios / fetch）不会发出
    `X-IDE-Type` 这种 Title-Case 形态。
    """
    current = channel or channel_name()
    domain = (account.get("domain") or "").strip()
    headers = {"accept": "application/json", "content-type": "application/json"}
    headers.update(_identity_headers(account))
    headers.update(
        {
            "x-ide-type": "WorkBuddy" if current == CHANNEL_APP else "CLI",
            "x-ide-name": "WorkBuddy" if current == CHANNEL_APP else "CLI",
            "x-ide-version": (
                app_version(domain) if current == CHANNEL_APP else cli_version(domain)
            ),
            "x-private-data": private_data_value(),
            "x-product": "SaaS",
        }
    )
    headers.update(_device_headers(account))
    headers.update(_authorization(account))
    headers["user-agent"] = user_agent(domain, current)
    return headers


def current_root_request_id() -> str:
    """`x-root-request-id`：5.13.2 起官方 CLI 在 chat 上发的「根请求 id」。

    新会话第一轮时它就等于本轮 `x-conversation-request-id`；网关不跨轮记忆，
    按本轮值发（与官方在单轮 prompt 里的取值一致）。
    """
    value = _root_request_id.get()
    return value or current_conversation_request_id()


def _agent_headers() -> dict:
    """5.13.2 内置 CLI 的 `axiosToFetchAdapter` 在 chat 上写入的 agent 元信息头。

    这段代码对桌面端与 CLI 两条流水线是同一份（同一个 bundle 的同一个函数），
    所以两套 profile 都要带：
    - `x-agent-core: agent-cli`（无条件写入）
    - `x-agent-runtime`：没有 session meta / 环境变量时官方解析为 `other`
    - `x-agent-purpose`：主会话为 `conversation`（`resolveAgentPurposeHeader`）
    - `x-root-request-id`：`session.meta.rootRequestId`（首轮即本轮请求 id）
    """
    return {
        "x-agent-runtime": "other",
        "x-agent-core": "agent-cli",
        "x-root-request-id": current_root_request_id(),
        "x-agent-purpose": "conversation",
    }


def chat_headers(account: dict, channel: Optional[str] = None) -> dict:
    """Chat 请求头：会话/身份/IDE/产品/追踪，按官方客户端的插入顺序。

    安全红线：chat 请求绝不携带 x-refresh-token。

    `channel` 不传就取当前上下文（默认 app）；`proxy` 在渠道校验失败时用
    `switch_channel()` 切到另一套重试。
    """
    current = channel or channel_name()
    domain = (account.get("domain") or "").strip()
    # 官方客户端的 message id：uuidv7 去短横线；x-request-id 与它同值。
    message_id = uuid7_hex()

    if current == CHANNEL_CLI:
        # 这套就是内置 CLI 的真实形态（chat 本来就由它发），头集合与下面的 app
        # profile 一致：不带 acp-connection-id / x-device-id-list / x-no-* / x-domain。
        headers: dict = {
            # 内置 CLI 在 5.13.2 里走 OpenAI SDK 的 prepared 路径，SDK 默认带
            # Accept: application/json
            "accept": "application/json",
            "content-type": "application/json",
            "accept-encoding": ACCEPT_ENCODING,
        }
        headers.update(
            {
                "x-conversation-id": current_conversation_id(),
                "x-conversation-request-id": current_conversation_request_id(),
                "x-conversation-message-id": message_id,
                "x-request-id": message_id,
                "x-agent-intent": "craft",
                "x-agent-type": "main",
            }
        )
        headers.update(_agent_headers())
        headers.update(
            {
                "x-ide-type": "CLI",
                "x-ide-name": "CLI",
                "x-ide-version": cli_version(domain),
                "x-private-data": private_data_value(),
                "x-product": "SaaS",
            }
        )
        headers.update(_chat_identity_headers(account))
        headers.update(_authorization(account))
        headers["user-agent"] = user_agent(domain, current)
        return headers

    # 头集合以官方内置 CLI 的 chat 路径为准（app.asar 里
    # cli/dist/codebuddy-lite-wb.mjs 的 `axiosToFetchAdapter`）：
    # 它只把下面这批写进 chat 请求，**不发** acp-connection-id / x-custom-channel-id /
    # x-device-id-list / x-codebuddy-request / x-no-* / x-domain ——
    # 那些分别属于本地 ACP 通道、/auth/state 首调、以及「该字段缺席」的语义标记。
    # 5.13.2 起同一函数还写入 _agent_headers() 那四个头（见该函数说明）。
    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "accept-encoding": ACCEPT_ENCODING,
        "x-requested-with": "XMLHttpRequest",
        "x-conversation-id": current_conversation_id(),
        "x-conversation-request-id": current_conversation_request_id(),
        "x-conversation-message-id": message_id,
        "x-request-id": message_id,
        "x-agent-intent": "craft",
        "x-agent-type": "main",
    }
    headers.update(_agent_headers())
    headers.update(
        {
            "x-ide-type": "WorkBuddy",
            "x-ide-name": "WorkBuddy",
            "x-ide-version": app_version(domain),
            # 官方 `getCustomHeaders()` 的取值是 `enableModelOptimization ? "false" : "true"`，
            # 该设置未配置时默认 enabled → 真实客户端发的是 **"false"**。
            "x-private-data": private_data_value(),
            "x-product": "SaaS",
        }
    )
    headers.update(_chat_identity_headers(account))
    headers.update(_authorization(account))
    headers["user-agent"] = user_agent(domain, current)
    headers.update(_trace_headers())
    return headers


def billing_headers(account: dict) -> dict:
    """Billing 接口（余额/积分）请求头指纹。"""
    headers = common_headers(account)
    headers["accept"] = "application/json"
    return headers


def refresh_headers(account: dict) -> dict:
    """Token 刷新接口请求头。x-refresh-token 只允许出现在这里。"""
    headers = common_headers(account)
    headers["accept"] = "application/json"
    headers["cache-control"] = "no-cache"
    headers["pragma"] = "no-cache"
    headers["x-refresh-token"] = str(account.get("refresh_token") or "")
    headers["x-auth-refresh-source"] = "plugin"
    return headers
