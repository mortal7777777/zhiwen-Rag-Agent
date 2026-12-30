/**
 * 会话列表排序选项（B3·会话管理）纯逻辑。
 *
 * 排序与置顶、工作区分组、筛选 chips 共存：
 * - updated：按根会话的最后更新时间分时间桶（原有行为）；
 * - attention：把「等待确认 / 运行中」的会话家族提到最前（置顶组仍最优先，
 *   工作区分组时在每个工作区内同样先放等待/运行中的家族）。
 */

export const SESSION_SORT_KEY = 'rag_session_sort'

export const SESSION_SORT_OPTIONS = [
  { key: 'updated', label: '最近更新' },
  { key: 'attention', label: '等待/运行优先' },
]

export function normalizeSessionSort(value) {
  return value === 'attention' ? 'attention' : 'updated'
}

export function readSessionSort(storage = globalThis.localStorage) {
  try {
    return normalizeSessionSort(storage?.getItem(SESSION_SORT_KEY))
  } catch {
    return 'updated'
  }
}

export function writeSessionSort(value, storage = globalThis.localStorage) {
  const next = normalizeSessionSort(value)
  try {
    storage?.setItem(SESSION_SORT_KEY, next)
  } catch {
    // 忽略存储不可用
  }
  return next
}

/** 状态灯优先级：等待确认（0）< 运行中（1）< 其它（2）。 */
export function attentionRank(dot) {
  if (!dot) return 2
  if (dot.state === 'waiting') return 0
  if (dot.state === 'running') return 1
  return 2
}

/** 家族（根 + 后代）里最紧急的状态灯优先级。 */
export function familyAttentionRank(members, dotFor) {
  let best = 2
  for (const member of members || []) {
    if (!member) continue
    const dot = typeof dotFor === 'function' ? dotFor(member) : member
    const rank = attentionRank(dot)
    if (rank < best) best = rank
    if (best === 0) break
  }
  return best
}

/**
 * 把家族分为「等待/运行中」(urgent) 与其余 (rest)。
 * urgent 按 等待(0) → 运行中(1) 再按时间倒序（latestTime 越大越前）；
 * rest 保持原顺序。mode !== 'attention' 时不拆分。
 *
 * @param {Array} families
 * @param {{mode?: string, getMembers?: (f:any)=>any[], dotFor?: (s:any)=>any, latestTime?: (f:any)=>number}} options
 */
export function splitUrgentFamilies(families, options = {}) {
  const list = Array.isArray(families) ? families : []
  const mode = normalizeSessionSort(options.mode)
  if (mode !== 'attention') return { urgent: [], rest: list.slice() }
  const getMembers = options.getMembers || ((family) => family?.members || [])
  const dotFor = options.dotFor || ((session) => session)
  const latestTime = options.latestTime || (() => 0)
  const urgent = []
  const rest = []
  for (const family of list) {
    const rank = familyAttentionRank(getMembers(family), dotFor)
    if (rank < 2) urgent.push({ family, rank })
    else rest.push(family)
  }
  urgent.sort(
    (a, b) =>
      a.rank - b.rank ||
      (latestTime(b.family) || 0) - (latestTime(a.family) || 0),
  )
  return { urgent: urgent.map((item) => item.family), rest }
}
