/**
 * 输入框历史（空输入框按 ↑ 调出上一条发送过的内容）纯逻辑 + localStorage 持久化。
 * 最多保留 50 条、去重（最新置顶），坏数据静默忽略。
 */

export const INPUT_HISTORY_KEY = 'rag_input_history'
export const INPUT_HISTORY_LIMIT = 50
const MAX_ITEM_CHARS = 4000

export function sanitizeHistory(list, limit = INPUT_HISTORY_LIMIT) {
  if (!Array.isArray(list)) return []
  const out = []
  const seen = new Set()
  for (const raw of list) {
    if (typeof raw !== 'string') continue
    const text = raw.trim()
    if (!text || text.length > MAX_ITEM_CHARS) continue
    if (seen.has(text)) continue
    seen.add(text)
    out.push(text)
    if (out.length >= limit) break
  }
  return out
}

export function loadHistory(storage = globalThis.localStorage) {
  try {
    const raw = storage?.getItem?.(INPUT_HISTORY_KEY)
    if (!raw) return []
    return sanitizeHistory(JSON.parse(raw))
  } catch {
    return []
  }
}

export function saveHistory(list, storage = globalThis.localStorage) {
  try {
    storage?.setItem?.(INPUT_HISTORY_KEY, JSON.stringify(sanitizeHistory(list)))
    return true
  } catch {
    return false
  }
}

/** 记录一次发送：最新置顶、去重、截断到上限。 */
export function rememberSent(list, text, limit = INPUT_HISTORY_LIMIT) {
  const trimmed = String(text || '').trim().slice(0, MAX_ITEM_CHARS)
  if (!trimmed) return sanitizeHistory(list, limit)
  const rest = sanitizeHistory(list, limit).filter((item) => item !== trimmed)
  return [trimmed, ...rest].slice(0, limit)
}

/**
 * 方向键步进。cursor=-1 表示"正在编辑草稿"；上/下遍历历史并最终回到草稿。
 * @returns {{cursor:number, text:string}}
 */
export function stepHistory(list, cursor, direction, draft = '') {
  const items = Array.isArray(list) ? list : []
  if (!items.length) return { cursor: -1, text: draft }
  if (direction === 'older') {
    const next = Math.min(items.length - 1, cursor < 0 ? 0 : cursor + 1)
    return { cursor: next, text: items[next] }
  }
  if (cursor <= 0) return { cursor: -1, text: draft }
  return { cursor: cursor - 1, text: items[cursor - 1] }
}
