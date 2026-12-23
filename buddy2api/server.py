"""
server.py — Buddy 2 API 主服务

FastAPI 应用，包含：
  - /v1/chat/completions  代理端点（OpenAI 兼容）
  - /v1/models            模型列表
  - /health               健康检查
  - /admin/*              管理 API
  - /                     Web UI
"""

import argparse
import asyncio
import contextvars
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import sys
import tempfile
import time
import threading
import webbrowser
from urllib.parse import urlsplit
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, HTMLResponse
from starlette.concurrency import run_in_threadpool

import buddy2api.database as db
import buddy2api.auth_manager as auth_manager
import buddy2api.catalog as catalog
import buddy2api.proxy as proxy
import buddy2api.responses as responses
import buddy2api.providers as providers
import buddy2api.router as router
import buddy2api.control_plane as control_plane
import buddy2api.seamless_login as seamless_login
import buddy2api.sites as sites
import buddy2api.upstream_transport as upstream_transport
from buddy2api.paths import PROJECT_ROOT
from buddy2api.providers.protocol import KNOWN_CHANNEL_SET
from buddy2api.providers.qclaw.store import default_guid, upsert_account as upsert_qclaw_account
from buddy2api.reasoning_controls import (
    InvalidReasoningControl,
    normalize_chat_reasoning,
    resolve_reasoning_control,
)
from buddy2api.version import VERSION


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _cors_origins() -> list[str]:
    value = os.environ.get(
        "CB_GATEWAY_CORS_ORIGINS",
        "http://127.0.0.1:8787,http://localhost:8787",
    )
    return [origin.strip() for origin in value.split(",") if origin.strip()]


_OUTBOUND_PROXY_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)


def _configure_outbound_proxy() -> str:
    """规范出站代理设置，返回给启动横幅用的描述。

    网关是长驻进程，而本机的代理端口往往是**按会话分配**的（HTTP_PROXY 与
    CODEBUDDY_SERVICE_PROXY_URL 都带随机端口）。启动时继承下来的端口一旦失效，
    之后**所有**上游请求都会 ConnectError（"All connection attempts failed"），
    而进程环境无法感知端口变化，只能一直失败。

    所以默认**不使用**继承来的代理，直连上游；确实需要走代理时用
    CB_GATEWAY_UPSTREAM_PROXY 显式指定。
    """
    explicit = os.environ.get("CB_GATEWAY_UPSTREAM_PROXY", "").strip()
    if explicit:
        for name in _OUTBOUND_PROXY_VARS:
            os.environ[name] = explicit
        os.environ.pop("NO_PROXY", None)
        os.environ.pop("no_proxy", None)
        return f"explicit ({explicit})"
    for name in _OUTBOUND_PROXY_VARS:
        os.environ.pop(name, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"
    return "direct (CB_GATEWAY_UPSTREAM_PROXY 可指定代理)"


app = FastAPI(title="Buddy 2 API", version=VERSION)
_CORS_ORIGINS = _cors_origins()

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials="*" not in _CORS_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Api-Key"],
)

WEB_DIR = PROJECT_ROOT / "web"
VENDOR_DIR = WEB_DIR / "vendor"
# Web UI 的外链脚本改为本地托管，避免外网 CDN 不可达时整页白屏（Vue 未定义）
VENDOR_ASSETS = {"vue.global.prod.js": "https://cdn.jsdelivr.net/npm/vue@3.4.21/dist/vue.global.prod.min.js"}


# ============================================================
# 中间件：管理 API 鉴权
# ============================================================

ADMIN_TOKEN: str = ""
ALLOW_NO_ADMIN_AUTH = False
LOCAL_MODE = False
LAN_API_NETWORK: ipaddress.IPv4Network | None = None
_LAN_API_PATHS = {"/v1/models", "/v1/chat/completions", "/v1/responses"}
ALLOW_UNAUTHENTICATED_API = _env_flag("CB_GATEWAY_ALLOW_UNAUTHENTICATED_API", False)
# 默认 64 MiB：多图请求（base64 内联）很容易超过 10 MiB
MAX_BODY_BYTES = max(1024, _env_int("CB_GATEWAY_MAX_BODY_BYTES", 64 * 1024 * 1024))
_CURRENT_REQUEST: contextvars.ContextVar[Request | None] = contextvars.ContextVar("current_request", default=None)


def _atomic_write(path: Path, content: str | bytes, mode: int = 0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            payload = content.encode("utf-8") if isinstance(content, str) else content
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, mode)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _lan_access_allowed(request: Request, network: ipaddress.IPv4Network) -> bool:
    # Uvicorn 禁用 proxy_headers，只信任 TCP 对端，不读取转发头。
    if not request.client:
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
    except ValueError:
        return False
    return peer.is_loopback or (peer in network and request.scope["path"] in _LAN_API_PATHS)


@app.middleware("http")
async def _request_context(request: Request, call_next):
    if LAN_API_NETWORK is not None and not _lan_access_allowed(request, LAN_API_NETWORK):
        return JSONResponse({"detail": "Only model APIs are available to the configured LAN"}, status_code=403)
    management = request.url.path == "/" or request.url.path == "/admin" or request.url.path.startswith("/admin/")
    if LOCAL_MODE and management and not _trusted_local_request(request):
        return JSONResponse({"detail": "Local access requires a loopback host and same-origin request"}, status_code=403)
    token = _CURRENT_REQUEST.set(request)
    try:
        return await call_next(request)
    finally:
        _CURRENT_REQUEST.reset(token)


def _trusted_local_request(request: Request) -> bool:
    try:
        if not request.client or not ipaddress.ip_address(request.client.host).is_loopback:
            return False
        if request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return False
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
                return False
        if request.headers.get("sec-fetch-site") not in {None, "none", "same-origin"}:
            return False
        return True
    except ValueError:
        return False


def _check_admin(authorization: str | None):
    if LOCAL_MODE:
        request = _CURRENT_REQUEST.get()
        if not request or not _trusted_local_request(request):
            raise HTTPException(status_code=403, detail="Local management requires a trusted local request")
        return
    if ALLOW_NO_ADMIN_AUTH:
        return
    candidates = []
    if authorization:
        parts = authorization.split(" ", 1)
        candidates.append(parts[1] if len(parts) == 2 else parts[0])

    if not any(t and secrets.compare_digest(t, ADMIN_TOKEN) for t in candidates):
        raise HTTPException(status_code=401, detail="Invalid admin token")


def _check_client_auth(
    authorization: str | None,
    x_api_key: str | None,
    *,
    consume_quota: bool = True,
):
    """Validate a client API key and atomically reserve its daily quota."""
    keys = db.list_api_keys()
    if not keys:
        if ALLOW_UNAUTHENTICATED_API and LAN_API_NETWORK is None:
            return None
        raise HTTPException(
            status_code=503,
            detail={"error": {"message": "No API keys configured", "type": "server_error"}},
        )

    token = ""
    if x_api_key:
        token = x_api_key
    elif authorization:
        parts = authorization.split(" ", 1)
        token = parts[1] if len(parts) == 2 else parts[0]

    if not token:
        raise HTTPException(status_code=401, detail={"error": {"message": "API key required", "type": "invalid_request_error"}})

    key_info = db.get_api_key_by_key(token)
    if not key_info:
        raise HTTPException(status_code=401, detail={"error": {"message": "Invalid API key", "type": "invalid_request_error"}})

    daily_limit = int(key_info.get("daily_limit") or 0)
    if consume_quota and not db.reserve_api_key_request(key_info["id"], daily_limit):
        raise HTTPException(
            status_code=429,
            detail={"error": {"message": "Daily API key request limit exceeded", "type": "rate_limit_error"}},
        )
    return key_info


