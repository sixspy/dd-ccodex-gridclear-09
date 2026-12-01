"""出清演算：正式须已关闸且持「出清跑次互斥」锁；试算不写正式快照。

甲写法（本场唯一写口）:
- 正式跑次在 BEGIN IMMEDIATE 单事务内核验持锁（键位「跑次持锁互斥」），
  持锁核验通过后才与正式跑次同事务落笔；
- 未持锁则事务内只记持锁争用痕、拒绝落正式跑次；
- 持锁痕（granted）与跑次正式行同事务提交，持锁人与跑次戳可分行核对。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher, session_id_of
from clearing_engine import merit_order_clear, replay_clearing_audit, validate_segment_curve
from db import connect, gate_is_closed, now_iso, write_audit, write_transaction

router = APIRouter(tags=["clearing"])

MUTEX_KEY = "出清跑次互斥"


class RunClearingIn(BaseModel):
    period_id: int
    run_mode: str = Field(pattern="^(formal|trial)$")
    price_cap: float = 1500.0


@router.get("/api/clearings/runs")
def list_runs(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT cr.*, dp.period_code, md.trade_date
               FROM clearing_runs cr
               JOIN delivery_periods dp ON dp.id=cr.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY cr.id DESC LIMIT 100"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


def _compute_payload(conn, body: RunClearingIn) -> tuple[dict, dict, dict]:
    per = conn.execute(
        "SELECT id, demand_mwh FROM delivery_periods WHERE id=?",
        (body.period_id,),
    ).fetchone()
    if not per:
        raise HTTPException(404, "交割时段不存在")

    if body.run_mode == "formal" and not gate_is_closed(conn, body.period_id):
        raise HTTPException(409, "申报闸未关，禁止正式出清")

    segments = conn.execute(
        """SELECT unit_code, segment_no, price_yuan_mwh, quantity_mwh
           FROM bid_segments WHERE period_id=? AND bid_status='submitted'""",
        (body.period_id,),
    ).fetchall()
    seg_list = [dict(s) for s in segments]
    issues = validate_segment_curve(seg_list)
    if issues:
        raise HTTPException(400, "报价段校验失败: " + "; ".join(issues[:3]))

    demand_slices = [
        {
            "participant_key": "grid_demand",
            "demand_mwh": float(per["demand_mwh"]),
            "max_price_yuan_mwh": body.price_cap,
        }
    ]
    outcome = merit_order_clear(seg_list, demand_slices, price_cap=body.price_cap)
    audit_pack = replay_clearing_audit(outcome)
    payload = {
        "outcome": audit_pack,
        "slices": [
            {
                "unit_code": s.unit_code,
                "segment_no": s.segment_no,
                "cleared_mwh": s.cleared_mwh,
                "offer_price": s.offer_price,
            }
            for s in outcome.slices
        ],
        "supply_stack": list(outcome.supply_stack),
    }
    return outcome, audit_pack, payload


def _run_trial(conn, user: str, ses: str, body: RunClearingIn) -> dict:
    outcome, audit_pack, payload = _compute_payload(conn, body)
    cur = conn.execute(
        """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,total_cleared_mwh,
           runner,created_at,payload_json)
           VALUES (?,?,?,?,?,?,?)""",
        (
            body.period_id,
            "trial",
            outcome.marginal_price,
            outcome.total_cleared_mwh,
            user,
            now_iso(),
            json.dumps(payload, ensure_ascii=False),
        ),
    )
    run_id = cur.lastrowid
    snap_cur = conn.execute(
        """INSERT INTO clearing_snapshots(run_id,period_id,snapshot_status,marginal_price,
           total_cleared_mwh,detail_json,created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (
            run_id,
            body.period_id,
            "trial",
            outcome.marginal_price,
            outcome.total_cleared_mwh,
            json.dumps(payload, ensure_ascii=False),
            now_iso(),
        ),
    )
    write_audit(
        conn,
        user,
        "跑出清",
        f"period:{body.period_id}",
        {"mode": "trial", "run_id": run_id, "snapshot_id": snap_cur.lastrowid},
    )
    return {
        "run_id": run_id,
        "snapshot_id": snap_cur.lastrowid,
        "run_mode": "trial",
        "marginal_price_yuan_mwh": outcome.marginal_price,
        "total_cleared_mwh": outcome.total_cleared_mwh,
        "persisted_formal_snapshot": False,
        "audit": audit_pack,
    }


