import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import buddy2api.server as server


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.setattr(server, "LOCAL_MODE", True)
    monkeypatch.setattr(server, "ALLOW_NO_ADMIN_AUTH", False)
    monkeypatch.setattr(server, "ADMIN_TOKEN", "unused")
    monkeypatch.setattr(server.db, "get_all_settings", lambda: {"timeout": 300})


def request(path="/admin/settings", *, peer="127.0.0.1", base="http://127.0.0.1:8787", headers=None, body=None):
    async def run():
        transport = httpx.ASGITransport(app=server.app, client=(peer, 12345))
        async with httpx.AsyncClient(transport=transport, base_url=base) as client:
            if body is not None:
                return await client.post(path, headers=headers, json=body)
            return await client.get(path, headers=headers)
    return asyncio.run(run())


def test_local_management_works_without_credentials_and_with_stale_credentials(local_mode):
    assert request().status_code == 200
    assert request(headers={"Cookie": "cb_gw_admin_token=stale", "Authorization": "Bearer stale"}).status_code == 200
    assert request(headers={"Origin": "http://127.0.0.1:8787", "Sec-Fetch-Site": "same-origin"}).status_code == 200


@pytest.mark.parametrize("kwargs", [
    {"peer": "192.168.1.10"},
    {"peer": "192.168.1.10", "headers": {"X-Forwarded-For": "127.0.0.1"}},
    {"base": "http://attacker.example:8787"},
    {"headers": {"Origin": "https://attacker.example"}},
    {"headers": {"Origin": "http://127.0.0.1:9999"}},
    {"headers": {"Origin": "null"}},
    {"headers": {"Sec-Fetch-Site": "cross-site"}},
    {"headers": {"Sec-Fetch-Site": "same-site"}},
])
@pytest.mark.parametrize("path", ["/", "/admin/settings"])
def test_local_mode_rejects_untrusted_requests(local_mode, kwargs, path):
    assert request(path, **kwargs).status_code == 403


@pytest.mark.parametrize("host,peer", [("localhost", "127.0.0.1"), ("[::1]", "::1")])
def test_local_aliases(local_mode, host, peer):
    assert request(base=f"http://{host}:8787", peer=peer).status_code == 200


def test_home_does_not_cache_or_disclose_tokens(local_mode, monkeypatch):
    response = request("/")
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    assert "const localMode=true;" in response.text
    monkeypatch.setattr(server, "LOCAL_MODE", False)
    monkeypatch.setattr(server, "ADMIN_TOKEN", "private-management-secret")
    response = request("/")
    assert "set-cookie" not in response.headers
    assert "private-management-secret" not in response.text
    assert "const localMode=false;" in response.text
    assert request().status_code == 401
    assert request(headers={"Cookie": "cb_gw_admin_token=private-management-secret"}).status_code == 401
    assert request(headers={"Authorization": "Bearer private-management-secret"}).status_code == 200


def test_client_api_key_is_still_required(local_mode, monkeypatch):
    monkeypatch.setattr(server, "ALLOW_UNAUTHENTICATED_API", False)
    monkeypatch.setattr(server.db, "list_api_keys", lambda: [])
    assert request("/v1/models").status_code == 503
    monkeypatch.setattr(server.db, "list_api_keys", lambda: [{"id": 1}])
    assert request("/v1/models").status_code == 401
    # Browser-based API clients keep using API keys and the configured CORS policy.
    assert request("/v1/models", headers={"Origin": "http://localhost:3000", "Sec-Fetch-Site": "cross-site"}).status_code == 401


@pytest.fixture
def lan_mode(local_mode, monkeypatch):
    monkeypatch.setattr(server, "LAN_API_NETWORK", server._lan_network("192.168.2.0/24"))
    return {"peer": "192.168.2.25", "base": "http://192.168.2.100:8787"}


def test_settings_lan_address_uses_matching_interface_and_listening_port(lan_mode, monkeypatch):
    sock = MagicMock()
    sock.return_value.__enter__.return_value.getsockname.return_value = ("192.168.2.100", 40000)
    monkeypatch.setattr(server, "socket", MagicMock(socket=sock))
    settings = request(base="http://127.0.0.1:9000").json()
    assert settings["lan_api"] == {"cidr": "192.168.2.0/24", "base_url": "http://192.168.2.100:9000/v1"}
    sock.return_value.__enter__.return_value.connect.assert_called_once_with(("192.168.2.1", 9))