def _validate_key_account(value, channel: str) -> int:
    """校验并归一化 API Key 的账号绑定值。0 = 不绑定，>0 = 只走该 accounts.id。"""
    try:
        account_id = max(0, int(value or 0))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="default_account must be a non-negative integer",
        )
    if not account_id:
        return 0
    account = db.get_account(account_id)
    if not account:
        raise HTTPException(status_code=400, detail=f"Account {account_id} does not exist")
    if str(account.get("provider") or "workbuddy") != channel:
        raise HTTPException(
            status_code=400,
            detail=f"Account {account_id} belongs to channel "
                   f"'{account.get('provider') or 'workbuddy'}', not '{channel}'",
        )
    return account_id


def _validate_key_site(value) -> str:
    """校验并归一化 API Key 的站点限定。'' = 不限，其余必须是 sites.SITE_GROUPS。"""
    text = str(value or "").strip().lower()
    if text in ("", *sites.SITE_GROUPS):
        return text
    raise HTTPException(
        status_code=400,
        detail=f"default_site must be one of: '', {', '.join(sites.SITE_GROUPS)}",
    )


def _apply_key_account_pin(api_key_info: dict | None) -> None:
    """按 API Key 的 default_account / default_site 限定本次请求的账号池。

    只在请求入口调用一次：写入 contextvars 后，本次请求的异步生成器与
    run_in_threadpool 都会继承它，所以流式响应里选号也生效。
    刻意不在 finally 里复位 —— 端点返回后流式消费才真正开始，提前复位会丢失绑定。
    """
    info = api_key_info or {}
    auth_manager.set_pinned_account(info.get("default_account"))
    auth_manager.set_pinned_site(info.get("default_site"))


def _reserve_client_quota(key_info: dict | None):
    if not key_info:
        return
    daily_limit = int(key_info.get("daily_limit") or 0)
    if not db.reserve_api_key_request(key_info["id"], daily_limit):
        raise HTTPException(
            status_code=429,
            detail={"error": {"message": "Daily API key request limit exceeded", "type": "rate_limit_error"}},
        )


def _validate_key_channel(channel: str) -> str:
    value = str(channel or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="default_channel is required")
    if value not in KNOWN_CHANNEL_SET:
        raise HTTPException(status_code=400, detail=f"Unknown channel '{value}'")
    if not providers.is_channel_enabled(value) or providers.get_provider(value) is None:
        raise HTTPException(status_code=400, detail=f"Channel '{value}' is not enabled")
    return value


def _check_model_access(api_key_info: dict | None, original: str, inner: str, channel: str):
    if not api_key_info or not api_key_info.get("allowed_models"):
        return
    provider = providers.get_provider(channel)
    translated = provider.translate_model(inner) if provider else inner
    allowed = set(api_key_info["allowed_models"])
    candidates = {original, inner, translated, f"{channel}/{inner}", f"{channel}/{translated}"}
    if allowed.isdisjoint(candidates):
        raise HTTPException(
            status_code=403,
            detail={"error": {"message": f"Model '{original}' not allowed for this API key", "type": "invalid_request_error"}},
        )


async def _read_json(request: Request, *, allow_empty: bool = False):
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Request body is too large")
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw and allow_empty:
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Request body must be valid JSON")


async def _read_json_object(request: Request, *, allow_empty: bool = False) -> dict:
    data = await _read_json(request, allow_empty=allow_empty)
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return data


def _invalid_reasoning_http(exc: InvalidReasoningControl) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "error": {
                "message": str(exc),
                "type": "invalid_request_error",
                "code": "invalid_reasoning_control",
            }
        },
    )


async def _gather_limited(accounts: list[dict], operation, limit: int = 4) -> list[dict]:
    semaphore = asyncio.Semaphore(max(1, limit))

    async def run(account: dict):
        async with semaphore:
            return await operation(account)

    return list(await asyncio.gather(*(run(account) for account in accounts)))


# ============================================================
# OpenAI 兼容端点
# ============================================================

@app.get("/health")
async def health():
    accounts = db.list_accounts()
    keys = db.list_api_keys()
    channels = {}
    for channel in providers.enabled_provider_ids():
        rows = db.list_accounts(provider=channel)
        channels[channel] = {
            "accounts": len(rows),
            "active": sum(1 for account in rows if account.get("status") == "active"),
            "loaded": providers.get_provider(channel) is not None,
        }
    return {
        "status": "ok",
        "instance": _instance_id(),
        "version": VERSION,
        "accounts": len(accounts),
        "active_accounts": sum(1 for account in accounts if account.get("status") == "active"),
        "active_keys": sum(1 for key in keys if key.get("status") == "active"),
        "channels": channels,
    }


def collect_v1_models() -> list[dict]:
    """Aggregate per-channel catalogs for GET /v1/models. WorkBuddy is bare + namespaced."""
    from buddy2api.model_capacity import discovery_capacity
    from buddy2api.model_reasoning import discovery_reasoning
    data = []
    workbuddy = providers.get_provider("workbuddy")
    wb_models = workbuddy.list_models() if workbuddy else db.get_setting("models", proxy.DEFAULT_MODELS)
    for item in wb_models:
        mid = item["id"] if isinstance(item, dict) else str(item)
        data.append({
            "id": mid,
            "object": "model",
            "created": 0,
            "owned_by": "buddy2api",
            "channel": "workbuddy",
            **discovery_capacity(item),
            **discovery_reasoning(item),
        })
        data.append({
            "id": f"workbuddy/{mid}",
            "object": "model",
            "created": 0,
            "owned_by": "buddy2api",
            "channel": "workbuddy",
            **discovery_capacity(item),
            **discovery_reasoning(item),
        })
    for channel in providers.enabled_provider_ids():
        if channel == "workbuddy":
            continue
        provider = providers.get_provider(channel)
        if provider is None:
            continue
        for item in provider.list_models():
            mid = item["id"] if isinstance(item, dict) else str(item)
            data.append({
                "id": f"{channel}/{mid}",
                "object": "model",
                "created": 0,
                "owned_by": "buddy2api",
                "channel": channel,
                **discovery_capacity(item),
                **discovery_reasoning(item),
            })
    return data


