/**
 * 会话列表筛选（全部 / 运行中 / 等待确认）纯逻辑。
 * 与搜索、置顶、工作区分组共存：筛选发生在会话树构建之前（保留命中项
 * 的祖先与后代，避免子会话脱离父树或父行消失）。
 */

export const SESSION_FILTERS = [
  { key: 'all', label: '全部' },
  { key: 'running', label: '运行中' },
  { key: 'waiting', label: '等待确认' },
]

/** 状态灯 → 是否命中筛选（waiting 含未读的已完成/失败）。 */
export function matchesSessionFilter(dot, filter) {
  if (!filter || filter === 'all') return true
  if (filter === 'running') return !!dot && dot.state === 'running'
  if (filter === 'waiting') {
    return (
      !!dot &&
      (dot.state === 'waiting' || dot.state === 'completed' || dot.state === 'failed')
    )
  }
  return true
}

/** 各筛选的命中数量（基于完整会话列表，不受当前筛选影响）。 */
export function sessionFilterCounts(sessions, dotFor) {
  const counts = { all: 0, running: 0, waiting: 0 }
  for (const session of sessions || []) {
    if (!session) continue
    counts.all += 1
    const dot = typeof dotFor === 'function' ? dotFor(session) : null
    if (matchesSessionFilter(dot, 'running')) counts.running += 1
    if (matchesSessionFilter(dot, 'waiting')) counts.waiting += 1
  }
  return counts
}

/**
 * 过滤会话树：保留命中会话 + 其祖先（维持树结构）+ 其后代（父命中时子会话仍可见）。
 * 无命中返回空数组。
 */
export function filterSessionTree(sessions, predicate) {
  const list = Array.isArray(sessions) ? sessions : []
  if (typeof predicate !== 'function') return list
  const byId = new Map()
  for (const s of list) if (s && s.id != null) byId.set(s.id, s)
  const matched = new Set()
  for (const s of list) {
    if (s && s.id != null && predicate(s)) matched.add(s.id)
  }
  if (!matched.size) return []
  const children = new Map()
  for (const s of list) {
    const parent = s?.parent_conversation_id
    if (parent == null || parent === s?.id || !byId.has(parent)) continue
    if (!children.has(parent)) children.set(parent, [])
    children.get(parent).push(s)
  }
  const keep = new Set(matched)
  for (const id of matched) {
    let cur = byId.get(id)
    const seen = new Set([id])
    while (cur && cur.parent_conversation_id != null && byId.has(cur.parent_conversation_id)) {
      const parentId = cur.parent_conversation_id
      if (seen.has(parentId)) break
      seen.add(parentId)
      keep.add(parentId)
      cur = byId.get(parentId)
    }
  }
  const visited = new Set()
  const stack = [...matched]
  while (stack.length) {
    const id = stack.pop()
    if (visited.has(id)) continue
    visited.add(id)
    keep.add(id)
    for (const child of children.get(id) || []) stack.push(child.id)
  }
  return list.filter((s) => s && keep.has(s.id))
}
