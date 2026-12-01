/**
 * 闸徽纯函数：把服务端「两源同批复核」后的有效闸态渲染成徽记。
 *
 * 口径：只有 gate_state === 'closed' 才算已关闸；
 *       两源冲突时一律回落 open，不得把闸开染成已关假绿。
 */
export function gateBadge(payload) {
  const conflict = !!(payload && payload.gate_conflict);
  const closed = !!(payload && payload.gate_state === "closed" && !conflict);
  if (conflict) {
    return { state: "open", closed: false, label: "闸态冲突", tone: "conflict" };
  }
  if (closed) {
    return { state: "closed", closed: true, label: "已关闸", tone: "closed" };
  }
  return { state: "open", closed: false, label: "开放申报", tone: "open" };
}
