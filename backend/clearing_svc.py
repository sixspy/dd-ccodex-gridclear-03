"""出清演算：正式须已关闸；试算不写正式快照。

甲路径（本枪钉死）：申报闸未经两源同批确认关闭时，正式出清整笔拒写，
同事务回滚，正式出清跑次零增；关闸与正式出清共用「关闸出清互斥」，
败方只记闸锁争用痕，正式出清位禁写。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher
from clearing_engine import merit_order_clear, replay_clearing_audit, validate_segment_curve
from db import (
    GATE_CLEAR_LOCK,
    begin_immediate,
    connect,
    gate_lock_key,
    gate_snapshot,
    gate_stamp,
    lock_holder,
    now_iso,
    try_claim_lock,
    write_audit,
    write_history,
)

router = APIRouter(tags=["clearing"])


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


def _formal_run_count(conn, period_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=? AND run_mode='formal'",
        (period_id,),
    ).fetchone()["c"]


def _reject_formal(
    conn,
    user: str,
    period_id: int,
    before: int,
    reason: str,
    gate: dict | None = None,
) -> None:
    """整笔拒写：先回滚本事务内可能的写入，再把拒写与回滚痕迹写入审计。"""
    if conn.in_transaction:
        conn.rollback()
    begin_immediate(conn)
    after = _formal_run_count(conn, period_id)
    payload = {
        "reason": reason,
        "rolled_back": True,
        "formal_runs_before": before,
        "formal_runs_after": after,
        "formal_runs_delta": after - before,
    }
    if gate:
        payload["gate_sources"] = {
            "delivery_periods": gate["delivery_periods"],
            "gate_states": gate["gate_states"],
        }
        payload["gate_conflict"] = gate["conflict"]
    write_audit(conn, user, "正式出清拒写", f"period:{period_id}", payload)
    # 回滚痕挂在该时段正式出清位上（尚无跑次行，row_id 记 0 并标明时段）
    write_history(
        conn,
        "clearing_runs",
        0,
        f"formal_run@period:{period_id}",
        "formal_candidate",
        "rolled_back",
        user,
    )
    conn.commit()


@router.post("/api/clearings/run")
def run_clearing(body: RunClearingIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    is_formal = body.run_mode == "formal"
    with connect() as conn:
        if is_formal:
            # 闸控与占锁同处一个写事务，判闸—占锁—落跑次不可被并发插入
            begin_immediate(conn)
        per = conn.execute(
            "SELECT id, demand_mwh FROM delivery_periods WHERE id=?",
            (body.period_id,),
        ).fetchone()
        if not per:
            if conn.in_transaction:
                conn.rollback()
            raise HTTPException(404, "交割时段不存在")

        if is_formal:
            before = _formal_run_count(conn, body.period_id)
            gate = gate_snapshot(conn, body.period_id)
            if gate["conflict"]:
                _reject_formal(conn, user, body.period_id, before, "闸态两源冲突", gate)
                raise HTTPException(409, "闸态两源不一致，禁止正式出清")
            if gate["state"] != "closed":
                _reject_formal(conn, user, body.period_id, before, "申报闸未关", gate)
                raise HTTPException(409, "申报闸未关，禁止正式出清")
            lock_key = gate_lock_key(body.period_id)
            if before > 0:
                # 正式出清位一次性写入：已有正式跑次即禁再写，不依赖锁 TTL 回收
                write_audit(
                    conn,
                    user,
                    "闸锁争用",
                    f"period:{body.period_id}",
                    {
                        "lock": GATE_CLEAR_LOCK,
                        "reason": "formal_slot_occupied",
                        "formal_run_blocked": True,
                        "formal_runs_before": before,
                        "formal_runs_after": before,
                    },
                )
                conn.commit()
                raise HTTPException(409, "正式出清位已写，禁止重复正式出清")
            if not try_claim_lock(conn, lock_key, user, 300, exclusive=True):
                holder = lock_holder(conn, lock_key)
                write_audit(
                    conn,
                    user,
                    "闸锁争用",
                    f"period:{body.period_id}",
                    {
                        "lock": GATE_CLEAR_LOCK,
                        "holder": holder,
                        "formal_run_blocked": True,
                        "formal_runs_before": before,
                        "formal_runs_after": before,
                    },
                )
                conn.commit()
                raise HTTPException(409, "关闸出清互斥被占用，正式出清位禁写")

        segments = conn.execute(
            """SELECT unit_code, segment_no, price_yuan_mwh, quantity_mwh
               FROM bid_segments WHERE period_id=? AND bid_status='submitted'""",
            (body.period_id,),
        ).fetchall()
        seg_list = [dict(s) for s in segments]
        issues = validate_segment_curve(seg_list)
        if issues:
            if conn.in_transaction:
                conn.rollback()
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

        cur = conn.execute(
            """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,total_cleared_mwh,
               runner,created_at,payload_json,gate_stamp)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                body.period_id,
                body.run_mode,
                outcome.marginal_price,
                outcome.total_cleared_mwh,
                user,
                now_iso(),
                json.dumps(payload, ensure_ascii=False),
                gate_stamp(conn, body.period_id) if is_formal else None,
            ),
        )
        run_id = cur.lastrowid

        snapshot_status = "trial" if body.run_mode == "trial" else "pending_seal"
        snap_cur = conn.execute(
            """INSERT INTO clearing_snapshots(run_id,period_id,snapshot_status,marginal_price,
               total_cleared_mwh,detail_json,created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (
                run_id,
                body.period_id,
                snapshot_status,
                outcome.marginal_price,
                outcome.total_cleared_mwh,
                json.dumps(payload, ensure_ascii=False),
                now_iso(),
            ),
        )
        snapshot_id = snap_cur.lastrowid
        detail = {"mode": body.run_mode, "run_id": run_id, "snapshot_id": snapshot_id}
        if is_formal:
            detail["gate_cleared_with_run"] = True
            detail["lock"] = gate_lock_key(body.period_id)
        write_audit(
            conn,
            user,
            "跑出清",
            f"period:{body.period_id}",
            detail,
        )
        conn.commit()

    return {
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "run_mode": body.run_mode,
        "marginal_price_yuan_mwh": outcome.marginal_price,
        "total_cleared_mwh": outcome.total_cleared_mwh,
        "persisted_formal_snapshot": body.run_mode == "formal",
        "audit": audit_pack,
    }
