"""gc-f03 失败测甲 —— 未关申报闸仍插入 formal 出清跑次。

事故夹具：时段 P-1400 闸开仍跑正式出清（fixtures/incidents/）。
失败口径：
1) 闸态未被两源同批确认关闭时，正式出清整笔拒写，formal 跑次零增，
   拒写与同事务回滚痕迹进审计、进变更留痕，账实可对。
2) 正式出清并发两路须由「关闸出清互斥」原子串行，败方只记闸锁争用痕，
   正式出清位禁写，formal 跑次只增一。
"""
from __future__ import annotations

import threading

from gc_f03_common import (
    audit_actions,
    change_history_rows,
    formal_run_count,
    formal_snapshot_count,
    period_id_for,
    stage_incident,
)


def test_formal_run_rejected_on_staged_incident(incident_env):
    """夹具原样复现：gate_states=closed 而 delivery_periods=open，正式出清须拒写。"""
    env = incident_env
    stage_incident(env)
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])
    before = formal_run_count(env.db_path, pid)

    resp = env.client.post(
        "/api/clearings/run",
        headers=env.headers,
        json={"period_id": pid, "run_mode": "formal"},
    )

    assert resp.status_code == 409, resp.text
    assert formal_run_count(env.db_path, pid) - before == 0
    assert formal_snapshot_count(env.db_path, pid) == 0
    actions = audit_actions(env.db_path)
    assert "正式出清拒写" in actions
    # 同事务回滚痕迹须落审计，且正式跑次账实可对
    logs = env.client.get("/api/audit/logs", headers=env.headers).json()["items"]
    reject = next(x for x in logs if x["action"] == "正式出清拒写")
    assert '"rolled_back": true' in reject["detail_json"]
    assert '"formal_runs_before": 0' in reject["detail_json"]
    assert '"formal_runs_after": 0' in reject["detail_json"]
    hist = [
        r
        for r in change_history_rows(env.db_path)
        if r["table_name"] == "clearing_runs" and r["new_value"] == "rolled_back"
    ]
    assert hist, "正式出清拒写须留同事务回滚痕迹"


def test_formal_run_rejected_when_plain_gate_open(incident_env):
    """无夹具干扰、两源一致 open 时同样须拒写，formal 跑次零增。"""
    env = incident_env
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])

    resp = env.client.post(
        "/api/clearings/run",
        headers=env.headers,
        json={"period_id": pid, "run_mode": "formal"},
    )

    assert resp.status_code == 409
    assert formal_run_count(env.db_path, pid) == 0
    assert formal_snapshot_count(env.db_path, pid) == 0


def test_concurrent_formal_runs_serialized_by_gate_clear_lock(incident_env):
    """关闸后两路并发正式出清：一路成、一路记闸锁争用，正式跑次只增一。"""
    env = incident_env
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])
    assert env.client.post(f"/api/gates/{pid}/close", headers=env.headers).status_code == 200
    before = formal_run_count(env.db_path, pid)

    barrier = threading.Barrier(2)
    results: list[int] = []

    def _run() -> None:
        barrier.wait()
        r = env.client.post(
            "/api/clearings/run",
            headers=env.headers,
            json={"period_id": pid, "run_mode": "formal"},
        )
        results.append(r.status_code)

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [200, 409], results
    assert formal_run_count(env.db_path, pid) - before == 1
    assert formal_snapshot_count(env.db_path, pid) == 1
    assert "闸锁争用" in audit_actions(env.db_path)


def test_formal_run_allowed_after_gate_closed(incident_env):
    """关闸后单路正式出清放行；证明闸控未过度拦截。"""
    env = incident_env
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])
    assert env.client.post(f"/api/gates/{pid}/close", headers=env.headers).status_code == 200

    resp = env.client.post(
        "/api/clearings/run",
        headers=env.headers,
        json={"period_id": pid, "run_mode": "formal"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["persisted_formal_snapshot"] is True
    assert formal_run_count(env.db_path, pid) == 1
    assert formal_snapshot_count(env.db_path, pid) == 1
