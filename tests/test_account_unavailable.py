"""上游「这个账号本身不能用」的判定：必须和「限流」彻底分开。

背景（2026-09-25 / 09-26 的真实事故，库里有完整日志）：

- 账号 sunnylw1109 吃 `429 code=14017`（试用未激活）后，网关把它当**限流**处理 ——
  只给「账号 × 模型」900 秒冷却。冷却一过它就因为「零负载」回到候选池最前面，
  于是每 15 分钟被派一次活，连打 40 次 14017，全部白跑。
- 2026-09-26 四个账号吃 `403 code=11140`（账号级风控封禁）后同理，被反复重试了
  925 次。

上游把真正的判定放在 `error.data.code` 里，HTTP status 只是粗包装（14017/14018 是
429，11140 是 403，11102 是 400），所以只看 status 一定分不开这两件事。
"""

import asyncio
import time

import pytest

import buddy2api.auth_manager as auth_manager
import buddy2api.credential_crypto as credential_crypto
import buddy2api.database as db
import buddy2api.proxy as proxy


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "gateway.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setenv("CB_GATEWAY_MASTER_KEY", "pytest-master-key")
    credential_crypto.reset_cache()
    db.init_db()
    auth_manager.clear_all_account_unavailable()
    # `load_unavailable_state` 只读一次（幂等），这个标志是进程级的；
    # 测试之间必须重置，否则后面的用例会拿到上一轮的状态。
    auth_manager._unavailable_loaded = False
    yield path
    auth_manager.clear_all_account_unavailable()
    auth_manager._unavailable_loaded = False
    credential_crypto.reset_cache()


def _make_account(uid: str = "u1", domain: str = "www.workbuddy.ai") -> int:
    return db.add_account(
        {
            "name": uid,
            "uid": uid,
            "provider": "workbuddy",
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "domain": domain,
            "status": "active",
            "expires_at": 4_000_000_000_000,
        }
    )


# ---------------------------------------------------------------- 业务码提取

@pytest.mark.parametrize(
    "detail,expected",
    [
        ({"error": {"data": {"code": 14017, "msg": "trial"}}}, 14017),
        ({"error": {"data": {"code": 11140, "msg": "request illegal"}}}, 11140),
        ({"error": {"code": 11102, "msg": "model [x] service info not found"}}, 11102),
        ({"code": 14018}, 14018),
        ({"error": {"message": "boom"}}, 0),
        ("not a dict", 0),
        (None, 0),
    ],
)
def test_upstream_error_code_reads_error_data_code(detail, expected):
    assert proxy._upstream_error_code(detail) == expected


def test_account_unavailable_code_only_matches_known_codes():
    assert proxy._account_unavailable_code(429, {"error": {"data": {"code": 14017}}}) == 14017
    assert proxy._account_unavailable_code(403, {"error": {"data": {"code": 11140}}}) == 11140
    # 普通限流（6004）和模型不可用（11102）都不是账号级不可用
    assert proxy._account_unavailable_code(429, {"error": {"data": {"code": 6004}}}) == 0
    assert proxy._account_unavailable_code(400, {"error": {"data": {"code": 11102}}}) == 0


# ---------------------------------------------------------------- 冷却与选路

def test_unavailable_account_gets_long_cooldown_not_rate_limit(isolated_db):
    aid = _make_account()
    reason = auth_manager.mark_account_unavailable(aid, 14017)
    assert reason == "trial_not_activated"
    # 不是「账号 × 模型」的 900 秒限流冷却
    assert not auth_manager.account_model_rate_limited(aid, "deepseek-v4.1-flash")
    assert auth_manager.account_unavailable_reason(aid) == "trial_not_activated(code=14017)"

    snapshot = auth_manager.account_unavailable_snapshot()
    assert snapshot[aid]["code"] == 14017
    # 默认 6 小时，远长于限流的 15 分钟
    assert snapshot[aid]["seconds_left"] > 5 * 3600


def test_unavailable_account_is_skipped_by_router(isolated_db, monkeypatch):
    bad = _make_account("bad")
    good = _make_account("good")
    auth_manager.mark_account_unavailable(bad, 11140)

    monkeypatch.setattr(
        auth_manager, "model_site_preference", lambda: {"default": "auto", "models": {}}
    )
    monkeypatch.setattr(auth_manager, "_auto_site_preference", lambda *_a, **_k: None)
    picked = asyncio.run(
        auth_manager.pick_account_with_fallback(set(), model="deepseek-v4.1-flash")
    )
    assert picked is not None
    assert picked["id"] == good, "被封的账号不该再被选中"


