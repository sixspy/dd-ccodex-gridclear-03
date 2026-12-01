"""gc-f03 失败测乙 —— 申报曲线页把「闸开」映成「已关」假绿。

事故夹具：gate_states=closed 而 delivery_periods.gate_state=open。
失败口径：
1) 申报曲线页依赖的 /api/market/bids 必须回传同批复核后的有效闸态，
   闸开时不得被单一 gate_states 来源染成已关。
2) 出清看板 /api/market/dashboard 与申报闸 /api/gates 两个服务给出的
   有效闸态必须一致（假绿不得分属不同服务、单点救齐）。
3) 前端闸徽纯函数对 open 不得输出「已关闸/绿灯」，申报曲线页须接线该函数。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from gc_f03_common import ROOT, period_id_for, stage_incident


def _effective(payload: dict) -> dict:
    return {
        "gate_state": payload.get("gate_state"),
        "gate_conflict": payload.get("gate_conflict"),
    }


def test_bid_curve_api_reports_open_under_staged_incident(incident_env):
    env = incident_env
    stage_incident(env)
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])

    bids = env.client.get(f"/api/market/bids/{pid}", headers=env.headers).json()
    board = env.client.get(f"/api/market/dashboard/{pid}", headers=env.headers).json()
    gates = env.client.get("/api/gates", headers=env.headers).json()["items"]
    gate_row = next(g for g in gates if g["period_id"] == pid)

    assert bids["gate_state"] == "open"
    assert bids["gate_conflict"] is True
    # 申报曲线页、出清看板、申报闸服务三处口径一致，不得单点救齐
    assert _effective(board) == {"gate_state": "open", "gate_conflict": True}
    assert gate_row["state"] == "open"
    assert gate_row["gate_conflict"] is True
    # 闸态与边际价同批对齐：同一响应内给出闸态与该时段最新快照/正式跑次
    assert "latest_snapshot" in board
    assert board["latest_snapshot"] is None
    assert board["formal_run_count"] == 0
    assert "formal_runs_before" in board


def test_calendar_period_gate_not_painted_closed(incident_env):
    env = incident_env
    stage_incident(env)
    pid = period_id_for(env.client, env.headers, env.incident["period_code"])

    periods = env.client.get("/api/market/periods", headers=env.headers).json()["items"]
    row = next(p for p in periods if p["id"] == pid)

    assert row["gate_state"] == "open"
    assert row["gate_conflict"] is True


def test_gate_badge_pure_function_keeps_open_open():
    """用 node 直接执行前端闸徽纯函数，防止 open 被渲染成已关假绿。"""
    script = (
        "import { gateBadge } from "
        f"{json.dumps((ROOT / 'frontend' / 'js' / 'gate_status.js').as_uri())};\n"
        "const open = gateBadge({gate_state:'open', gate_conflict:false});\n"
        "const conflict = gateBadge({gate_state:'open', gate_conflict:true});\n"
        "const closed = gateBadge({gate_state:'closed', gate_conflict:false});\n"
        "console.log(JSON.stringify({open, conflict, closed}));\n"
    )
    out = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    badges = json.loads(out.stdout)

    assert badges["open"]["closed"] is False
    assert badges["open"]["label"] != "已关闸"
    assert badges["open"]["tone"] != "closed"
    assert badges["conflict"]["closed"] is False
    assert badges["conflict"]["tone"] == "conflict"
    assert badges["closed"]["closed"] is True
    assert badges["closed"]["label"] == "已关闸"


def test_bid_curve_page_wires_gate_badge_and_does_not_hardcode_closed():
    bid_page = (ROOT / "frontend" / "js" / "views" / "bid_curves.js").read_text(encoding="utf-8")
    clearing_page = (ROOT / "frontend" / "js" / "views" / "clearing_board.js").read_text(encoding="utf-8")
    calendar_page = (ROOT / "frontend" / "js" / "views" / "calendar_view.js").read_text(encoding="utf-8")
    app_js = (ROOT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")

    # 申报曲线页与出清看板页各自绑定独立闸徽，服务端口径单一来源
    assert "bidGate" in bid_page
    assert "已关闸" not in bid_page
    assert "boardGate" in clearing_page
    assert "已关闸" not in clearing_page
    # 川页均引用同一闸徽纯函数，禁止各页自造“绿”
    assert "gateBadge" in app_js
    assert "gate_status.js" in app_js
    # 交易日历页暴露冲突标记，不把冲突画成已关
    assert "gate_conflict" in calendar_page


def test_frontend_module_syntax_ok():
    """node 语法检查三张涉闸页面与闸徽模块，防模板串断裂。"""
    for rel in (
        "frontend/js/gate_status.js",
        "frontend/js/views/bid_curves.js",
        "frontend/js/views/clearing_board.js",
        "frontend/js/views/calendar_view.js",
        "frontend/js/views/audit_view.js",
    ):
        path = ROOT / rel
        out = subprocess.run(
            ["node", "--check", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        # .js 为 ES module，node --check 可能按 CJS 解析；失败时用 --input-type=module 复检
        if out.returncode != 0:
            src = path.read_text(encoding="utf-8")
            out = subprocess.run(
                ["node", "--input-type=module", "--check"],
                input=src,
                capture_output=True,
                text=True,
                timeout=60,
            )
        assert out.returncode == 0, f"{rel}: {out.stderr[:400]}"


if __name__ == "__main__":
    sys.exit("pytest 驱动")