def test_settings_no_incorrect_lan_url_on_wrong_or_missing_route(lan_mode, monkeypatch):
    sock = MagicMock()
    monkeypatch.setattr(server, "socket", MagicMock(socket=sock))
    route = sock.return_value.__enter__.return_value
    route.getsockname.return_value = ("172.17.0.1", 40000)
    assert request().json()["lan_api"]["base_url"] is None
    route.connect.side_effect = OSError("no route")
    assert request().json()["lan_api"]["base_url"] is None
    monkeypatch.setattr(server, "LAN_API_NETWORK", None)
    assert "lan_api" not in request().json()


def test_lan_models_require_client_key_even_if_anonymous_access_enabled(lan_mode, monkeypatch):
    monkeypatch.setattr(server, "ALLOW_UNAUTHENTICATED_API", True)
    assert request("/v1/models", **lan_mode).status_code == 503
    server.db.add_api_key("sk-cb-lan-test", "LAN")
    assert request("/v1/models", **lan_mode).status_code == 401
    assert request("/v1/models", headers={"Authorization": "Bearer invalid"}, **lan_mode).status_code == 401
    headers = {"X-Api-Key": "sk-cb-lan-test"}
    assert request("/v1/models", headers=headers, **lan_mode).json()["object"] == "list"
    assert request("/v1/models", headers=headers).status_code == 200
    assert request("/admin/settings").status_code == 200
    assert request("/health").status_code == 200


@pytest.mark.parametrize("path,body,dispatch", [
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hello"}]}, "chat_after_bind"),
    ("/v1/responses", {"input": "hello"}, "responses_after_bind"),
])
def test_lan_model_requests_reach_router_with_key(lan_mode, monkeypatch, path, body, dispatch):
    server.db.add_api_key("sk-cb-lan-test", "LAN")
    monkeypatch.setattr(server.router, "ensure_usable", AsyncMock(return_value=None))
    upstream = AsyncMock(return_value=("json", {"id": "ok"}))
    monkeypatch.setattr(server.router, dispatch, upstream)
    assert request(path, body=body, **lan_mode).status_code == 401
    headers = {"Authorization": "Bearer sk-cb-lan-test"}
    assert request(path, body=body, headers=headers, **lan_mode).json() == {"id": "ok"}
    upstream.assert_awaited_once()


@pytest.mark.parametrize("path", ["/", "/admin/settings", "/health", "/docs", "/openapi.json"])
def test_lan_only_shares_model_routes(lan_mode, monkeypatch, path):
    headers = {"Host": "127.0.0.1:8787", "X-Forwarded-For": "127.0.0.1", "Authorization": "Bearer unused"}
    assert request(path, headers=headers, **lan_mode).status_code == 403
    monkeypatch.setattr(server, "LOCAL_MODE", False)  # Explicit admin token must not open LAN management.
    assert request(path, headers=headers, **lan_mode).status_code == 403


@pytest.mark.parametrize("peer", ["192.168.3.25", "10.0.0.1", "203.0.113.1", "unknown"])
def test_lan_denies_other_networks_and_ignores_forwarded_headers(lan_mode, peer):
    server.db.add_api_key("sk-cb-lan-test", "LAN")
    headers = {"X-Forwarded-For": lan_mode["peer"], "X-Api-Key": "sk-cb-lan-test"}
    assert request("/v1/models", peer=peer, headers=headers).status_code == 403


@pytest.mark.parametrize("network", ["0.0.0.0/0", "192.168.0.0/15", "127.0.0.0/8", "::/0"])
def test_lan_flag_rejects_non_private_subnets(monkeypatch, network):
    monkeypatch.setattr(sys, "argv", ["buddy2api", "--lan-api", network])
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 2


