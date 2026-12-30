/**
 * 设置页搜索：跨 7+ 面板按区块（.settings-section）收集可搜索文本并打分。
 * 纯函数部分（normalize / findSettingsMatches / truncateSnippet）可在 Node 测试；
 * collectDomSections 仅在浏览器中从已渲染的 v-show 面板读取（不依赖 Vue）。
 */

export function normalizeSettingsText(text) {
  return String(text ?? '')
    .toLowerCase()
    .replace(/\s+/g, ' ')
    .trim()
}

/** 搜索片段：命中位置前后各取 radius 个字符（无命中取开头）。 */
export function truncateSnippet(text, query, radius = 26) {
  const flat = String(text ?? '').replace(/\s+/g, ' ').trim()
  const needle = normalizeSettingsText(query)
  if (!flat) return ''
  if (!needle) return flat.slice(0, radius * 2)
  const lower = flat.toLowerCase()
  const idx = lower.indexOf(needle)
  if (idx < 0) return flat.slice(0, radius * 2) + (flat.length > radius * 2 ? '…' : '')
  const start = Math.max(0, idx - radius)
  const end = Math.min(flat.length, idx + needle.length + radius)
  return (
    (start > 0 ? '…' : '') +
    flat.slice(start, end) +
    (end < flat.length ? '…' : '')
  )
}

function scoreRecord(record, needle) {
  const label = normalizeSettingsText(record.label)
  const text = normalizeSettingsText(record.text)
  let score = 0
  if (label.includes(needle)) {
    score = 100 - Math.min(label.indexOf(needle), 30)
  }
  if (text.includes(needle)) {
    score = Math.max(score, 40)
    const occurrences = text.split(needle).length - 1
    score += Math.min(occurrences, 5) * 2
  }
  return score
}

/**
 * 在收集到的区块列表里找匹配项（标签命中优先，其次正文命中；稳定按分数排序）。
 * sections: [{ id, pane, paneLabel, label, text, subtab }]
 * subtab = 区块所属子页签（data-subtab），调用方据此切到正确子页签再滚动定位。
 * 返回最多 limit 条，去掉 el 等 DOM 字段（由调用方按 id 反查）。
 */
export function findSettingsMatches(sections, query, { limit = 12 } = {}) {
  const needle = normalizeSettingsText(query)
  if (!needle) return []
  const scored = []
  for (const section of sections || []) {
    if (!section) continue
    const score = scoreRecord(section, needle)
    if (score <= 0) continue
    scored.push({ section, score })
  }
  scored.sort((a, b) => b.score - a.score)
  return scored.slice(0, limit).map(({ section }) => ({
    id: section.id,
    pane: section.pane,
    paneLabel: section.paneLabel || section.pane,
    label: section.label || section.paneLabel || section.pane,
    text: section.text || '',
    subtab: section.subtab || '',
  }))
}

/** 浏览器：从已渲染的设置内容根节点收集区块（含当前隐藏的 v-show 面板）。 */
export function collectDomSections(root, paneLabels = {}) {
  if (!root || typeof root.querySelectorAll !== 'function') return []
  const out = []
  const panes = root.querySelectorAll('[data-pane]')
  let seq = 0
  for (const paneEl of panes) {
    const pane = paneEl.getAttribute('data-pane') || ''
    const paneLabel = paneLabels[pane] || pane
    const headTitle = paneEl.querySelector('.pane-title')
    const headSub = paneEl.querySelector('.pane-sub')
    const head = paneEl.querySelector('.pane-head')
    if (headTitle || headSub) {
      out.push({
        id: `${pane}:head:${seq++}`,
        pane,
        paneLabel,
        label: (headTitle?.textContent || paneLabel).trim(),
        text: (headSub?.textContent || '').trim(),
        el: head || paneEl,
      })
    }
    for (const sec of paneEl.querySelectorAll('.settings-section')) {
      const labelEl =
        sec.querySelector('.settings-label') ||
        sec.querySelector('.section-head') ||
        sec.querySelector('.pane-title')
      const label = (labelEl?.textContent || '').trim() || paneLabel
      const text = (sec.textContent || '').replace(/\s+/g, ' ').trim()
      out.push({
        id: `${pane}:sec:${seq++}`,
        pane,
        paneLabel,
        label,
        text,
        subtab: sec.getAttribute('data-subtab') || '',
        el: sec,
      })
    }
  }
  return out
}
