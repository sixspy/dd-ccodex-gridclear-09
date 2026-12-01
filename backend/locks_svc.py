"""行级争用锁与变更留痕（出清台编辑互斥）。

出清跑次互斥（键位「跑次持锁互斥」）:
- 抢锁走 BEGIN IMMEDIATE 单写口，同一锁键在同一时刻只许一个会话持有；
- 落败会话仅写持锁争用痕（clearing_run_lock_traces, status='contended'），
  正式跑次位禁写；
- 持锁身份按「签票会话」区分，同一调度账号的两个会话不能互相冒充。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher, require_user, session_id_of
from db import connect, now_iso, write_audit, write_transaction

router = APIRouter(tags=["locks"])

MUTEX_KEY = "出清跑次互斥"


class LockIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 300
    period_id: int | None = None


def _record_contention(
    conn, user: str, session: str, lock_key: str, holder: str, holder_session: str | None,
    *,
    period_id: int | None = None,
) -> None:
    conn.execute(
        """INSERT INTO clearing_run_lock_traces
           (period_id,lock_key,status,holder,holder_session,attempt_session,
            lock_acquired_at,run_id,detail_json,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            period_id,
            lock_key,
            "contended",
            holder,
            holder_session,
            session,
            None,
            None,
            '{"reason":"lock_busy"}',
            now_iso(),
        ),
    )


@router.get("/api/locks")
def list_locks(authorization: AuthHeader):
    require_user(authorization)
    ses = session_id_of(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT lock_key,holder,acquired_at,ttl_seconds,holder_session
               FROM row_locks ORDER BY acquired_at DESC"""
        ).fetchall()
    items = []
    for r in rows:
        item = dict(r)
        item["held_by_me"] = item.get("holder_session") == ses
        items.append(item)
    return {"items": items}


@router.post("/api/locks/acquire")
def acquire(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    ses = session_id_of(authorization)
    now = now_iso()
    contended: dict | None = None
    with write_transaction() as conn:
        busy = conn.execute(
            "SELECT holder,holder_session FROM row_locks WHERE lock_key=?",
            (body.lock_key,),
        ).fetchone()
        if busy and busy["holder_session"] not in (None, ses):
            _record_contention(
                conn, user, ses, body.lock_key,
                busy["holder"], busy["holder_session"],
                period_id=body.period_id,
            )
            write_audit(
                conn,
                user,
                "持锁争用",
                body.lock_key,
                {
                    "holder": busy["holder"],
                    "holder_session": busy["holder_session"],
                    "period_id": body.period_id,
                },
            )
            contended = {
                "holder": busy["holder"],
                "holder_session": busy["holder_session"],
            }
        else:
            conn.execute(
                """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds,holder_session)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
                     acquired_at=excluded.acquired_at, ttl_seconds=excluded.ttl_seconds,
                     holder_session=excluded.holder_session""",
                (body.lock_key, user, now, body.ttl_seconds, ses),
            )
            write_audit(
                conn, user, "获取锁", body.lock_key, {"session_id": ses}
            )
    # 争用痕先提交，再对败方返回 409（事务已闭，痕不随异常回滚）。
    if contended is not None:
        raise HTTPException(
            409, f"出清跑次互斥：资源{body.lock_key}已被会话占用，争用失败"
        )
    return {
        "lock_key": body.lock_key,
        "holder": user,
        "holder_session": ses,
        "acquired_at": now,
        "lock_acquired_at": now,
    }


@router.post("/api/locks/release")
def release(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    ses = session_id_of(authorization)
    with write_transaction() as conn:
        row = conn.execute(
            "SELECT holder,holder_session FROM row_locks WHERE lock_key=?",
            (body.lock_key,),
        ).fetchone()
        if not row:
            return {"released": False}
        if row["holder_session"] not in (None, ses):
            raise HTTPException(403, "非锁持有会话不可释放")
        if row["holder_session"] is None and row["holder"] != user:
            raise HTTPException(403, "非锁持有人不可释放")
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (body.lock_key,))
        write_audit(conn, user, "释放锁", body.lock_key, {"session_id": ses})
    return {"released": True}
