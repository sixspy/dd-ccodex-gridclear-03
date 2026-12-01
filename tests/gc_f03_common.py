"""共享夹具：gc-f03 事故「时段P-1400闸开仍跑正式出清」。

本文件只提供夹具与前序工具，不含断言；三份失败测分别导入：
- gc_f03_gate_clear.py   失败测甲：闸开仍插入 formal 出清跑次
- gc_f03_mirage_gate.py  失败测乙：申报曲线页把闸开映成已关假绿
- gc_f03_race_gate.py    争用失败测：两路抢「关闸出清互斥」缺持锁仍双成
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
INCIDENT_JSON = ROOT / "fixtures" / "incidents" / "p1400_gate_open_formal_run.json"
INCIDENT_SQL = ROOT / "fixtures" / "incidents" / "gc_f03_staged.sql"
LOCK_KEY = "关闸出清互斥"


def load_incident() -> dict:
    return json.loads(INCIDENT_JSON.read_text(encoding="utf-8"))


def stage_incident(env) -> None:
    env.exec_sql(INCIDENT_SQL.read_text(encoding="utf-8"))


def period_id_for(c: TestClient, headers: dict, period_code: str) -> int:
    for p in c.get("/api/market/periods", headers=headers).json()["items"]:
        if p["period_code"] == period_code:
            return p["id"]
    raise AssertionError(f"夹具缺少时段 {period_code}")


def _connect(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def formal_run_count(db_path, period_id: int) -> int:
    with _connect(db_path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM clearing_runs WHERE period_id=? AND run_mode='formal'",
            (period_id,),
        ).fetchone()[0]


def formal_snapshot_count(db_path, period_id: int) -> int:
    with _connect(db_path) as conn:
        return conn.execute(
            """SELECT COUNT(*) FROM clearing_snapshots
               WHERE period_id=? AND snapshot_status='pending_seal'""",
            (period_id,),
        ).fetchone()[0]


def audit_actions(db_path) -> list[str]:
    with _connect(db_path) as conn:
        return [r[0] for r in conn.execute("SELECT action FROM audit_logs ORDER BY id")]


def audit_rows(db_path) -> list[sqlite3.Row]:
    with _connect(db_path) as conn:
        return list(conn.execute("SELECT * FROM audit_logs ORDER BY id"))


def change_history_rows(db_path) -> list[sqlite3.Row]:
    with _connect(db_path) as conn:
        return list(conn.execute("SELECT * FROM change_history ORDER BY id"))
