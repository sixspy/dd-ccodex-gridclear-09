"""gc-f09 假绿：出清看板把争用败方映成成功假绿。

假绿分属不同服务：
  1) 市场看板服务（market_svc.dashboard）须按本会话给出真实跑次状态；
  2) 出清服务（clearing_svc）对未持锁正式跑次须返回 409 并留争用痕；
  3) 出清看板页须绑定争用态，不得以全局最新快照冒充本会话成功。
禁止只改出清看板成功色。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from db import init_db

import gc_f09_support as S

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc09_mirage.db")
    init_db()
    yield


def _winner_then_loser():
    c = S.new_client()
    hA, bodyA = S.login(c)
    hB, bodyB = S.login(c)
    pid = S.first_period(c, hA)
    S.close_gate(c, hA, pid)
    assert S.acquire(c, hA, pid).status_code == 200
    win = S.formal_run(c, hA, pid)
    assert win.status_code == 200, win.text
    lose = S.formal_run(c, hB, pid)
    assert lose.status_code == 409, lose.text
    return c, hA, bodyA, hB, bodyB, pid, win.json()["run_id"]


def test_loser_dashboard_is_not_success_green():
    """市场看板服务：败方视角不得映成功；赢家视角才可示成功。"""
    c, hA, bodyA, hB, bodyB, pid, run_id = _winner_then_loser()

    d_lose = S.dashboard(c, hB, pid).json()
    assert d_lose.get("run_mutex") is not None, "看板须暴露出清锁状态"
    assert d_lose["run_mutex"]["held_by_me"] is False
    assert d_lose["run_mutex"]["lock_key"] == S.MUTEX_KEY
    assert d_lose["run_mutex"]["holder_session"] == bodyA["session_id"]

    attempt = d_lose.get("last_run_attempt")
    assert attempt is not None, "看板须暴露本会话跑次结果"
    assert attempt["status"] == "contended"
    assert attempt["run_id"] is None
    assert d_lose.get("session_run_success") is False, "争用败方不得映成功假绿"
    # 全局最新快照存在，但不得据此冒充本会话成功
    assert d_lose.get("latest_snapshot") is not None

    d_win = S.dashboard(c, hA, pid).json()
    assert d_win["run_mutex"]["held_by_me"] is True
    assert d_win["last_run_attempt"]["status"] == "granted"
    assert d_win["last_run_attempt"]["run_id"] == run_id
    assert d_win["session_run_success"] is True


def test_clearing_service_reports_contention_not_success():
    """出清服务：未持锁正式跑次返回 409，并留持锁争用痕。"""
    c, hA, bodyA, hB, bodyB, pid, run_id = _winner_then_loser()

    again = S.formal_run(c, hB, pid)
    assert again.status_code == 409, again.text
    detail = again.json().get("detail")
    text = detail if isinstance(detail, str) else str(detail)
    assert "持锁" in text or "出清跑次互斥" in text, detail
    assert again.json().get("run_id") is None

    contended = S.traces(pid, "contended")
    assert any(t["attempt_session"] == bodyB["session_id"] for t in contended)
    logs = S.audit_actions("持锁争用")
    assert logs, "审计服务须能检索到持锁争用痕"


def test_board_page_binds_contention_state_not_global_snapshot():
    """出清看板页：绑定本会话跑次/锁状态，而非只看全局最新快照。"""
    c, hA, bodyA, hB, bodyB, pid, run_id = _winner_then_loser()

    board = (ROOT / "frontend/js/views/clearing_board.js").read_text(encoding="utf-8")
    app_js = (ROOT / "frontend/js/app.js").read_text(encoding="utf-8")

    assert "run_mutex" in board or "runMutex" in board, "看板须展示出清锁状态"
    assert "last_run_attempt" in board or "lastRunAttempt" in board, (
        "看板须展示本会话跑次结果"
    )
    assert "contended" in board or "争用" in board, "看板须显式区分争用败方"
    assert "session_run_success" in app_js or "sessionRunSuccess" in app_js, (
        "成功态须来自本会话跑次，不得只看最新快照"
    )

    runs = c.get("/api/clearings/runs", headers=hA).json()["items"]
    formal = [r for r in runs if r["run_mode"] == "formal"]
    assert formal, "正式跑次须可列出"
    assert formal[0]["lock_key"] == S.MUTEX_KEY
    assert formal[0]["lock_holder_session"] == bodyA["session_id"]
