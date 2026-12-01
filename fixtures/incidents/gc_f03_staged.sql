-- 事故夹具 gc_f03：时段 P-1400，申报闸仍开，却被写成正式出清。
-- 原生事故形态：出清看板在 P-1400 的闸态显示未关，边际价却已产出；
-- 复现靠两路服务各自写作（看板读 gate_states / delivery_periods，
-- 出清读 gate_states），两边闸态不同批，形成“闸开仍出正式边际价”。
--
-- 施加方式：先在测试库 init_db() 落种子，再执行本脚本。
-- 执行后：P-1400 的 gate_states 已被改成 closed（假关闸），
--         delivery_periods.gate_state 仍为 open；闸态栏因此显示“开放”，
--         而正式出清闸控（只认 gate_states）放行，正式跑次 +1。

UPDATE gate_states
SET state = 'closed',
    closed_by = 'fixture-gc-f03',
    closed_at = '2026-11-30T13:59:00'
WHERE period_id = (
    SELECT dp.id FROM delivery_periods dp WHERE dp.period_code = 'P-1400'
);