def test_routing_after_cooldown_expiry_persists_outside_lock(isolated_db, monkeypatch):
    aid = _make_account()
    auth_manager.mark_account_unavailable(aid, 14017)
    code, reason, _ = auth_manager._account_unavailable[aid]
    auth_manager._account_unavailable[aid] = (code, reason, time.monotonic() - 1)

    # 旧实现会在持锁时再次加锁；在进入持久化前断言，避免回归时挂死测试。
    persist = auth_manager._persist_unavailable

    def checked_persist():
        assert not auth_manager._account_unavailable_lock.locked()
        persist()

    monkeypatch.setattr(auth_manager, "_persist_unavailable", checked_persist)
    assert auth_manager.pick_account()["id"] == aid
    assert str(aid) not in db.get_setting(auth_manager._UNAVAILABLE_SETTING_KEY, {})


def test_clear_unavailable_on_refresh_success(isolated_db):
    aid = _make_account()
    auth_manager.mark_account_unavailable(aid, 14017)
    assert auth_manager.account_unavailable_reason(aid)
    auth_manager.clear_account_unavailable(aid)
    assert auth_manager.account_unavailable_reason(aid) is None


def test_unknown_code_is_not_treated_as_unavailable(isolated_db):
    aid = _make_account()
    assert auth_manager.mark_account_unavailable(aid, 6004) is None
    assert auth_manager.account_unavailable_reason(aid) is None


# ---------------------------------------------------------------- 重试计划

def test_plan_retry_treats_account_unavailable_as_switchable():
    """账号级不可用：换号有效、用满账号池额度、不占链路额度。"""
    will_retry, link = proxy._plan_retry(
        429, attempt=0, max_attempts=8, link_failures=0, account_unavailable=True
    )
    assert will_retry is True and link == 0

    # 额度用尽后不再换号
    will_retry, _ = proxy._plan_retry(
        429, attempt=7, max_attempts=8, link_failures=0, account_unavailable=True
    )
    assert will_retry is False


def test_plan_retry_plain_429_still_rate_limit_flow():
    """普通 429 仍走原路径（链路额度不受影响）。"""
    will_retry, link = proxy._plan_retry(
        429, attempt=0, max_attempts=8, link_failures=0
    )
    assert will_retry is True and link == 0


# ---------------------------------------------------------------- 健康巡检

def test_health_probe_marks_unavailable_and_reports_verdicts(isolated_db, monkeypatch):
    """巡检要按业务码给结论，并把不可用的账号打上长冷却。"""
    import buddy2api.control_plane as control_plane
    import buddy2api.providers as providers

    good = _make_account("good")
    trial = _make_account("trial")
    dead = _make_account("dead")

    async def fake_probe(account, model=None):
        aid = int(account["id"])
        if aid == good:
            return {"account_id": aid, "account_name": account["name"], "http": 200,
                    "code": 0, "ok": True, "verdict": "正常", "detail": ""}
        if aid == trial:
            return {"account_id": aid, "account_name": account["name"], "http": 429,
                    "code": 14017, "ok": False, "verdict": "试用未激活", "detail": "trial"}
        return {"account_id": aid, "account_name": account["name"], "http": 401,
                "code": 0, "ok": False, "verdict": "凭据被拒", "detail": "401"}

    monkeypatch.setattr(control_plane, "probe_account_health", fake_probe)
    monkeypatch.setattr(
        control_plane, "_channel_accounts",
        lambda channel, status="active": _async_list(db.list_accounts(provider=channel)),
    )
    monkeypatch.setattr(providers, "enabled_provider_ids", lambda: ["workbuddy"])

    report = asyncio.run(control_plane.probe_accounts_health(mark=True))

    assert report["total"] == 3 and report["ok"] == 1 and report["broken"] == 2
    assert report["marked"] == 1, "只有业务码是账号级不可用的那个才打冷却"
    assert auth_manager.account_unavailable_reason(trial), "14017 的账号要进长冷却"
    assert auth_manager.account_unavailable_reason(dead) is None, "401 走凭证复核，不在这里标"


def test_health_probe_reports_every_account_including_inactive(isolated_db, monkeypatch):
    """巡检必须覆盖 inactive 账号 —— 被封的号往往就是被停用的那个。"""
    import buddy2api.control_plane as control_plane
    import buddy2api.providers as providers

    _make_account("active-one")
    inactive = db.add_account({
        "name": "inactive-one", "uid": "inactive-one", "provider": "workbuddy",
        "access_token": "t", "domain": "www.workbuddy.ai", "status": "inactive",
        "expires_at": 4_000_000_000_000,
    })
    seen = []

    async def fake_probe(account, model=None):
        seen.append(int(account["id"]))
        return {"account_id": int(account["id"]), "account_name": account["name"],
                "http": 200, "code": 0, "ok": True, "verdict": "正常", "detail": ""}

    monkeypatch.setattr(control_plane, "probe_account_health", fake_probe)
    monkeypatch.setattr(
        control_plane, "_channel_accounts",
        lambda channel, status="active": _async_list(
            [a for a in db.list_accounts(provider=channel) if not status or a["status"] == status]
        ),
    )
    monkeypatch.setattr(providers, "enabled_provider_ids", lambda: ["workbuddy"])

    report = asyncio.run(control_plane.probe_accounts_health(mark=False))
    assert inactive in seen and len(report["results"]) == 2


