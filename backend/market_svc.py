"""交易日历、主体、机组与申报曲线查询。"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_trader_or_dispatcher, require_user
from db import connect, consistent_read, gate_snapshot, gate_stamp, now_iso, write_audit

router = APIRouter(tags=["market"])


def _gate_fields(conn, period_id: int) -> dict:
    """有效闸态与冲突标记：两源同批复核，供各页共用同一口径。"""
    snap = gate_snapshot(conn, period_id)
    return {"gate_state": snap["state"], "gate_conflict": snap["conflict"]}


class BidSegmentIn(BaseModel):
    period_id: int
    unit_code: str
    segment_no: int
    price_yuan_mwh: float
    quantity_mwh: float


@router.get("/api/market/days")
def market_days(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM market_days ORDER BY trade_date DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/periods")
def delivery_periods(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY md.trade_date, dp.hour_start"""
        ).fetchall()
        items = []
        for r in rows:
            item = dict(r)
            item.update(_gate_fields(conn, r["id"]))
            items.append(item)
    return {"items": items}


@router.get("/api/market/participants")
def participants(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM participants ORDER BY participant_key"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/units")
def generating_units(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT gu.*, p.participant_name AS owner_name
               FROM generating_units gu
               LEFT JOIN participants p ON p.participant_key=gu.owner_key
               ORDER BY gu.unit_code"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/bids/{period_id}")
def bids_for_period(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT bs.*, gu.unit_name, gu.fuel_type
               FROM bid_segments bs
               JOIN generating_units gu ON gu.unit_code=bs.unit_code
               WHERE bs.period_id=?
               ORDER BY bs.unit_code, bs.segment_no""",
            (period_id,),
        ).fetchall()
        # 申报曲线页与出清看板、申报闸服务共用同批闸态口径，防单点假绿
        gate = _gate_fields(conn, period_id)
    return {"period_id": period_id, "items": [dict(r) for r in rows], **gate}


@router.post("/api/market/bids")
def submit_bid(body: BidSegmentIn, authorization: AuthHeader):
    user = require_trader_or_dispatcher(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        gate = gate_snapshot(conn, body.period_id)
        if gate["conflict"]:
            raise HTTPException(409, "闸态两源冲突，暂不受理申报")
        if gate["state"] == "closed":
            raise HTTPException(409, "申报闸已关，不可再报")
        conn.execute(
            """INSERT INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,
               quantity_mwh,bid_status,submitted_by,submitted_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(period_id,unit_code,segment_no) DO UPDATE SET
                 price_yuan_mwh=excluded.price_yuan_mwh,
                 quantity_mwh=excluded.quantity_mwh,
                 submitted_by=excluded.submitted_by,
                 submitted_at=excluded.submitted_at""",
            (
                body.period_id,
                body.unit_code,
                body.segment_no,
                body.price_yuan_mwh,
                body.quantity_mwh,
                "submitted",
                user,
                now_iso(),
            ),
        )
        write_audit(conn, user, "提交报价段", body.unit_code, body.model_dump())
        conn.commit()
    return {"saved": True}


@router.get("/api/market/dashboard/{period_id}")
def period_dashboard(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        # 闸态、最新快照、正式跑次同读一批，防“闸态与边际价跨批错位”
        with consistent_read(conn):
            per = conn.execute(
                """SELECT dp.*, md.trade_date
                   FROM delivery_periods dp
                   JOIN market_days md ON md.id=dp.market_day_id
                   WHERE dp.id=?""",
                (period_id,),
            ).fetchone()
            if not per:
                raise HTTPException(404, "交割时段不存在")
            snap = conn.execute(
                """SELECT * FROM clearing_snapshots WHERE period_id=?
                   ORDER BY id DESC LIMIT 1""",
                (period_id,),
            ).fetchone()
            gate = _gate_fields(conn, period_id)
            stamp = gate_stamp(conn, period_id)
            lock = conn.execute(
                "SELECT locked FROM congestion_locks WHERE period_id=?", (period_id,)
            ).fetchone()
            formal_sum = conn.execute(
                """SELECT COALESCE(SUM(energy_mwh),0) s FROM settlement_entries
                   WHERE period_id=? AND entry_kind='formal'""",
                (period_id,),
            ).fetchone()["s"]
            formal_runs = conn.execute(
                """SELECT COUNT(*) c FROM clearing_runs
                   WHERE period_id=? AND run_mode='formal'""",
                (period_id,),
            ).fetchone()["c"]
            trial_runs = conn.execute(
                """SELECT COUNT(*) c FROM clearing_runs
                   WHERE period_id=? AND run_mode='trial'""",
                (period_id,),
            ).fetchone()["c"]
            rejected_runs = conn.execute(
                """SELECT COUNT(*) c FROM audit_logs
                   WHERE action='正式出清拒写' AND target=?""",
                (f"period:{period_id}",),
            ).fetchone()["c"]
            last_reject = conn.execute(
                """SELECT detail_json FROM audit_logs
                   WHERE action='正式出清拒写' AND target=? ORDER BY id DESC LIMIT 1""",
                (f"period:{period_id}",),
            ).fetchone()
            reject_before = reject_after = formal_runs
            if last_reject and last_reject["detail_json"]:
                try:
                    detail = json.loads(last_reject["detail_json"])
                    reject_before = int(detail.get("formal_runs_before", formal_runs))
                    reject_after = int(detail.get("formal_runs_after", formal_runs))
                except (ValueError, TypeError):
                    reject_before = reject_after = formal_runs
            # 账实可对：每条正式跑次都须携带当轮关闸戳，未戳或戳不符即视为错账
            unstamped = conn.execute(
                """SELECT COUNT(*) c FROM clearing_runs
                   WHERE period_id=? AND run_mode='formal'
                     AND (gate_stamp IS NULL OR gate_stamp != COALESCE(?, ''))""",
                (period_id, stamp),
            ).fetchone()["c"]
            latest_run = conn.execute(
                """SELECT id, run_mode, gate_stamp, created_at FROM clearing_runs
                   WHERE period_id=? ORDER BY id DESC LIMIT 1""",
                (period_id,),
            ).fetchone()
    return {
        "period": dict(per),
        # 闸态与边际价同批对齐：闸态、最新快照、正式跑次同一响应内给出
        "gate_state": gate["gate_state"],
        "gate_conflict": gate["gate_conflict"],
        "latest_snapshot": dict(snap) if snap else None,
        "latest_run": dict(latest_run) if latest_run else None,
        "formal_run_count": formal_runs,
        "trial_run_count": trial_runs,
        # 最新一笔正式出清判定的账实：拒写前后跑次即账面证据
        "formal_runs_before": reject_before,
        "formal_runs_after": reject_after,
        "formal_runs_rejected": rejected_runs,
        "formal_runs_unstamped": unstamped,
        "gate_stamp": stamp,
        "congestion_locked": bool(lock and lock["locked"]),
        "formal_settlement_mwh": formal_sum,
    }