def test_database_lock_releases_after_close(tmp_path, monkeypatch):
    monkeypatch.setattr(server.db, "DB_PATH", tmp_path / "test.db")
    first = server._lock_database()
    try:
        with pytest.raises(RuntimeError, match="already in use"):
            server._lock_database()
    finally:
        first.close()
    server._lock_database().close()


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_repeated_start_and_restart(tmp_path):
    # 包布局：server.py 现在在 buddy2api/ 内，从项目根用 `python -m buddy2api` 启动。
    root = Path(server.__file__).resolve().parent.parent
    port = unused_port()
    env = os.environ.copy()
    env.pop("CB_GATEWAY_ADMIN_TOKEN", None)
    env.update(CB_GATEWAY_DB_PATH=str(tmp_path / "gateway.db"), CB_GATEWAY_AUTO_IMPORT="0", CB_GATEWAY_PROVIDERS="workbuddy", CB_AUTH_DIR=str(tmp_path / "no-auth"))
    command = [sys.executable, "-m", "buddy2api", "--no-browser", "--port", str(port)]
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=1) as client:
        # Keep the browser's old credentials across process restarts.
        client.cookies.set("cb_gw_admin_token", "stale")
        for cycle in range(2):
            with open(tmp_path / f"server-{cycle}.log", "w") as log:
                process = subprocess.Popen(command, cwd=root, env=env, stdout=log, stderr=log)
                try:
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        assert process.poll() is None, (tmp_path / f"server-{cycle}.log").read_text()
                        try:
                            if client.get("/health").status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail("Server did not start")
                    assert client.get("/admin/settings").status_code == 200
                    duplicate = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=20)
                    assert duplicate.returncode == 0, duplicate.stderr
                    assert "already running" in duplicate.stderr
                    assert process.poll() is None
                    assert client.get("/admin/settings").status_code == 200
                    conflict = subprocess.run(command[:-1] + [str(unused_port())], cwd=root, env=env, capture_output=True, text=True, timeout=20)
                    assert conflict.returncode != 0
                    assert "already in use" in conflict.stderr
                finally:
                    process.terminate()
                    process.wait(timeout=10)


def test_remote_listener_requires_explicit_token(tmp_path):
    env = os.environ.copy()
    env.pop("CB_GATEWAY_ADMIN_TOKEN", None)
    env["CB_GATEWAY_DB_PATH"] = str(tmp_path / "never-created.db")
    result = subprocess.run([sys.executable, "-m", "buddy2api", "--host", "0.0.0.0", "--no-browser"], cwd=Path(server.__file__).resolve().parent.parent, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode != 0
    assert "Remote access requires" in result.stderr
    assert not (tmp_path / "never-created.db").exists()


def test_stock_asyncio_run_uses_uvicorn_runner():
    """标准库 asyncio.run 下走 uvicorn 自己的 Runner，不做特殊处理。"""
    assert server._debugger_replaced_asyncio_run() is False


def test_debugger_patched_asyncio_run_is_detected():
    """pydevd 换掉的 asyncio.run 必须被认出来。

    PyCharm <= 2025.1 的调试器用 nest_asyncio 把 asyncio.run 换成自己那份，
    它不接受 uvicorn 0.52 传入的 loop_factory，启动会直接 TypeError。
    """

    class Patched:
        def __call__(self, *args, **kwargs):  # pragma: no cover - 只测检测逻辑
            raise AssertionError("should not be called")

    patched = Patched()
    patched.__module__ = "pydevd_nest_asyncio"
    original = server.asyncio.run
    server.asyncio.run = patched
    try:
        assert server._debugger_replaced_asyncio_run() is True
    finally:
        server.asyncio.run = original


def test_debugger_fallback_drives_the_loop_directly(monkeypatch):
    """回退路径必须自己建/关循环，并把 sockets 原样交给 Server.serve。"""
    events = []

    class FakeLoop:
        def run_until_complete(self, coro):
            events.append("run_until_complete")
            try:
                coro.send(None)
            except StopIteration:
                pass

        def close(self):
            events.append("close")

    class FakeConfig:
        def get_loop_factory(self):
            events.append("loop_factory")
            return FakeLoop

    class FakeServer:
        config = FakeConfig()

        async def serve(self, sockets=None):
            events.append(("serve", sockets))

    monkeypatch.setattr(server.asyncio, "set_event_loop", lambda loop: events.append("set_event_loop"))
    listener = object()
    server._serve_without_uvicorn_runner(FakeServer(), listener)

    assert events == [
        "loop_factory",
        "set_event_loop",
        "run_until_complete",
        ("serve", [listener]),
        "set_event_loop",
        "close",
    ]