def _async_list(items):
    async def _inner():
        return items
    return _inner()


# ---------------------------------------------------------------- 重启不丢

def test_unavailable_cooldown_survives_restart(isolated_db, monkeypatch):
    """长期不可用冷却必须落盘：重启后账号不能「复活」成零负载的候选人。

    回归（2026-11-09）：这个状态以前只存在进程内存里。改代码/换配置/重开机都会让它
    清空，于是已被上游封掉的号又以「零负载」身份回到候选池最前面，接着被派活、接着
    吃 11140 —— 2026-09-26 那批账号就是这样被反复重试了 925 次。

    封号是服务端行为，网关只能靠「记住已经问过」来避免自己反复触发它。
    """
    aid = _make_account()
    auth_manager.mark_account_unavailable(aid, 11140)
    assert auth_manager.account_unavailable_reason(aid)

    # 模拟进程重启：内存清空，只保留数据库，然后走启动时的恢复
    monkeypatch.setattr(auth_manager, "_account_unavailable", {})
    monkeypatch.setattr(auth_manager, "_unavailable_loaded", False)

    restored = auth_manager.load_unavailable_state()

    assert restored == 1
    assert auth_manager.account_unavailable_reason(aid) == "request_illegal(code=11140)"


def test_restored_cooldown_keeps_remaining_time_not_reset(isolated_db, monkeypatch):
    """恢复时要接着原来的剩余时长，不能又从 6 小时重新算一遍。"""
    aid = _make_account()
    auth_manager.mark_account_unavailable(aid, 14017)
    original = auth_manager.account_unavailable_snapshot()[aid]["seconds_left"]

    monkeypatch.setattr(auth_manager, "_account_unavailable", {})
    monkeypatch.setattr(auth_manager, "_unavailable_loaded", False)
    auth_manager.load_unavailable_state()

    restored = auth_manager.account_unavailable_snapshot()[aid]["seconds_left"]
    assert abs(restored - original) <= 2, "剩余时长应基本不变"


def test_expired_cooldown_is_not_restored(isolated_db, monkeypatch):
    """已经过期的冷却不该被恢复：那等于让账号永久停在不可用状态。"""
    aid = _make_account()
    auth_manager.mark_account_unavailable(aid, 14017)
    # 把落盘内容改成已过期
    db.set_setting(
        auth_manager._UNAVAILABLE_SETTING_KEY,
        {str(aid): {"code": 14017, "reason": "trial_not_activated", "seconds_left": 0}},
    )
    monkeypatch.setattr(auth_manager, "_account_unavailable", {})
    monkeypatch.setattr(auth_manager, "_unavailable_loaded", False)

    assert auth_manager.load_unavailable_state() == 0
    assert auth_manager.account_unavailable_reason(aid) is None


def test_clear_also_drops_persisted_entry(isolated_db, monkeypatch):
    """清掉冷却时要同步落盘，否则重启后又会把它捡回来。"""
    aid = _make_account()
    auth_manager.mark_account_unavailable(aid, 14017)
    auth_manager.clear_account_unavailable(aid)

    monkeypatch.setattr(auth_manager, "_account_unavailable", {})
    monkeypatch.setattr(auth_manager, "_unavailable_loaded", False)
    assert auth_manager.load_unavailable_state() == 0
    assert auth_manager.account_unavailable_reason(aid) is None


def test_load_unavailable_state_is_idempotent(isolated_db):
    """启动路径可能被重复触发（reload、多入口），恢复必须幂等。

    第一次读会把落盘的那一条恢复回来；此后同进程内再读必须什么都不做 ——
    否则每触发一次就会把冷却时长又往前推一份，账号永远解不开。
    """
    aid = _make_account()
    auth_manager.mark_account_unavailable(aid, 14017)

    assert auth_manager.load_unavailable_state() == 1, "首次读应恢复落盘的那一条"
    assert auth_manager.load_unavailable_state() == 0, "同进程内第二次读不应重复叠加"
    assert auth_manager.account_unavailable_reason(aid)
