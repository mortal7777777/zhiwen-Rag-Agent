/** 生成中消息排队：纯逻辑（Node 可测）。每会话 FIFO；新会话用 'new' 键。 */

export function queueKey(conversationId) {
  return conversationId == null ? 'new' : conversationId
}

export function enqueue(items, snapshot, text, queuedAt = Date.now()) {
  return [
    ...(items || []),
    {
      key: queueKey(snapshot?.conversationId),
      snapshot,
      text,
      queuedAt,
    },
  ]
}

/** 队头是否该发：空闲、无挂起、且属于当前会话。 */
export function peekFor(items, activeKey, { loading = false, suspended = false } = {}) {
  if (loading || suspended) return null
  const head = (items || [])[0]
  if (!head) return null
  return head.key === activeKey ? head : null
}

export function take(items, target) {
  const index = (items || []).indexOf(target)
  if (index < 0) return items || []
  const next = [...items]
  next.splice(index, 1)
  return next
}

export function removeAt(items, index) {
  const next = [...(items || [])]
  if (index >= 0 && index < next.length) next.splice(index, 1)
  return next
}

/** 撤销移除：在指定下标插回条目（越界时夹到末尾）。 */
export function insertAt(items, index, item) {
  const next = [...(items || [])]
  const at = Number.isInteger(index)
    ? Math.max(0, Math.min(index, next.length))
    : next.length
  next.splice(at, 0, item)
  return next
}

export function clear() {
  return []
}

export function dropConversation(items, key) {
  return (items || []).filter((item) => item.key !== key)
}

/** 新会话创建后把 'new' 队列迁到真实 id（快照里的 conversationId 一起改）。 */
export function rekey(items, from, to) {
  return (items || []).map((item) =>
    item.key === from
      ? {
          ...item,
          key: to,
          snapshot: { ...item.snapshot, conversationId: to },
        }
      : item,
  )
}
