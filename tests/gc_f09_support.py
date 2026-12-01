"""gc-f09 共享夹具：双调度会话争抢同一出清锁（跑次持锁互斥）。"""
from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from app import app
from db import connect

# 键位「跑次持锁互斥」：正式出清跑次的单写口锁键。
MUTEX_KEY = "出清跑次互斥"


def new_client() -> TestClient:
    return TestClient(app)


def login(c: TestClient, user: str = "dispatcher", password: str = "grid123"):
    resp = c.post("/api/login", json={"username": user, "password": password})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return {"Authorization": "Bearer " + body["token"]}, body


def first_period(c: TestClient, headers: dict) -> int:
    items = c.get("/api/market/periods", headers=headers).json()["items"]
    assert items, "种子交割时段缺失"
    return items[0]["id"]


def close_gate(c: TestClient, headers: dict, period_id: int) -> None:
    resp = c.post(f"/api/gates/{period_id}/close", headers=headers)
    assert resp.status_code == 200, resp.text


def acquire(c: TestClient, headers: dict, period_id: int | None = None):
    body = {"lock_key": MUTEX_KEY, "ttl_seconds": 300}
    if period_id is not None:
        body["period_id"] = period_id
    return c.post("/api/locks/acquire", headers=headers, json=body)


def release(c: TestClient, headers: dict):
    return c.post(
        "/api/locks/release",
        headers=headers,
        json={"lock_key": MUTEX_KEY, "ttl_seconds": 300},
    )


def formal_run(c: TestClient, headers: dict, period_id: int):
    return c.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": period_id, "run_mode": "formal"},
    )


def trial_run(c: TestClient, headers: dict, period_id: int):
    return c.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": period_id, "run_mode": "trial"},
    )


def dashboard(c: TestClient, headers: dict, period_id: int):
    return c.get(f"/api/market/dashboard/{period_id}", headers=headers)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return bool(row)


def count_runs(period_id: int, run_mode: str = "formal") -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=? AND run_mode=?",
            (period_id, run_mode),
        ).fetchone()["c"]


def run_row(run_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM clearing_runs WHERE id=?", (run_id,)).fetchone()
    return dict(row) if row else None


def traces(period_id: int | None = None, status: str | None = None) -> list[dict]:
    """持锁争用痕；旧库尚无该表时返回空表（便于先红后绿的行为断言）。"""
    with connect() as conn:
        if not _table_exists(conn, "clearing_run_lock_traces"):
            return []
        clauses = ["1=1"]
        params: list = []
        if period_id is not None:
            clauses.append("period_id=?")
            params.append(period_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        rows = conn.execute(
            "SELECT * FROM clearing_run_lock_traces WHERE "
            + " AND ".join(clauses)
            + " ORDER BY id",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def lock_holders() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM row_locks WHERE lock_key=?", (MUTEX_KEY,)
        ).fetchall()
    return [dict(r) for r in rows]


def audit_actions(action: str | None = None, limit: int = 300) -> list[dict]:
    with connect() as conn:
        if action:
            rows = conn.execute(
                "SELECT * FROM audit_logs WHERE action=? ORDER BY id DESC LIMIT ?",
                (action, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]