@app.get("/v1/models")
async def list_models(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
):
    api_key_info = await run_in_threadpool(
        lambda: _check_client_auth(authorization, x_api_key, consume_quota=False)
    )
    _apply_key_account_pin(api_key_info)
    return {"object": "list", "data": collect_v1_models()}


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
):
    api_key_info = await run_in_threadpool(
        lambda: _check_client_auth(authorization, x_api_key, consume_quota=False)
    )
    _apply_key_account_pin(api_key_info)
    payload = await _read_json_object(request)

    messages = payload.get("messages") or []
    if not isinstance(messages, list) or not messages or not all(isinstance(message, dict) for message in messages):
        raise HTTPException(status_code=400, detail={"error": {"message": "messages is required", "type": "invalid_request_error"}})
    if "model" in payload and not isinstance(payload["model"], str):
        raise HTTPException(status_code=400, detail={"error": {"message": "model must be a string", "type": "invalid_request_error"}})
    try:
        payload = normalize_chat_reasoning(payload)
    except InvalidReasoningControl as exc:
        raise _invalid_reasoning_http(exc) from exc
    # Codex 类型 Key：自动应用内容清洗 + 工具过滤
    if api_key_info and api_key_info.get("client_type") == "codex":
        payload = responses.apply_codex_sanitize(payload)

    bound = router.bind_http(payload, api_key_info)
    _check_model_access(api_key_info, bound.original, bound.inner, bound.channel)
    await router.ensure_usable(bound.channel)
    await run_in_threadpool(_reserve_client_quota, api_key_info)

    result = await router.chat_after_bind(bound, payload, api_key_info)

    if result[0] == "error":
        status, detail = result[1]
        return JSONResponse(status_code=status, content=detail)
    elif result[0] == "json":
        return JSONResponse(content=result[1])
    elif result[0] == "stream":
        return StreamingResponse(
            result[1],
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


@app.post("/v1/responses")
async def resp_responses(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
):
    """OpenAI Responses API 兼容端点（Codex wire_api="responses" 支持）。"""
    api_key_info = await run_in_threadpool(
        lambda: _check_client_auth(authorization, x_api_key, consume_quota=False)
    )
    _apply_key_account_pin(api_key_info)
    payload = await _read_json_object(request)
    if "input" not in payload:
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": "input is required", "type": "invalid_request_error"}},
        )
    if "model" in payload and not isinstance(payload["model"], str):
        raise HTTPException(status_code=400, detail={"error": {"message": "model must be a string", "type": "invalid_request_error"}})
    try:
        resolve_reasoning_control(payload, prefer_nested=True)
    except InvalidReasoningControl as exc:
        raise _invalid_reasoning_http(exc) from exc
    bound = router.bind_http(payload, api_key_info)
    _check_model_access(api_key_info, bound.original, bound.inner, bound.channel)
    await router.ensure_usable(bound.channel)
    await run_in_threadpool(_reserve_client_quota, api_key_info)
    try:
        result = await router.responses_after_bind(bound, payload, api_key_info)
    except Exception as e:
        import traceback
        sys.stderr.write(f"[responses] ERROR: {e}\n{traceback.format_exc()}\n")
        sys.stderr.flush()
        return JSONResponse(status_code=502, content={"error": {"message": f"internal bridge error: {e}", "type": "server_error"}})

    if result[0] == "error":
        status, detail = result[1]
        return JSONResponse(status_code=status, content=detail)
    elif result[0] == "json":
        return JSONResponse(content=result[1])
    elif result[0] == "stream":
        return StreamingResponse(
            result[1],
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


# ============================================================
# Admin API
# ============================================================

@app.get("/admin/channels")
async def admin_channels(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    env_set = bool((os.environ.get("CB_GATEWAY_PROVIDERS") or "").strip())
    in_container = auth_manager._running_in_container()
    items = []
    for channel in providers.enabled_provider_ids():
        provider = providers.get_provider(channel)
        items.append({
            "id": channel,
            "display_name": getattr(provider, "display_name", channel),
            "enabled": True,
            "loaded": provider is not None,
            "checkin_supported": bool(getattr(provider, "checkin_supported", False)),
            "env_locked": env_set,
            "host_auth_limited": bool(in_container and channel in {"qclaw", "qwenwork"}),
        })
    return {"channels": items, "known": list(KNOWN_CHANNEL_SET)}


@app.get("/admin/stats")
async def admin_stats(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    return await run_in_threadpool(db.get_stats)


@app.get("/admin/credit-summary")
async def admin_credit_summary(
    force: int = 0,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    return await control_plane.credit_summary(force=bool(force))


# --- Accounts ---

@app.get("/admin/accounts")
async def admin_list_accounts(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    accounts = db.list_accounts()
    # 上游明确判定「这个号不能用」的长冷却原因（14017 试用未激活 / 14018 积分耗尽 /
    # 11140 风控封禁…）。放在账号列表里，封号当天就能在管理页看到，不用翻日志。
    unavailable = auth_manager.account_unavailable_snapshot()
    result = []
    for a in accounts:
        s = auth_manager.get_account_status(a)
        blocked = unavailable.get(int(a["id"]))
        if blocked:
            s["unavailable_reason"] = blocked["reason"]
            s["unavailable_code"] = blocked["code"]
            s["unavailable_seconds_left"] = blocked["seconds_left"]
        s["phone"] = a.get("phone", "")
        s["account_type"] = a.get("account_type", "")
        s["enterprise_id"] = a.get("enterprise_id", "")
        s["domain"] = a.get("domain", "")
        s["weight"] = int(a.get("weight") or 1)
        s["priority"] = int(a.get("priority") or 0)
        s["credit_limit"] = float(a.get("credit_limit") or 0)
        s["provider"] = a.get("provider") or "workbuddy"
        # 只被显式绑定调用、不参与自动选路（见 auth_manager.is_route_excluded）
        s["route_excluded"] = auth_manager.is_route_excluded(a)
        result.append(s)
    return result


@app.get("/admin/accounts/discover")
async def admin_discover_accounts(
    auth_dir: str | None = None,
    channel: str | None = None,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    try:
        return await run_in_threadpool(control_plane.discover, channel, auth_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/admin/accounts/import")
async def admin_import_accounts(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request)
    channel = str(data.get("channel") or "workbuddy").strip() or "workbuddy"
    token = str(data.get("preview_token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="preview_token is required")
    paths = data.get("paths")
    if paths is not None and (
        not isinstance(paths, list) or not all(isinstance(item, str) for item in paths)
    ):
        raise HTTPException(status_code=400, detail="paths must be an array of strings")
    try:
        return await run_in_threadpool(
            control_plane.import_channel, channel, token, paths, data.get("auth_dir")
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/admin/accounts/scan")
async def admin_scan_accounts(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request, allow_empty=True)
    auth_dir = data.get("auth_dir") if isinstance(data, dict) else None
    return await run_in_threadpool(auth_manager.auto_scan_and_import, auth_dir)


# ============================================================
# 无感登录（OAuth state 轮询）
#
# 桌面端新版 auth 文件是 `$wbEncrypted` 信封，网关读不出明文 token；
# 官方插件 OAuth 接口仍直接下发明文 token，这条路径与信封无关。
# 见 buddy2api/seamless_login.py 的模块说明。
# ============================================================

@app.post("/admin/accounts/seamless-login/start-pending")
async def admin_seamless_login_start_pending(authorization: str | None = Header(default=None)):
    """一键给所有「需要登录」的账号各生成授权链接（界面一次点击拿到全部链接）。"""
    _check_admin(authorization)
    try:
        return await run_in_threadpool(seamless_login.start_for_pending)
    except seamless_login.SeamlessLoginError as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:240]) from exc


@app.post("/admin/accounts/seamless-login/start")
async def admin_seamless_login_start(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request, allow_empty=True)
    # 站点必须显式选：国内版与国际版的 OAuth 是两个 host，platform 标识也不同。
    # 不传时默认国内版；前端按已导入账号的站点分布预选。
    site = str((data or {}).get("site") or seamless_login.DEFAULT_SITE).strip()
    expect_uid = str((data or {}).get("expect_uid") or "").strip()
    try:
        return await run_in_threadpool(seamless_login.start, site, expect_uid)
    except seamless_login.SeamlessLoginError as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:240]) from exc


@app.get("/admin/accounts/seamless-login/sites")
async def admin_seamless_login_sites(authorization: str | None = Header(default=None)):
    """可选的授权站点及其已导入账号数，供前端默认选中。"""
    _check_admin(authorization)
    return {"sites": await run_in_threadpool(seamless_login.available_sites)}


@app.get("/admin/accounts/seamless-login/poll")
async def admin_seamless_login_poll(
    login_id: str,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    try:
        result = await run_in_threadpool(seamless_login.poll, login_id)
    except seamless_login.SeamlessLoginError as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:240]) from exc

    # 授权成功即刷新一次：既验证新凭据真的可用，也让 expired/inactive 的
    # 账号借 refresh_token 的成功路径自动回到 active（见 auth_manager.refresh_token）。
    if result.get("status") == "done":
        account = db.get_account(int(result["account_id"]))
        if account and str(account.get("provider") or "workbuddy") == "workbuddy":
            try:
                result["refreshed"] = bool(await auth_manager.refresh_token(account))
            except Exception as exc:  # 刷新失败不影响凭据已入库的事实
                result["refreshed"] = False
                result["refresh_error"] = str(exc)[:200]
            fresh = db.get_account(int(result["account_id"]))
            if fresh:
                result["status_after"] = fresh.get("status")
    return result


@app.post("/admin/accounts")
async def admin_add_account(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request)
    provider_id = str(data.get("provider") or data.get("channel") or "").strip()
    if provider_id and provider_id != "workbuddy":
        provider = providers.get_provider(provider_id)
        if provider is None:
            raise HTTPException(status_code=400, detail=f"Channel '{provider_id}' is not enabled")
        parse_credentials = getattr(provider, "parse_credentials", None)
        if parse_credentials is None:
            raise HTTPException(status_code=400, detail=f"Channel '{provider_id}' does not support pasted credentials")
        try:
            parsed = parse_credentials(data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        upsert = getattr(provider, "upsert_account", None)
        if upsert is None and provider_id == "qclaw":
            result = upsert_qclaw_account(parsed)
        elif upsert is None:
            aid = db.add_account({**parsed, "provider": provider_id})
            result = {"id": aid, "updated": False}
        else:
            result = upsert(parsed)
        return {"id": result["id"], "status": "ok", "updated": result["updated"], "provider": provider_id}
    # 直接粘贴 auth JSON
    auth_data = data.get("auth", {})
    account_data = data.get("account", {})
    if not isinstance(auth_data, dict) or not isinstance(account_data, dict):
        raise HTTPException(status_code=400, detail="auth and account must be JSON objects")
    parsed = {
        "name": account_data.get("nickname", data.get("name", "")),
        "uid": account_data.get("uid", ""),
        "nickname": account_data.get("nickname", ""),
        "phone": account_data.get("phoneNumber", ""),
        "account_type": account_data.get("type", "personal"),
        "access_token": auth_data.get("accessToken", ""),
        "refresh_token": auth_data.get("refreshToken", ""),
        "expires_at": auth_data.get("expiresAt", 0),
        "refresh_expires_at": auth_data.get("refreshExpiresAt", 0),
        "domain": auth_data.get("domain", "www.codebuddy.cn"),
        "enterprise_id": account_data.get("enterpriseId", ""),
        "session_state": auth_data.get("sessionState", ""),
    }
    if not parsed["access_token"]:
        raise HTTPException(status_code=400, detail="No accessToken found in auth data")
    aid = db.add_account(parsed)
    return {"id": aid, "status": "ok"}


def _qclaw_provider():
    provider = providers.get_provider("qclaw")
    if provider is None:
        raise HTTPException(status_code=400, detail="Channel 'qclaw' is not enabled")
    return provider


@app.post("/admin/qclaw/import-path")
async def admin_qclaw_import_path(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    provider = _qclaw_provider()
    data = await _read_json_object(request)
    path = str(data.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    try:
        parsed = provider.import_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = upsert_qclaw_account(parsed)
    return {"id": result["id"], "status": "ok", "updated": result["updated"], "provider": "qclaw"}


@app.post("/admin/qclaw/login/start")
async def admin_qclaw_login_start(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    provider = _qclaw_provider()
    data = await _read_json_object(request, allow_empty=True)
    guid = str((data or {}).get("guid") or default_guid() or "").strip()
    if not guid:
        raise HTTPException(status_code=400, detail="guid is required (or login to official QClaw once)")
    return await provider.start_login(guid)


@app.post("/admin/qclaw/login/complete")
async def admin_qclaw_login_complete(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    provider = _qclaw_provider()
    data = await _read_json_object(request)
    from buddy2api.providers.qclaw.oauth import parse_callback

    guid = str(data.get("guid") or default_guid() or "").strip()
    callback = str(data.get("callback") or data.get("code") or "").strip()
    if not guid or not callback:
        raise HTTPException(status_code=400, detail="guid and callback/code are required")
    parsed_cb = parse_callback(callback)
    state = str(data.get("state") or parsed_cb.get("state") or "")
    try:
        parsed = await provider.complete_login(guid, parsed_cb["code"], state)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = upsert_qclaw_account(parsed)
    return {"id": result["id"], "status": "ok", "updated": result["updated"], "provider": "qclaw"}


@app.put("/admin/accounts/{aid}")
async def admin_update_account(
    aid: int,
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request)
    allowed = {"name", "status", "weight", "priority", "credit_limit", "credit_baseline", "extra"}
    update_data = {k: data[k] for k in allowed if k in data}
    if "status" in update_data and update_data["status"] not in {"active", "inactive", "expired"}:
        raise HTTPException(status_code=400, detail="Invalid account status")
    if "extra" in update_data and not isinstance(update_data["extra"], dict):
        raise HTTPException(status_code=400, detail="extra must be an object")
    if "credit_limit" in update_data and "credit_baseline" not in update_data:
        account = db.get_account(aid)
        if not account:
            raise HTTPException(status_code=404, detail="Account not found")
        update_data["credit_baseline"] = float(account.get("total_credits") or 0)
    for field in ("weight", "priority", "credit_limit", "credit_baseline"):
        if field in update_data:
            try:
                update_data[field] = float(update_data[field]) if field.startswith("credit_") else int(update_data[field])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{field} must be numeric")
    if "weight" in update_data and update_data["weight"] < 1:
        raise HTTPException(status_code=400, detail="weight must be at least 1")
    db.update_account(aid, update_data)
    return {"status": "ok"}


@app.post("/admin/accounts/reset-request-counts")
async def admin_reset_request_counts(authorization: str | None = Header(default=None)):
    """把全部账号的请求计数归零，让选路重新回到同一水位。"""
    _check_admin(authorization)
    return {"status": "ok", "accounts": db.reset_account_request_counts()}


@app.delete("/admin/accounts/{aid}")
async def admin_delete_account(
    aid: int,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    db.delete_account(aid)
    # 路由/能力状态按账号 id 存在内存里，账号删了要一并清掉
    auth_manager.forget_account(aid)
    return {"status": "ok"}


@app.post("/admin/accounts/{aid}/refresh")
async def admin_refresh_account(
    aid: int,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    account = db.get_account(aid)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    channel = str(account.get("provider") or "workbuddy")
    if channel != "workbuddy":
        provider = providers.get_provider(channel)
        if provider is None:
            raise HTTPException(status_code=400, detail=f"Channel '{channel}' is not enabled")
        refresh = getattr(provider, "refresh", None)
        if refresh is None:
            raise HTTPException(status_code=400, detail=f"Channel '{channel}' does not support refresh")
        try:
            await refresh(account)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)[:240]) from exc
        return {"status": "ok"}
    ok = await auth_manager.refresh_token(account)
    return {"status": "ok" if ok else "failed"}


@app.post("/admin/accounts/{aid}/test")
async def admin_test_account(
    aid: int,
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    account = db.get_account(aid)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    data = await _read_json_object(request, allow_empty=True)
    model = data.get("model") if isinstance(data, dict) else None
    prompt = data.get("prompt") if isinstance(data, dict) else None
    channel = str(account.get("provider") or "workbuddy")
    if channel != "workbuddy":
        provider = providers.get_provider(channel)
        if provider is None:
            raise HTTPException(status_code=400, detail=f"Channel '{channel}' is not enabled")
        test = getattr(provider, "test_chat", None)
        if test is None:
            raise HTTPException(status_code=400, detail=f"Channel '{channel}' does not support account test")
        default_prompt = "请回复：pong" if channel == "traework" else "ping"
        return await test(account, model or "auto", prompt or default_prompt)
    return await proxy.test_account_chat(account, model or "auto", prompt or "ping")


@app.get("/admin/accounts/{aid}/resources")
async def admin_account_resources(
    aid: int,
    force: int = 0,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    account = db.get_account(aid)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    channel = str(account.get("provider") or "workbuddy")
    if channel != "workbuddy":
        provider = providers.get_provider(channel)
        if provider is None:
            raise HTTPException(status_code=400, detail=f"Channel '{channel}' is not enabled")
        fetch_quota = getattr(provider, "fetch_quota", None)
        if fetch_quota is None:
            return {
                "ok": True,
                "unsupported": True,
                "account_id": aid,
                "unit": "unknown",
                "remaining": None,
                "message": "quota API not available",
            }
        snapshot = await fetch_quota(account)
        extra = getattr(snapshot, "extra", None) or {}
        if not isinstance(extra, dict):
            extra = {}
        unit = str(getattr(snapshot, "unit", "") or "unknown")
        remaining = getattr(snapshot, "remaining", None)
        unsupported = bool(getattr(snapshot, "unsupported", False))
        credit_remaining = remaining if unit == "credit" and not unsupported else None
        return {
            "ok": bool(getattr(snapshot, "ok", False)),
            "account_id": aid,
            "unit": unit,
            "remaining": remaining,
            "used": extra.get("used"),
            "limit": extra.get("limit"),
            "total_dosage": credit_remaining,
            "available_total": credit_remaining,
            "unsupported": unsupported,
            "message": getattr(snapshot, "message", "") or "",
            "packages": [],
        }
    return await auth_manager.fetch_account_resources(account, force=bool(force))


@app.get("/admin/accounts/{aid}/checkin")
async def admin_checkin_status(
    aid: int,
    force: int = 0,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    account = db.get_account(aid)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    return await auth_manager.fetch_checkin_status(account, force=bool(force))


@app.post("/admin/accounts/health-probe")
async def admin_probe_accounts_health(
    request: Request,
    authorization: str | None = Header(default=None),
):
    """健康巡检：逐个账号真发一条最小请求，按上游业务码判定能不能用。

    与 scripts/account_probe.py 同一套语义；这里给管理页的「健康巡检」按钮用。
    会真的打上游（每个账号一次、max_tokens=4），所以只在用户点击时执行。
    """
    _check_admin(authorization)
    try:
        payload = await _read_json_object(request)
    except Exception:
        payload = {}
    channels = payload.get("channels")
    if isinstance(channels, str):
        channels = [channels]
    if channels is not None and not isinstance(channels, list):
        raise HTTPException(status_code=400, detail="channels must be a list")
    account_ids = payload.get("account_ids")
    if account_ids is not None and not isinstance(account_ids, list):
        raise HTTPException(status_code=400, detail="account_ids must be a list")
    model = str(payload.get("model") or "").strip() or None
    kwargs = {
        "channel_filter": channels,
        "account_ids": [int(value) for value in account_ids] if account_ids else None,
        "mark": payload.get("mark", True) is not False,
    }
    if model:
        kwargs["model"] = model
    try:
        return await control_plane.probe_accounts_health(**kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/admin/accounts/checkin-status-all")
async def admin_checkin_status_all(
    force: int = 0,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    return await control_plane.checkin_status_all(force=bool(force))


@app.post("/admin/accounts/{aid}/checkin")
async def admin_claim_checkin(
    aid: int,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    account = db.get_account(aid)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    result = await auth_manager.claim_daily_checkin(account)
    if result.get("ok"):
        result["resources"] = await auth_manager.fetch_account_resources(account, force=True)
    return result


@app.post("/admin/accounts/checkin-all")
async def admin_claim_all_checkin(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request, allow_empty=True)
    channels = data.get("channels") if isinstance(data, dict) else None
    if channels is not None and (
        not isinstance(channels, list) or not all(isinstance(item, str) for item in channels)
    ):
        raise HTTPException(status_code=400, detail="channels must be an array of strings")
    return await control_plane.checkin_all(channels)


# --- API Keys ---

@app.get("/admin/api-keys")
async def admin_list_keys(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    return db.list_api_keys(include_secret=True)


@app.post("/admin/api-keys")
async def admin_create_key(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request)
    name = str(data.get("name", "")).strip()[:120]
    allowed = data.get("allowed_models")
    if allowed is not None and (
        not isinstance(allowed, list) or not all(isinstance(model, str) for model in allowed)
    ):
        raise HTTPException(status_code=400, detail="allowed_models must be an array of strings")
    try:
        daily_limit = max(0, int(data.get("daily_limit") or 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="daily_limit must be a non-negative integer")
    client_type = data.get("client_type", "custom")
    if client_type not in {"custom", "codex"}:
        raise HTTPException(status_code=400, detail="Invalid client_type")
    if "default_channel" not in data or data.get("default_channel") in (None, ""):
        raise HTTPException(status_code=400, detail="default_channel is required")
    default_channel = _validate_key_channel(data.get("default_channel"))
    default_account = _validate_key_account(data.get("default_account"), default_channel)
    default_site = _validate_key_site(data.get("default_site"))
    if default_site and default_account:
        account = db.get_account(default_account)
        if account and sites.site_group(account.get("domain")) != default_site:
            raise HTTPException(
                status_code=400,
                detail=f"Account {default_account} does not belong to site '{default_site}'",
            )
    # 生成 sk- 前缀的 key
    key = f"sk-cb-{secrets.token_urlsafe(32)}"
    kid = db.add_api_key(
        key, name, allowed, daily_limit, client_type,
        default_channel=default_channel, default_account=default_account,
        default_site=default_site,
    )
    return {
        "id": kid,
        "key": key,
        "status": "ok",
        "default_channel": default_channel,
        "default_account": default_account,
        "default_site": default_site,
    }


@app.put("/admin/api-keys/{kid}")
async def admin_update_key(
    kid: int,
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request)
    if "daily_limit" in data:
        try:
            data["daily_limit"] = max(0, int(data["daily_limit"] or 0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="daily_limit must be a non-negative integer")
    if "status" in data and data["status"] not in {"active", "inactive"}:
        raise HTTPException(status_code=400, detail="Invalid API key status")
    if "client_type" in data and data["client_type"] not in {"custom", "codex"}:
        raise HTTPException(status_code=400, detail="Invalid client_type")
    if "default_channel" in data:
        data["default_channel"] = _validate_key_channel(data.get("default_channel"))
    if "default_account" in data:
        # 校验要用「生效后」的通道：只改绑定时沿用该 Key 已有的 default_channel。
        channel = str(data.get("default_channel") or "").strip()
        if not channel:
            existing = next((k for k in db.list_api_keys() if int(k["id"]) == kid), None)
            channel = str((existing or {}).get("default_channel") or "workbuddy")
        data["default_account"] = _validate_key_account(data.get("default_account"), channel)
    if "default_site" in data:
        data["default_site"] = _validate_key_site(data.get("default_site"))
    if "default_account" in data or "default_site" in data:
        # 站点限定与账号绑定冲突（绑了国际版账号却限定国内版）只会让请求永远无可用
        # 账号，所以在写入时就报 400，而不是留到调用时才 503。两个字段都可能只改
        # 其中一个，所以要用「生效后」的组合判定。
        existing = next((k for k in db.list_api_keys() if int(k["id"]) == kid), None) or {}
        site = str(data.get("default_site", existing.get("default_site") or "") or "")
        pinned = int(data.get("default_account", existing.get("default_account") or 0) or 0)
        if site and pinned:
            account = db.get_account(pinned)
            if account and sites.site_group(account.get("domain")) != site:
                raise HTTPException(
                    status_code=400,
                    detail=f"Account {pinned} does not belong to site '{site}'; "
                           f"clear the account binding first",
                )
    if "allowed_models" in data and (
        data["allowed_models"] is not None
        and (not isinstance(data["allowed_models"], list) or not all(isinstance(model, str) for model in data["allowed_models"]))
    ):
        raise HTTPException(status_code=400, detail="allowed_models must be an array of strings")
    db.update_api_key(kid, data)
    return {"status": "ok"}


@app.delete("/admin/api-keys/{kid}")
async def admin_delete_key(
    kid: int,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    db.delete_api_key(kid)
    return {"status": "ok"}


# --- Logs ---

@app.get("/admin/logs")
async def admin_logs(
    limit: int = 100,
    offset: int = 0,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    return db.list_logs(max(1, min(500, limit)), max(0, offset))


@app.get("/admin/logs/search")
async def admin_logs_search(
    q: str | None = None,
    status: str = "all",
    account_id: str | None = None,
    api_key_id: str | None = None,
    model: str | None = None,
    limit: int = 100,
    offset: int = 0,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    if account_id not in (None, "", "all") and not str(account_id).isdigit():
        raise HTTPException(status_code=400, detail="account_id must be numeric")
    if api_key_id not in (None, "", "all") and not str(api_key_id).isdigit():
        raise HTTPException(status_code=400, detail="api_key_id must be numeric")
    return db.search_logs({
        "q": q or "",
        "status": status,
        "account_id": account_id,
        "api_key_id": api_key_id,
        "model": model or "",
        "limit": limit,
        "offset": offset,
    })


# --- Settings ---

def _lan_base_url(network: ipaddress.IPv4Network, port: int) -> str | None:
    # 仅向系统查询到该网段的路由，不发送数据包。多网卡时避免展示 VPN 或 Docker 地址。
    target = network[1] if network.num_addresses > 1 else network[0]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((str(target), 9))
            address = ipaddress.IPv4Address(sock.getsockname()[0])
    except OSError:
        return None
    if address not in network:
        return None
    return f"http://{address}:{port}/v1"


@app.get("/admin/settings")
async def admin_get_settings(request: Request, authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    settings = db.get_all_settings()
    if LAN_API_NETWORK is not None:
        settings["lan_api"] = {
            "cidr": str(LAN_API_NETWORK),
            "base_url": _lan_base_url(LAN_API_NETWORK, request.scope["server"][1]),
        }
    return settings


@app.put("/admin/settings")
async def admin_update_settings(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request)
    allowed_settings = {"backend_url", "default_domain", "timeout", "auth_failure_threshold"}
    unknown = set(data) - allowed_settings
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unsupported settings: {', '.join(sorted(unknown))}")
    if "timeout" in data:
        try:
            data["timeout"] = max(5, min(600, int(data["timeout"])))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="timeout must be an integer between 5 and 600")
    if "auth_failure_threshold" in data:
        try:
            data["auth_failure_threshold"] = max(1, min(20, int(data["auth_failure_threshold"])))
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail="auth_failure_threshold must be an integer between 1 and 20",
            )
    if "backend_url" in data:
        backend_url = str(data["backend_url"]).strip().rstrip("/")
        if not backend_url.startswith("https://"):
            raise HTTPException(status_code=400, detail="backend_url must use HTTPS")
        data["backend_url"] = backend_url
    for k, v in data.items():
        db.set_setting(k, v)
    return {"status": "ok"}


# --- Models ---

@app.get("/admin/models")
async def admin_get_models(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    return db.get_setting("models", proxy.DEFAULT_MODELS)


@app.get("/admin/models/catalogs")
async def admin_get_model_catalogs(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    return catalog.catalog_snapshot()


@app.post("/admin/models/refresh")
async def admin_refresh_models(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    return await catalog.refresh_supplier_catalogs()


@app.put("/admin/models")
async def admin_update_models(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json(request)
    if not isinstance(data, list) or not all(
        isinstance(model, dict) and isinstance(model.get("id"), str) and model.get("id")
        for model in data
    ):
        raise HTTPException(status_code=400, detail="Models must be an array of objects with an id")
    db.set_setting("models", data)
    return {"status": "ok"}


@app.post("/admin/models/catalogs")
async def admin_upsert_catalog_model(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    data = await _read_json_object(request)
    channel = str(data.get("channel") or "").strip()
    model_id = str(data.get("id") or data.get("model") or "").strip()
    name = str(data.get("name") or "").strip()
    try:
        return catalog.upsert_model(channel, model_id, name)
    except catalog.CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/admin/models/catalogs")
async def admin_remove_catalog_model(
    channel: str,
    model_id: str,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    try:
        return catalog.remove_model(channel, model_id)
    except catalog.CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --- Codex 一键配置 ---

@app.post("/admin/codex/setup")
async def admin_codex_setup(
    request: Request,
    authorization: str | None = Header(default=None),
):
    """一键配置 Codex：写入 config.toml 和 auth.json。"""
    _check_admin(authorization)
    data = await _read_json_object(request)
    api_key = str(data.get("api_key", "")).strip()
    if not api_key.startswith("sk-cb-") or len(api_key) > 256:
        raise HTTPException(status_code=400, detail="api_key is required")

    codex_dir = Path.home() / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)

    config_path = codex_dir / "config.toml"
    auth_path = codex_dir / "auth.json"

    # 备份现有文件
    results = {"backed_up": [], "written": [], "config_path": str(config_path), "auth_path": str(auth_path)}
    for p in [config_path, auth_path]:
        if p.exists():
            bak = p.with_suffix(p.suffix + ".bak")
            _atomic_write(bak, p.read_bytes())
            results["backed_up"].append(str(bak))

    # 读取现有 config.toml，保留 marketplaces 等非冲突段
    existing_config = ""
    if config_path.exists():
        existing_config = config_path.read_text(encoding="utf-8")

    # 构建新的 config.toml
    # 保留 [marketplaces.*] 和 [projects.*] 和 [desktop] 段，替换/插入顶层和 provider
    new_lines = []
    in_skip_section = False
    skip_section_prefixes = ["[model_providers", "model ", "model=", "model_provider"]

    for line in existing_config.splitlines():
        stripped = line.strip()
        # 跳过旧的 model / model_provider / [model_providers.*] 行
        if any(stripped.startswith(prefix) for prefix in ["model =", "model=", "model_provider"]):
            continue
        if stripped.startswith("[model_providers"):
            in_skip_section = True
            continue
        if in_skip_section:
            if stripped.startswith("[") and not stripped.startswith("[model_providers"):
                in_skip_section = False
                new_lines.append(line)
            else:
                continue
        else:
            new_lines.append(line)

    # 在文件开头插入 model 和 provider 配置
    codex_config = f'''model = "auto"
model_provider = "buddy2api"

[model_providers.buddy2api]
name = "Buddy2api"
base_url = "http://127.0.0.1:8787/v1"
wire_api = "responses"
env_key = "OPENAI_API_KEY"

'''
    # 保留原有内容（去掉了旧 model 配置）
    preserved = "\n".join(new_lines).strip()
    final_config = codex_config + ("\n" + preserved if preserved else "")
    _atomic_write(config_path, final_config)
    results["written"].append(str(config_path))

    # 写 auth.json
    import json as _json
    auth_content = _json.dumps({"OPENAI_API_KEY": api_key}, indent=2)
    _atomic_write(auth_path, auth_content)
    results["written"].append(str(auth_path))

    # 当前进程保留变量；持久化凭据只写入权限受限的 auth.json。
    os.environ["OPENAI_API_KEY"] = api_key

    results["status"] = "ok"
    results["message"] = "Codex 配置已写入。请完全关闭 Codex 后重新打开。"
    return results


@app.get("/admin/codex/status")
async def admin_codex_status(authorization: str | None = Header(default=None)):
    """检查 Codex 配置状态。"""
    _check_admin(authorization)
    codex_dir = Path.home() / ".codex"
    config_path = codex_dir / "config.toml"
    auth_path = codex_dir / "auth.json"

    result = {
        "codex_dir_exists": codex_dir.exists(),
        "config_exists": config_path.exists(),
        "auth_exists": auth_path.exists(),
        "config_has_buddy2api": False,
        "config_wire_api": None,
        "config_model": None,
        "auth_has_key": False,
    }

    if config_path.exists():
        content = config_path.read_text(encoding="utf-8")
        result["config_has_buddy2api"] = "buddy2api" in content
        for line in content.splitlines():
            s = line.strip()
            if s.startswith("wire_api"):
                result["config_wire_api"] = s.split("=", 1)[1].strip().strip('"')
            elif s.startswith("model ") or s.startswith("model="):
                result["config_model"] = s.split("=", 1)[1].strip().strip('"')

    if auth_path.exists():
        try:
            import json as _json
            auth = _json.loads(auth_path.read_text(encoding="utf-8"))
            result["auth_has_key"] = bool(auth.get("OPENAI_API_KEY"))
        except Exception:
            pass

    return result


# --- Model Aliases ---

@app.get("/admin/aliases")
async def admin_get_aliases(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    import buddy2api.aliases as aliases

    return aliases.snapshot()


@app.put("/admin/aliases")
async def admin_update_aliases(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    import buddy2api.aliases as aliases

    data = await _read_json_object(request)
    try:
        aliases.save_user_aliases(data)
    except aliases.AliasError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok"}


@app.get("/admin/site-preference")
async def admin_get_site_preference(authorization: str | None = Header(default=None)):
    _check_admin(authorization)
    import buddy2api.site_preference as site_preference

    return site_preference.snapshot()


@app.put("/admin/site-preference")
async def admin_update_site_preference(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _check_admin(authorization)
    import buddy2api.site_preference as site_preference

    data = await _read_json_object(request)
    try:
        cleaned = site_preference.clean(data)
    except site_preference.SitePreferenceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.set_setting("model_site_preference", cleaned)
    return {"status": "ok", **site_preference.snapshot()}


# ============================================================
# Web UI
# ============================================================

def _render_index_html() -> str:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    html = html.replace("/* LOCAL_MODE */ false", "true" if LOCAL_MODE else "false")
    for local, remote in VENDOR_ASSETS.items():
        html = html.replace(remote, f"/vendor/{local}")
    return html.replace("__APP_VERSION__", VERSION)


@app.get("/")
async def index(request: Request):
    response = HTMLResponse(
        _render_index_html(),
        headers={"Cache-Control": "no-store", "Content-Security-Policy": "frame-ancestors 'none'"},
    )
    return response


@app.get("/vendor/{filename}")
async def vendor_asset(filename: str):
    if filename not in VENDOR_ASSETS:
        raise HTTPException(status_code=404, detail="not found")
    path = VENDOR_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(
        path,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ============================================================
# 启动
# ============================================================

def _instance_id():
    return hashlib.sha256(str(db.DB_PATH.resolve()).encode()).hexdigest()


def _lock_database():
    path = Path(str(db.DB_PATH.resolve()) + ".instance.lock.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            if not handle.read(1):
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError("This database is already in use by another Buddy2api instance")
    return handle


def _open_when_ready(server, url):
    while not server.started and not server.should_exit:
        time.sleep(0.1)
    if server.started:
        webbrowser.open(url)


def _debugger_replaced_asyncio_run() -> bool:
    """当前进程里的 `asyncio.run` 是否已被调试器（pydevd/nest_asyncio）换掉。

    PyCharm <= 2025.1 的 pydevd 会把 `asyncio.run` 换成自己那份 `_patch_asyncio.run`，
    而它不接受 `loop_factory` 关键字（uvicorn 0.52 的 `Server.run` 会传，见
    https://github.com/Kludex/uvicorn/issues/2737），于是调试时启动直接 TypeError。
    正常运行时 `asyncio.run` 就是标准库的，返回 False。
    """
    return getattr(asyncio.run, "__module__", "") != "asyncio.runners"


def _serve_without_uvicorn_runner(server, listener) -> None:
    """绕开 `Server.run` 的 `asyncio.Runner`，直接用事件循环驱动 `Server.serve`。

    只在调试器换掉了 `asyncio.run` 时走这条路；`get_loop_factory()` 仍会被调用，
    所以 uvloop 之类的自定义 loop 工厂照常生效。
    """
    loop_factory = server.config.get_loop_factory()
    loop = loop_factory() if loop_factory else asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(server.serve(sockets=[listener]))
    finally:
        try:
            asyncio.set_event_loop(None)
        finally:
            loop.close()


def _lan_network(value: str) -> ipaddress.IPv4Network:
    network = ipaddress.IPv4Network(value)
    private_ranges = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not any(network.subnet_of(ipaddress.IPv4Network(block)) for block in private_ranges):
        raise argparse.ArgumentTypeError("--lan-api requires a private IPv4 subnet, e.g. 192.168.1.0/24")
    return network


def main():
    global ADMIN_TOKEN, ALLOW_NO_ADMIN_AUTH, LOCAL_MODE, LAN_API_NETWORK

    ap = argparse.ArgumentParser(description="Buddy 2 API")
    listen = ap.add_mutually_exclusive_group()
    listen.add_argument("--host", default="127.0.0.1")
    listen.add_argument("--lan-api", type=_lan_network, metavar="CIDR",
                        help="Allow API-key protected model requests from a private IPv4 subnet; keep management local.")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--admin-token", default=os.environ.get("CB_GATEWAY_ADMIN_TOKEN", ""),
                    help="Explicit management token; required for a non-loopback --host.")
    ap.add_argument("--no-browser", action="store_true", help="Do not open the local management page")
    ap.add_argument("--no-admin-auth", action="store_true",
                    help="Use automatic local management access with request-origin validation.")
    ap.add_argument("--log-level", default="warning", choices=["debug","info","warning","error"],
                    help="Log level")
    args = ap.parse_args()
    if not 1 <= args.port <= 65535:
        ap.error("--port must be between 1 and 65535")

    # 必须在任何出站请求之前执行：默认丢弃继承来的（会失效的）代理设置。
    outbound_proxy = _configure_outbound_proxy()

    if args.no_admin_auth and args.host not in {"127.0.0.1", "localhost", "::1"}:
        ap.error("--no-admin-auth can only be used with a loopback host")

    local_host = args.host in {"127.0.0.1", "localhost", "::1"}
    if not local_host and not args.admin_token:
        ap.error("Remote access requires --admin-token or CB_GATEWAY_ADMIN_TOKEN")
    LOCAL_MODE = local_host and (args.no_admin_auth or not args.admin_token)
    ALLOW_NO_ADMIN_AUTH = False
    ADMIN_TOKEN = "" if LOCAL_MODE else args.admin_token

    # --lan-api 只扩展模型接口；浏览器和重复启动检查仍走回环地址。
    LAN_API_NETWORK = args.lan_api
    local_address = "127.0.0.1" if args.host == "localhost" else args.host
    host = "0.0.0.0" if LAN_API_NETWORK is not None else local_address
    url_host = f"[{local_address}]" if ":" in local_address else local_address
    url = f"http://{url_host}:{args.port}"
    listener = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((host, args.port))
        listener.listen(128)
    except OSError as exc:
        listener.close()
        if local_host:
            import httpx
            for attempt in range(20):
                try:
                    with httpx.Client(trust_env=False, timeout=0.5) as client:
                        reply = client.get(url + "/health")
                    info = reply.json()
                    if reply.status_code == 200 and isinstance(info, dict) and info.get("instance") == _instance_id():
                        sys.stderr.write(f"Buddy2api is already running: {url}\n")
                        if not args.no_browser:
                            webbrowser.open(url)
                        return
                    break
                except (httpx.HTTPError, ValueError):
                    time.sleep(0.25)
        ap.error(f"Cannot listen on {url}: {exc}")
    try:
        instance_lock = _lock_database()
    except RuntimeError as exc:
        listener.close()
        ap.error(str(exc))

    db.init_db()
    # 长期不可用冷却落盘过：重启后必须先读回来，否则已被上游封掉的账号会以
    # 「零负载」身份重新回到候选池最前面，接着被派活、接着吃 11140。
    auth_manager.load_unavailable_state()

    startup = control_plane.startup_scan()
    sys.stderr.write(f"[startup] discover: {startup}\n")

    accounts = db.list_accounts()
    sys.stderr.write(f"\n")
    sys.stderr.write(f"  Buddy 2 API v{VERSION}\n")
    sys.stderr.write(f"  ========================\n")
    sys.stderr.write(f"  监听: http://{host}:{args.port}\n")
    if LAN_API_NETWORK is not None:
        sys.stderr.write(f"  局域网: {LAN_API_NETWORK} 仅限模型接口（需 API Key）；本机管理: {url}\n")
    sys.stderr.write(f"  账号: {len(accounts)} 个 ({sum(1 for a in accounts if a['status']=='active')} active)\n")
    sys.stderr.write(f"  通道: {', '.join(providers.enabled_provider_ids())}\n")
    sys.stderr.write(
        f"  启动导入: {'on' if control_plane.auto_import_enabled() else 'off (CB_GATEWAY_AUTO_IMPORT=1 可打开)'}\n"
    )
    sys.stderr.write(f"  出站代理: {outbound_proxy}\n")
    # 上游有渠道校验，TLS 指纹换一枚就等于自报「我不是官方客户端」。JA3 取决于
    # Python 链接的 OpenSSL 版本，换个解释器启动就会静默变化，所以每次启动都自检。
    warning = upstream_transport.fingerprint_warning()
    if warning:
        sys.stderr.write(f"  [警告] {warning}\n")
    else:
        sys.stderr.write("  出站指纹: 与官方客户端一致\n")
    sys.stderr.write(f"  Admin: {'local automatic access' if LOCAL_MODE else 'token required'}\n")
    if ADMIN_TOKEN:
        sys.stderr.write("  Admin Token: configured (hidden)\n")
    sys.stderr.write(f"  ========================\n\n")

    config = uvicorn.Config(app, host=host, port=args.port, log_level=args.log_level, proxy_headers=False)
    server = uvicorn.Server(config)
    if local_host and not args.no_browser:
        threading.Thread(target=_open_when_ready, args=(server, url), daemon=True).start()
    try:
        if _debugger_replaced_asyncio_run():
            _serve_without_uvicorn_runner(server, listener)
        else:
            server.run(sockets=[listener])
    except KeyboardInterrupt:
        # uvicorn 在优雅关闭结束后会按设计重新抛出 SIGINT（以便进程以信号方式退出），
        # Python 默认处理器把它变成 KeyboardInterrupt。uvicorn CLI 里有 `except KeyboardInterrupt: pass`
        # 兜底，而这里直接调用 Server.run，所以自行吞掉，避免 Ctrl+C 时打印无用 traceback。
        pass
    finally:
        listener.close()
        instance_lock.close()


if __name__ == "__main__":
    main()
