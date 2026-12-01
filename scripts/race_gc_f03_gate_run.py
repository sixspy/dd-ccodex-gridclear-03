#!/usr/bin/env python3
"""并发双请求脚本 race_gc_f03_gate_run —— 「关闸出清互斥」争用复现/回归。

两路请求在同一把锁上并发抢：
- --mode lock   双路 POST /api/locks/acquire（缺原子占锁时双成）
- --mode formal 双路 POST /api/clearings/run（关闸后正式出清位只许一路写）

输出最后一行恒为 JSON 汇总，供 tests/gc_f03_race_gate.py 与人工复核消费：
  {"mode":..., "rounds":N, "wins":N, "conflicts":N, "double_wins":N}
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
from pathlib import Path

LOCK_KEY = "关闸出清互斥"
ROOT = Path(__file__).resolve().parents[1]


def _bootstrap(db_path: str):
    sys.path.insert(0, str(ROOT / "backend"))
    import db

    db.DB_PATH = Path(db_path)
    db.init_db()
    with db.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(username,password_sha,role,display_name) VALUES (?,?,?,?)",
            ("dispatcher2", db.sha_password("grid123"), "dispatcher", "出清调度二席"),
        )
        conn.commit()
    from fastapi.testclient import TestClient

    from app import app

    return TestClient(app)


def _headers(client, username: str) -> dict:
    tok = client.post(
        "/api/login", json={"username": username, "password": "grid123"}
    ).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _run_round(client, headers_a, headers_b, mode: str, period_id: int) -> list[int]:
    barrier = threading.Barrier(2)
    codes: list[int] = []

    def _hit(headers: dict) -> None:
        barrier.wait()
        if mode == "lock":
            r = client.post(
                "/api/locks/acquire",
                headers=headers,
                json={"lock_key": LOCK_KEY, "ttl_seconds": 60},
            )
        else:
            r = client.post(
                "/api/clearings/run",
                headers=headers,
                json={"period_id": period_id, "run_mode": "formal"},
            )
        codes.append(r.status_code)

    threads = [
        threading.Thread(target=_hit, args=(headers_a,)),
        threading.Thread(target=_hit, args=(headers_b,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(codes)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--mode", choices=["lock", "formal"], default="lock")
    ap.add_argument("--rounds", type=int, default=12)
    ap.add_argument("--period-id", type=int, default=0)
    args = ap.parse_args()

    client = _bootstrap(args.db)
    ha = _headers(client, "dispatcher")
    hb = _headers(client, "dispatcher2")
    period_id = args.period_id or _first_period(client, ha)

    if args.mode == "formal":
        client.post(f"/api/gates/{period_id}/close", headers=ha)

    wins = conflicts = double_wins = 0
    for _ in range(args.rounds):
        codes = _run_round(client, ha, hb, args.mode, period_id)
        if codes == [200, 409]:
            wins += 1
        elif codes == [200, 200]:
            double_wins += 1
        if 409 in codes:
            conflicts += 1
        if args.mode == "lock":
            client.post("/api/locks/release", headers=ha, json={"lock_key": LOCK_KEY})
            client.post("/api/locks/release", headers=hb, json={"lock_key": LOCK_KEY})

    with sqlite3.connect(args.db) as conn:
        conn.row_factory = sqlite3.Row
        formal_runs = conn.execute(
            "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=? AND run_mode='formal'",
            (period_id,),
        ).fetchone()["c"]
        contention = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='闸锁争用'"
        ).fetchone()["c"]

    summary = {
        "mode": args.mode,
        "period_id": period_id,
        "rounds": args.rounds,
        "wins": wins,
        "conflicts": conflicts,
        "double_wins": double_wins,
        "formal_runs": formal_runs,
        "contention_audits": contention,
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _first_period(client, headers: dict) -> int:
    items = client.get("/api/market/periods", headers=headers).json()["items"]
    for p in items:
        if p["period_code"] == "P-1400":
            return p["id"]
    return items[0]["id"]


if __name__ == "__main__":
    raise SystemExit(main())