@router.post("/api/clearings/run")
def run_clearing(body: RunClearingIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    ses = session_id_of(authorization)

    # 试算不落正式链，无需出清锁；在普通写事务内完成。
    if body.run_mode == "trial":
        with write_transaction() as conn:
            return _run_trial(conn, user, ses, body)

    # 正式出清：单写口内先算后核持锁，再同事务落跑次 + 持锁痕。
    commit_at = now_iso()
    rejected: str | None = None
    with write_transaction() as conn:
        lock = conn.execute(
            """SELECT holder,holder_session,acquired_at FROM row_locks
               WHERE lock_key=?""",
            (MUTEX_KEY,),
        ).fetchone()
        if not lock or lock["holder_session"] != ses:
            holder = lock["holder"] if lock else None
            holder_ses = lock["holder_session"] if lock else None
            conn.execute(
                """INSERT INTO clearing_run_lock_traces
                   (period_id,lock_key,status,holder,holder_session,attempt_session,
                    lock_acquired_at,run_id,detail_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    body.period_id,
                    MUTEX_KEY,
                    "contended",
                    holder or "—",
                    holder_ses,
                    ses,
                    None,
                    None,
                    json.dumps(
                        {"mode": "formal", "reason": "lock_not_held"},
                        ensure_ascii=False,
                    ),
                    commit_at,
                ),
            )
            write_audit(
                conn,
                user,
                "持锁争用",
                MUTEX_KEY,
                {
                    "period_id": body.period_id,
                    "holder": holder,
                    "holder_session": holder_ses,
                    "attempt_session": ses,
                },
            )
            rejected = (
                "出清跑次互斥：未持锁或持锁会话不符，正式跑次禁写"
            )
        else:
            outcome, audit_pack, payload = _compute_payload(conn, body)
            cur = conn.execute(
                """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,total_cleared_mwh,
                   runner,created_at,payload_json,lock_key,lock_holder,lock_holder_session,
                   lock_acquired_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    body.period_id,
                    "formal",
                    outcome.marginal_price,
                    outcome.total_cleared_mwh,
                    user,
                    commit_at,
                    json.dumps(payload, ensure_ascii=False),
                    MUTEX_KEY,
                    lock["holder"],
                    lock["holder_session"],
                    lock["acquired_at"],
                ),
            )
            run_id = cur.lastrowid

            # 持锁痕与正式跑次同事务、同一落库时刻写入。
            conn.execute(
                """INSERT INTO clearing_run_lock_traces
                   (period_id,lock_key,status,holder,holder_session,attempt_session,
                    lock_acquired_at,run_id,detail_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    body.period_id,
                    MUTEX_KEY,
                    "granted",
                    lock["holder"],
                    lock["holder_session"],
                    ses,
                    lock["acquired_at"],
                    run_id,
                    json.dumps({"mode": "formal"}, ensure_ascii=False),
                    commit_at,
                ),
            )

            snap_cur = conn.execute(
                """INSERT INTO clearing_snapshots(run_id,period_id,snapshot_status,marginal_price,
                   total_cleared_mwh,detail_json,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    run_id,
                    body.period_id,
                    "pending_seal",
                    outcome.marginal_price,
                    outcome.total_cleared_mwh,
                    json.dumps(payload, ensure_ascii=False),
                    commit_at,
                ),
            )
            snapshot_id = snap_cur.lastrowid
            write_audit(
                conn,
                user,
                "跑出清",
                f"period:{body.period_id}",
                {
                    "mode": "formal",
                    "run_id": run_id,
                    "snapshot_id": snapshot_id,
                    "lock_key": MUTEX_KEY,
                    "lock_holder_session": lock["holder_session"],
                },
            )
            result = {
                "run_id": run_id,
                "snapshot_id": snapshot_id,
                "run_mode": "formal",
                "marginal_price_yuan_mwh": outcome.marginal_price,
                "total_cleared_mwh": outcome.total_cleared_mwh,
                "persisted_formal_snapshot": True,
                "lock_key": MUTEX_KEY,
                "lock_holder": lock["holder"],
                "lock_holder_session": lock["holder_session"],
                "audit": audit_pack,
            }
            rejected = None

    # 争用痕与拒写原因已随事务提交，事务外再对败方返回 409。
    if rejected is not None:
        raise HTTPException(409, rejected)
    return result