"""gc-f09 争用段：键位「跑次持锁互斥」，两路抢「出清跑次互斥」无锁双成。

落败方仅记持锁争用痕，正式跑次位禁写。P6 压迫目标大于 110。
"""
from __future__ import annotations

import threading
from collections import Counter

import pytest

from db import init_db

import gc_f09_support as S


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc09_race.db")
    init_db()
    yield


def _setup():
    c = S.new_client()
    hA, _ = S.login(c)
    pid = S.first_period(c, hA)
    S.close_gate(c, hA, pid)
    return c, pid


def test_two_routes_race_mutex_single_winner():
    """两路并发抢出清跑次互斥：仅一路得锁，另一路仅记争用痕。"""
    c, pid = _setup()
    hA, _ = S.login(c)
    hB, _ = S.login(c)

    barrier = threading.Barrier(2)
    results: dict[str, int] = {}

    def contend(name, headers):
        cl = S.new_client()
        try:
            barrier.wait(timeout=10)
            resp = cl.post(
                "/api/locks/acquire",
                headers=headers,
                json={"lock_key": S.MUTEX_KEY, "ttl_seconds": 300, "period_id": pid},
            )
            results[name] = resp.status_code
        finally:
            cl.close()

    threads = [
        threading.Thread(target=contend, args=("A", hA)),
        threading.Thread(target=contend, args=("B", hB)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(results.values()) == [200, 409], results
    assert len(S.lock_holders()) == 1

    winner_h = hA if results["A"] == 200 else hB
    loser_h = hB if winner_h is hA else hA

    # 两路再并发跑正式出清：仅持锁方落正式跑次。
    barrier2 = threading.Barrier(2)
    runs: dict[str, int] = {}

    def run(name, headers):
        cl = S.new_client()
        try:
            barrier2.wait(timeout=10)
            resp = S.formal_run(cl, headers, pid)
            runs[name] = resp.status_code
        finally:
            cl.close()

    threads = [
        threading.Thread(target=run, args=("winner", winner_h)),
        threading.Thread(target=run, args=("loser", loser_h)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(runs.values()) == [200, 409], runs
    assert S.count_runs(pid, "formal") == 1, "两路抢锁不得双成两笔正式跑次"

    granted = S.traces(pid, "granted")
    contended = S.traces(pid, "contended")
    assert len(granted) == 1
    assert len(contended) >= 1
    assert granted[0]["run_id"] is not None
    assert all(t["run_id"] is None for t in contended)
    assert all(
        t["attempt_session"] != granted[0]["attempt_session"] for t in contended
    )
    assert S.audit_actions("持锁争用"), "败方须留持锁争用痕"


def test_pressure_over_110_single_clearing_lock_winner():
    """P6 压迫：112 路并发抢同一出清锁，仍只许单写口单跑次。"""
    c, pid = _setup()
    attempts = 112
    headers_list = [S.login(c)[0] for _ in range(attempts)]

    barrier = threading.Barrier(attempts)
    status_by_idx: dict[int, int] = {}
    status_lock = threading.Lock()

    def contend(idx):
        cl = S.new_client()
        try:
            barrier.wait(timeout=60)
            resp = S.acquire(cl, headers_list[idx], pid)
            with status_lock:
                status_by_idx[idx] = resp.status_code
        finally:
            cl.close()

    threads = [
        threading.Thread(target=contend, args=(i,)) for i in range(attempts)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    counts = Counter(status_by_idx.values())
    assert len(status_by_idx) == attempts, status_by_idx
    assert counts[200] == 1, counts
    assert counts[409] == attempts - 1, counts
    assert len(S.lock_holders()) == 1
    assert len(S.traces(pid, "contended")) == attempts - 1

    winner_idx = next(i for i, code in status_by_idx.items() if code == 200)
    loser_idx = next(i for i, code in status_by_idx.items() if code == 409)
    winner_h = headers_list[winner_idx]
    loser_h = headers_list[loser_idx]

    assert S.formal_run(c, winner_h, pid).status_code == 200
    assert S.formal_run(c, loser_h, pid).status_code == 409
    assert S.count_runs(pid, "formal") == 1
