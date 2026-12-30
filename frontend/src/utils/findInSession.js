/**
 * 会话内查找（Ctrl+F）纯逻辑：文本节点匹配与命中循环。
 * DOM 高亮与滚动在 composables/useFindInSession.js（CSS Custom Highlight API）。
 */

/**
 * 在一组文本片段里找所有不重叠命中。
 * @param {string[]} texts 按 DOM 顺序的文本片段
 * @param {string} query 关键词
 * @returns {{nodeIndex:number,start:number,end:number}[]}
 */
export function collectTextMatches(texts, query, { caseSensitive = false, limit = 500 } = {}) {
  const needleRaw = String(query || '')
  if (!needleRaw) return []
  const needle = caseSensitive ? needleRaw : needleRaw.toLowerCase()
  const out = []
  const list = Array.isArray(texts) ? texts : []
  for (let nodeIndex = 0; nodeIndex < list.length; nodeIndex += 1) {
    const text = String(list[nodeIndex] || '')
    const hay = caseSensitive ? text : text.toLowerCase()
    let from = 0
    while (from <= hay.length - needle.length) {
      const idx = hay.indexOf(needle, from)
      if (idx < 0) break
      out.push({ nodeIndex, start: idx, end: idx + needle.length })
      if (out.length >= limit) return out
      from = idx + Math.max(1, needle.length)
    }
  }
  return out
}

/** 命中索引循环步进：delta=+1 下一个，-1 上一个。 */
export function moveMatchIndex(current, total, delta) {
  if (!total || total < 1) return -1
  const cur = Number.isFinite(current) && current >= 0 ? current : 0
  return (((cur + delta) % total) + total) % total
}

/** 展示用：第几个 / 共几个（无命中显示 0 / 0）。 */
export function formatMatchCounter(activeIndex, total) {
  if (!total) return '0 / 0'
  return `${Math.min(total, Math.max(1, activeIndex + 1))} / ${total}`
}
