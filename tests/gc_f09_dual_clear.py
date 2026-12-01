"""gc-f09 甲写法：持锁核验通过后才与正式跑次同事务落笔。

事故夹具「双调度抢同一出清锁双成」：同一出清调度账号的两个会话
（两个浏览器签票）都自认持锁，分别落下正式出清跑次。
失败测甲盯：无锁双成仍落两笔 formal 跑次。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import init_db

import gc_f09_support as S


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc09_dual.db")
    init_db()
    yield


def _sessions():
    """同一出清调度账号签两张票（双会话），关闸，准备正式出清。"""
    c = S.new_client()
    hA, bodyA = S.login(c)
    hB, bodyB = S.login(c)
    assert bodyA["session_id"] != bodyB["session_id"], "双会话必须各有独立签票身份"
    pid = S.first_period(c, hA)
    S.close_gate(c, hA, pid)
    return c, hA, bodyA, hB, bodyB, pid


def test_no_lock_dual_formal_run_lands_no_formal_row():
    """失败测甲：无锁双成仍落两笔 formal 跑次 —— 必须整笔拒写、零正式行。"""
    c, hA, bodyA, hB, bodyB, pid = _sessions()

    ra = S.formal_run(c, hA, pid)
    rb = S.formal_run(c, hB, pid)

    assert ra.status_code == 409, ra.text
    assert rb.status_code == 409, rb.text
    assert S.count_runs(pid, "formal") == 0, "未持锁不得落下任何正式跑次"
    assert S.traces(pid, "granted") == []

    contended = S.traces(pid, "contended")
    assert len(contended) == 2, "两路败方都应留持锁争用痕"
    assert {t["attempt_session"] for t in contended} == {
        bodyA["session_id"],
        bodyB["session_id"],
    }
    assert all(t["run_id"] is None for t in contended)


def test_dual_session_acquire_has_single_holder():
    """双会话抢同一出清锁：原子单写口，仅一票得锁。"""
    c, hA, bodyA, hB, bodyB, pid = _sessions()

    ra = S.acquire(c, hA, pid)
    rb = S.acquire(c, hB, pid)

    assert sorted([ra.status_code, rb.status_code]) == [200, 409], (
        ra.text,
        rb.text,
    )
    holders = S.lock_holders()
    assert len(holders) == 1
    assert holders[0]["holder_session"] == bodyA["session_id"]
    # 落败会话仅记争用痕，正式跑次位禁写。
    contested = S.traces(pid, "contended")
    assert len(contested) == 1
    assert contested[0]["attempt_session"] == bodyB["session_id"]


def test_locked_formal_run_and_lock_trace_commit_together():
    """持锁痕与跑次正式行同事务落笔；持锁人与跑次戳分窗可核对。"""
    c, hA, bodyA, hB, bodyB, pid = _sessions()

    assert S.acquire(c, hA, pid).status_code == 200

    ok = S.formal_run(c, hA, pid)
    assert ok.status_code == 200, ok.text
    run_id = ok.json()["run_id"]

    loser = S.formal_run(c, hB, pid)
    assert loser.status_code == 409, loser.text

    assert S.count_runs(pid, "formal") == 1, "败方禁落正式跑次"

    granted = S.traces(pid, "granted")
    assert len(granted) == 1
    trace = granted[0]
    assert trace["run_id"] == run_id
    assert trace["lock_key"] == S.MUTEX_KEY
    assert trace["holder_session"] == bodyA["session_id"]
    assert trace["attempt_session"] == bodyA["session_id"]

    run = S.run_row(run_id)
    assert run is not None
    # 分窗核对：锁获取时刻不晚于跑次戳，且持锁痕与跑次同一落库时刻。
    assert trace["lock_acquired_at"] <= run["created_at"]
    assert trace["created_at"] == run["created_at"]

    contended = S.traces(pid, "contended")
    assert len(contended) == 1
    assert contended[0]["attempt_session"] == bodyB["session_id"]
    assert contended[0]["run_id"] is None

    logs = S.audit_actions("持锁争用")
    assert len(logs) >= 1, "败方须留持锁争用审计痕"


def test_formal_run_rolls_back_when_persist_fails(monkeypatch):
    """正式跑次与持锁痕同一事务：落库中途失败则两者皆无。"""
    c, hA, bodyA, hB, bodyB, pid = _sessions()
    assert S.acquire(c, hA, pid).status_code == 200

    def boom(*args, **kwargs):
        raise RuntimeError("inject persist failure")

    monkeypatch.setattr("clearing_svc.write_audit", boom)
    c2 = TestClient(app, raise_server_exceptions=False)
    failed = c2.post(
        "/api/clearings/run",
        headers=hA,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert failed.status_code >= 500, failed.text

    assert S.count_runs(pid, "formal") == 0, "事务失败不得留下正式跑次"
    assert S.traces(pid, "granted") == [], "事务失败不得留下持锁痕"
