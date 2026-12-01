# 架构取舍册 · 未关申报闸禁跑正式出清

- 编号：`gridclear-03`
- 主链路：**未关申报闸禁跑正式出清**
- 垂类：其它垂类行业 / 电力现货出清与结算 · 申报闸与正式出清
- 事故：申报闸仍开着，出清演算却跑出正式边际价；正式跑次被插队写入。

## 一、两路径（本轮只走甲，禁混用）

| 路径 | 做法 | 正式跑次影响 |
| --- | --- | --- |
| **甲（本轮钉死）** | 闸未两源同批确认关闭时，正式出清**整笔拒写并同事务回滚** | 零增 |
| 乙（本轮不用） | 闸开时另开独立试算出清影子簿，关闸后服务端原子升正 | 升正前零改 |

正确性口径只能二选一；本枪钉死甲，闸控班禁走第三路。乙路径的“试算影子簿”
仅是现有 `run_mode=trial` 的既有能力，**不得**被当成正式出清的旁路升正。

## 二、甲路径落点

1. **闸态两源同批复核**（`db.gate_snapshot`）
   - `delivery_periods.gate_state` 与 `gate_states.state` 均须为 `closed` 才算关闸。
   - 任一单源 `closed` 即 `gate_conflict=True`，有效闸态回落 `open`。
   - 对外所有端点（`/api/gates`、`/api/market/periods`、`/api/market/bids/{id}`、
     `/api/market/dashboard/{id}`）统一回传 `gate_state` + `gate_conflict`。
   - 根因：旧实现闸控只认 `gate_states`，看板/日历只认 `delivery_periods`，
     两侧不同批即出现“看板显示闸开、正式出清放行”的假绿。

2. **正式出清闸控**（`clearing_svc.run_clearing`）
   - `BEGIN IMMEDIATE` 内判闸 → 取「关闸出清互斥」→ 落跑次，判—锁—写不可插队。
   - 闸开 / 闸态冲突 → `_reject_formal`：回滚本事务 → 写审计 `正式出清拒写`
     （含 `rolled_back`、`formal_runs_before/after`、双源闸态）→ 写变更留痕
     `formal_run@period:N = rolled_back` → 409。正式跑次零增。

3. **同批对齐**
   - 关闸：两源同事务同批置 `closed` + 写两表变更留痕；若原为单源半写，
     关闸动作一并补齐并记 `repaired_conflict`。
   - 出清看板：`consistent_read` 读事务内一次取齐闸态、最新快照、正式跑次、闸戳。
   - 闸戳 `gate_stamp = closed_by@closed_at` 仅在两源一致关闸时生成，
     正式跑次必须带戳；`formal_runs_unstamped` 供对账。

4. **封存防线**（`snapshots_svc.seal_snapshot`）
   - 闸开或两源冲突时禁止封存正式快照，堵住“闸开边际价”顺封存链升正结算。

## 三、并发段（另起，禁写进取舍册正文）

- 占位键：**关闸出清互斥**（`db.GATE_CLEAR_LOCK`）。
- 采用 SQLite `BEGIN IMMEDIATE` 串行“查—占”，`try_claim_lock(exclusive=True)`
  占正式出清位；败方 409 且只记 `闸锁争用`（`formal_run_blocked`），正式出清位禁写。
- 锁带 TTL，过期可被接管，避免互斥位卡死。
- 关闸事务内短暂占用互斥位，完成即释放，供随后正式出清占用。
- 并发双请求脚本：`scripts/race_gc_f03_gate_run.py`
  （`--mode lock|formal`，末行 JSON 汇总 `double_wins/conflicts/formal_runs`）。

## 四、回归与验收

- 夹具：`fixtures/incidents/p1400_gate_open_formal_run.json` +
  `fixtures/incidents/gc_f03_staged.sql`（P-1400：`gate_states=closed`、
  `delivery_periods=open`）。
- 失败测：
  - `tests/gc_f03_gate_clear.py`（甲：闸开仍插入 formal 跑次）
  - `tests/gc_f03_mirage_gate.py`（乙：申报曲线页把闸开映成已关假绿）
  - `tests/gc_f03_race_gate.py`（争用：两路抢「关闸出清互斥」缺持锁仍双成）
- 三红分属不同服务（出清演算 / 申报曲线+看板+闸服务 / 锁争用），
  P6 压迫 >110 轮（`PRESSURE_ROUNDS = 120`）。
- 页面通读顺序：申报曲线 → 机组 → 交易日历 → 出清看板 → 操作审计。

## 五、验收口径

- 闸态与出清跑次同批对齐，且落到**正式跑次零增**。
- 出清页绿灯不得代关闸戳；绿灯只表示两源一致关闸，跑次须另带 `gate_stamp`。
- 同事务回滚痕迹进审计（`正式出清拒写`）与变更留痕；正式跑次账实可对。
