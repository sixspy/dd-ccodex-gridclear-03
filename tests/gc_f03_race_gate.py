"""gc-f03 争用失败测 —— 两路抢「关闸出清互斥」缺持锁仍双成须红。

失败口径：
1) 锁获取在并发下必须至多一路成；败方 409 且只记「闸锁争用」，不改锁主。
2) 关闸 + 正式出清须持同把锁；无持锁抢跑正式出清的败方，正式出清位禁写。
3) 并发正式出清终态：formal 跑次 +1、快照 +1，另一路只留争用痕。
"""
from __future__ import annotations

import json
import subprocess
import threading

from gc_f03_common import (
    ROOT,
    audit_rows,
    formal_run_count,
    formal_snapshot_count,
    period_id_for,
)

LOCK_KEY = "关闸出清互斥"
RACE_ROUNDS = 40


def _scan_actions(db_path) -> list[str]:
    return [r["action"] for r in audit_rows(db_path)]


def test_lock_acquire_is_atomic_under_contention(incident_env):
    """并发双抢同一锁，每组至多一路成功；缺此原子性会双成。"""
    env = incident_env
    double_wins = 0

    for _ in range(RACE_ROUNDS):
        barrier = threading.Barrier(2)
        codes: list[int] = []

        def _grab(headers: dict) -> None:
            barrier.wait()
            r = env.client.post(
                "/api/locks/acquire",
                headers=headers,
                json={"lock_key": LOCK_KEY, "ttl_seconds": 60},
            )
            codes.append(r.status_code)

        threads = [
            threading.Thread(target=_grab, args=(env.headers,)),
            threading.Thread(target=_grab, args=(env.headers2,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if sorted(codes) == [200, 200]:
            double_wins += 1
        # 释放以便下一轮（持锁方未必是席一，两席都试）
        env.client.post("/api/locks/release", headers=env.headers, json={"lock_key": LOCK_KEY})
        env.client.post("/api/locks/release", headers=env.headers2, json={"lock_key": LOCK_KEY})

    assert double_wins == 0, f"{RACE_ROUNDS} 轮中有 {double_wins} 轮双成"


def test_lock_contention_leaves_contender_trace_only(incident_env):
    """败方 409，且只记闸锁争用痕，不写正式出清位。"""
    env = incident_env
    ok = env.client.post(
        "/api/locks/acquire", headers=env.headers,
        json={"lock_key": LOCK_KEY, "ttl_seconds": 300},
    )
    assert ok.status_code == 200
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])
    before = formal_run_count(env.db_path, pid)

    lost = env.client.post(
        "/api/locks/acquire", headers=env.headers2,
        json={"lock_key": LOCK_KEY, "ttl_seconds": 300},
    )

    assert lost.status_code == 409
    assert formal_run_count(env.db_path, pid) - before == 0
    assert "闸锁争用" in _scan_actions(env.db_path)
    detail = next(
        json.loads(r["detail_json"])
        for r in audit_rows(env.db_path)
        if r["action"] == "闸锁争用"
    )
    assert detail.get("formal_run_blocked") is True


def test_formal_run_requires_lock_fail_side_blocks_formal_slot(incident_env):
    """关闸后一路持锁跑正式出清；另一路无锁抢跑须 409 且正式出清位禁写。"""
    env = incident_env
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])
    assert env.client.post(f"/api/gates/{pid}/close", headers=env.headers).status_code == 200

    res: dict[str, int] = {}
    ready = threading.Barrier(2)

    def _run(name: str, headers: dict) -> None:
        ready.wait()
        r = env.client.post(
            "/api/clearings/run",
            headers=headers,
            json={"period_id": pid, "run_mode": "formal"},
        )
        res[name] = r.status_code

    threads = [
        threading.Thread(target=_run, args=("a", env.headers)),
        threading.Thread(target=_run, args=("b", env.headers2)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(res.values()) == [200, 409], res
    assert formal_run_count(env.db_path, pid) == 1
    assert formal_snapshot_count(env.db_path, pid) == 1
    assert "闸锁争用" in _scan_actions(env.db_path)


def test_race_script_double_request_is_red_under_contention(incident_env):
    """并发双请求脚本 race_gc_f03_gate_run：同一锁并发双抢须至多一路成。

    本测要求 scripts/race_gc_f03_gate_run.py 落地，并作为子进程执行；
    脚本以 JSON 汇总各路结果，供 CI 与人工复核。
    """
    env = incident_env
    script = ROOT / "scripts" / "race_gc_f03_gate_run.py"
    assert script.exists(), "缺少并发双请求脚本 race_gc_f03_gate_run.py"

    out = subprocess.run(
        [
            str(ROOT / ".venv" / "bin" / "python") if (ROOT / ".venv").exists() else "python3",
            str(script),
            "--db", str(env.db_path),
            "--mode", "lock",
            "--rounds", "12",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-800:]
    summary = json.loads(out.stdout.strip().splitlines()[-1])
    assert summary["double_wins"] == 0
    assert summary["conflicts"] >= 1


PRESSURE_ROUNDS = 120  # P6 压迫目标 > 110


def test_p6_pressure_lock_contention_over_110_rounds(incident_env):
    """P6 压迫：>110 轮并发抢锁，双成恒零、争用痕逐轮落审计。"""
    env = incident_env
    assert PRESSURE_ROUNDS > 110
    double_wins = 0
    conflicts = 0

    for _ in range(PRESSURE_ROUNDS):
        barrier = threading.Barrier(2)
        codes: list[int] = []

        def _grab(headers: dict) -> None:
            barrier.wait()
            r = env.client.post(
                "/api/locks/acquire",
                headers=headers,
                json={"lock_key": LOCK_KEY, "ttl_seconds": 60},
            )
            codes.append(r.status_code)

        threads = [
            threading.Thread(target=_grab, args=(env.headers,)),
            threading.Thread(target=_grab, args=(env.headers2,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if sorted(codes) == [200, 200]:
            double_wins += 1
        conflicts += codes.count(409)
        env.client.post("/api/locks/release", headers=env.headers, json={"lock_key": LOCK_KEY})
        env.client.post("/api/locks/release", headers=env.headers2, json={"lock_key": LOCK_KEY})

    assert double_wins == 0, f"{PRESSURE_ROUNDS} 轮压迫中有 {double_wins} 轮双成"
    assert conflicts >= 1


def test_p6_pressure_formal_runs_keep_single_formal_slot(incident_env):
    """P6 压迫：关闸后 >110 轮并发正式出清，正式跑次恒为 1。"""
    env = incident_env
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])
    assert env.client.post(f"/api/gates/{pid}/close", headers=env.headers).status_code == 200

    for _ in range(PRESSURE_ROUNDS):
        barrier = threading.Barrier(2)
        codes: list[int] = []

        def _run(headers: dict) -> None:
            barrier.wait()
            r = env.client.post(
                "/api/clearings/run",
                headers=headers,
                json={"period_id": pid, "run_mode": "formal"},
            )
            codes.append(r.status_code)

        threads = [
            threading.Thread(target=_run, args=(env.headers,)),
            threading.Thread(target=_run, args=(env.headers2,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert 200 not in codes or sorted(codes) == [200, 409], codes

    assert formal_run_count(env.db_path, pid) == 1
    assert formal_snapshot_count(env.db_path, pid) == 1
