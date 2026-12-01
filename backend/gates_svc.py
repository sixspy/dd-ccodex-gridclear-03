"""申报闸关闸：截止后禁止再改申报并允许正式出清。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from auth import AuthHeader, require_dispatcher
from db import (
    GATE_CLEAR_LOCK,
    begin_immediate,
    connect,
    gate_lock_key,
    gate_snapshot,
    now_iso,
    release_lock,
    try_claim_lock,
    write_audit,
    write_history,
)

router = APIRouter(tags=["gates"])


@router.get("/api/gates")
def list_gates(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT gs.period_id, dp.period_code, md.trade_date, gs.state, gs.closed_by, gs.closed_at,
                      dp.demand_mwh, dp.hour_start, dp.hour_end
               FROM gate_states gs
               JOIN delivery_periods dp ON dp.id=gs.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY md.trade_date, dp.hour_start"""
        ).fetchall()
        items = []
        for r in rows:
            item = dict(r)
            snap = gate_snapshot(conn, r["period_id"])
            # 对外只暴露两源同批复核后的有效闸态，杜绝单源假绿
            item["state"] = snap["state"]
            item["gate_conflict"] = snap["conflict"]
            item["gate_sources"] = {
                "delivery_periods": snap["delivery_periods"],
                "gate_states": snap["gate_states"],
            }
            if not snap["conflict"] and snap["state"] == "closed":
                item["closed_by"] = r["closed_by"]
                item["closed_at"] = r["closed_at"]
            else:
                item["closed_by"] = None
                item["closed_at"] = None
            items.append(item)
    return {"items": items}


@router.post("/api/gates/{period_id}/close")
def close_gate(period_id: int, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        begin_immediate(conn)
        per = conn.execute(
            "SELECT id, gate_state FROM delivery_periods WHERE id=?", (period_id,)
        ).fetchone()
        if not per:
            raise HTTPException(404, "交割时段不存在")
        snap = gate_snapshot(conn, period_id)
        if snap["state"] == "closed":
            raise HTTPException(409, "申报闸已关闭")
        key = gate_lock_key(period_id)
        if not try_claim_lock(conn, key, user, 300):
            write_audit(
                conn,
                user,
                "闸锁争用",
                f"period:{period_id}",
                {"lock": GATE_CLEAR_LOCK, "formal_run_blocked": False, "route": "关闸"},
            )
            conn.commit()
            raise HTTPException(409, "关闸出清互斥被占用，暂不可关闸")
        # 两源同事务同批置 closed，闸态与关闸戳一次落齐；
        # 若原为单源半写（conflict），此处一并复核补齐，不留永久冲突
        conn.execute(
            "UPDATE delivery_periods SET gate_state='closed' WHERE id=?",
            (period_id,),
        )
        conn.execute(
            """INSERT INTO gate_states(period_id,state,closed_by,closed_at)
               VALUES (?,?,?,?)
               ON CONFLICT(period_id) DO UPDATE SET state='closed', closed_by=excluded.closed_by,
                 closed_at=excluded.closed_at""",
            (period_id, "closed", user, now_iso()),
        )
        write_history(conn, "gate_states", period_id, "state", snap["gate_states"], "closed", user)
        write_history(
            conn, "delivery_periods", period_id, "gate_state", snap["delivery_periods"], "closed", user
        )
        write_audit(
            conn,
            user,
            "关申报闸",
            f"period:{period_id}",
            {"repaired_conflict": snap["conflict"]},
        )
        # 关闸与正式出清互斥；关闸本事务完成即让出互斥位，供随后正式出清占用
        release_lock(conn, key, user)
        conn.commit()
    return {"period_id": period_id, "state": "closed", "gate_conflict": False}