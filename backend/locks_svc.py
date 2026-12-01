"""行级争用锁与变更留痕（出清台编辑互斥）。"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher, require_user
from db import (
    GATE_CLEAR_LOCK,
    begin_immediate,
    connect,
    release_lock,
    try_claim_lock,
    write_audit,
)

router = APIRouter(tags=["locks"])


class LockIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 300


@router.get("/api/locks")
def list_locks(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT lock_key,holder,acquired_at,ttl_seconds FROM row_locks ORDER BY acquired_at DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/locks/acquire")
def acquire(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        # 「查—占」收进同一写事务，并发双抢只允许一路成
        begin_immediate(conn)
        if not try_claim_lock(conn, body.lock_key, user, body.ttl_seconds):
            holder = conn.execute(
                "SELECT holder FROM row_locks WHERE lock_key=?", (body.lock_key,)
            ).fetchone()
            write_audit(
                conn,
                user,
                "闸锁争用",
                body.lock_key,
                {
                    "holder": holder["holder"] if holder else None,
                    "lock": body.lock_key,
                    "formal_run_blocked": body.lock_key == GATE_CLEAR_LOCK
                    or body.lock_key.startswith(GATE_CLEAR_LOCK + ":"),
                },
            )
            conn.commit()
            raise HTTPException(409, "资源已被占用")
        write_audit(conn, user, "获取锁", body.lock_key, {})
        conn.commit()
    return {"lock_key": body.lock_key, "holder": user}


@router.post("/api/locks/release")
def release(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        begin_immediate(conn)
        if not release_lock(conn, body.lock_key, user):
            if conn.execute(
                "SELECT 1 FROM row_locks WHERE lock_key=?", (body.lock_key,)
            ).fetchone():
                conn.rollback()
                raise HTTPException(403, "非锁持有人不可释放")
            conn.rollback()
            return {"released": False}
        write_audit(conn, user, "释放锁", body.lock_key, {})
        conn.commit()
    return {"released": True}