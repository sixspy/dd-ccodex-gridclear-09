#!/usr/bin/env python3
"""并发双请求脚本：两调度会话抢同一出清跑次互斥锁。

复现并核验事故「双调度抢同一出清锁双成」：同一出清调度账号签两张票，
并发抢键位「出清跑次互斥」并各自请求正式出清；要求仅一票持锁、
仅落一笔 formal 跑次，败方仅留持锁争用痕。

用法:
  python scripts/race_gc_f09_clear_mutex.py            # 直连 FastAPI TestClient
  python scripts/race_gc_f09_clear_mutex.py --base-url http://127.0.0.1:8000
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MUTEX_KEY = "出清跑次互斥"


def _post_testclient():
    sys.path.insert(0, str(ROOT / "backend"))
    import tempfile

    from fastapi.testclient import TestClient

    import db
    from app import app

    # 每次用独立临时库，避免上轮关闸/持锁残留影响并发复现。
    tmp = Path(tempfile.mkdtemp(prefix="gc09_race_")) / "race.db"
    db.DB_PATH = tmp
    db.init_db()
    return TestClient(app)


def _http_post(base_url: str, path: str, headers: dict, payload: dict | None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def _http_get(base_url: str, path: str, headers: dict):
    req = urllib.request.Request(base_url.rstrip("/") + path, headers=headers)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _run(base_url: str | None) -> int:
    if base_url:
        def post(path, headers, payload):
            return _http_post(base_url, path, headers, payload)

        def get(path, headers):
            return _http_get(base_url, path, headers)
    else:
        client = _post_testclient()

        def post(path, headers, payload):
            resp = client.post(path, headers=headers, json=payload)
            try:
                body = resp.json()
            except Exception:
                body = {}
            return resp.status_code, body

        def get(path, headers):
            return client.get(path, headers=headers).json()

    def login():
        _, body = post("/api/login", {}, {"username": "dispatcher", "password": "grid123"})
        return {"Authorization": "Bearer " + body["token"]}, body["session_id"]

    hA, sA = login()
    hB, sB = login()
    if sA == sB:
        print("FAIL: 双会话签票身份相同，无法区分争用方")
        return 2

    periods = get("/api/market/periods", hA)
    pid = periods["items"][0]["id"]

    post(f"/api/gates/{pid}/close", hA, None)

    barrier = threading.Barrier(2)
    results: dict[str, dict] = {}

    def contend(name, headers):
        barrier.wait(timeout=10)
        code, body = post(
            "/api/locks/acquire",
            headers,
            {"lock_key": MUTEX_KEY, "ttl_seconds": 300, "period_id": pid},
        )
        results[name] = {"code": code, "body": body}

    threads = [
        threading.Thread(target=contend, args=("A", hA)),
        threading.Thread(target=contend, args=("B", hB)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    codes = sorted(r["code"] for r in results.values())
    print("acquire codes:", codes)
    if codes != [200, 409]:
        print("FAIL: 抢锁结果不是 [200, 409]，存在双成或全败")
        _dump_status(post, hA, pid)
        return 1

    winner = "A" if results["A"]["code"] == 200 else "B"
    hw = hA if winner == "A" else hB
    hl = hB if winner == "A" else hA
    sw = sA if winner == "A" else sB
    sl = sB if winner == "A" else sA

    barrier2 = threading.Barrier(2)
    runs: dict[str, dict] = {}

    def run(name, headers):
        barrier2.wait(timeout=10)
        code, body = post(
            "/api/clearings/run",
            headers,
            {"period_id": pid, "run_mode": "formal"},
        )
        runs[name] = {"code": code, "body": body}

    threads = [
        threading.Thread(target=run, args=("winner", hw)),
        threading.Thread(target=run, args=("loser", hl)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    print("formal run codes:", {k: v["code"] for k, v in runs.items()})
    formal_ok = runs["winner"]["code"] == 200 and runs["loser"]["code"] == 409
    if not formal_ok:
        print("FAIL: 正式出清非单写口")
        _dump_status(post, hA, pid)
        return 1

    # 核验落库：formal 跑次唯一，持锁痕与跑次同笔。
    runs_items = get("/api/clearings/runs", hA)["items"]

    formal = [
        r for r in runs_items if r["period_id"] == pid and r["run_mode"] == "formal"
    ]
    print("formal run rows for period:", len(formal))
    if len(formal) != 1:
        print("FAIL: 正式跑次不是唯一一笔")
        return 1
    row = formal[0]
    print("formal run:", row["id"], "holder_session:", row.get("lock_holder_session"))
    if row.get("lock_holder_session") != sw:
        print("FAIL: 持锁人与正式跑次错位")
        return 1
    if row.get("lock_key") != MUTEX_KEY:
        print("FAIL: 跑次未绑定出清跑次互斥锁键")
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "mutex_key": MUTEX_KEY,
                "winner_session": sw,
                "loser_session": sl,
                "run_id": row["id"],
                "run_rows": len(formal),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _dump_status(post, headers, pid):
    code, body = post("/api/clearings/run", headers, {"period_id": pid, "run_mode": "formal"})
    print("status recheck:", code, body.get("detail") if isinstance(body, dict) else body)


def main() -> int:
    parser = argparse.ArgumentParser(description="gc-f09 双会话抢出清跑次互斥")
    parser.add_argument("--base-url", default=None)
    args = parser.parse_args()
    return _run(args.base_url)


if __name__ == "__main__":
    raise SystemExit(main())
