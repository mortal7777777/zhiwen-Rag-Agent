/**
 * DOCX 标题识别（纯函数，Node 可直接测试）。
 *
 * docx-preview 把所有段落都渲染成 <p>，不输出 h1~h6：标题信息在 class 里
 * （styleId 经 escapeClassName 小写化：Heading1 → docx_heading1、标题 1 →
 * docx_标题-1、中文版常见纯数字 styleId → docx_1）。纯数字 styleId 依赖中文
 * Word 习惯，可能是正文样式：调用方传入字号与正文中位字号时再复核
 * （字号 ≥ 正文中位数 × 1.15 才算标题）。没套标题样式的文档由
 * fallbackChapterLevel() 用"第X章/节…"式短段落兜底。
 */

const TAG_RE = /^H([1-6])$/
const EXPLICIT_CLASS_RE = /^docx_(?:heading[-\s]?|标题[-\s]?)([1-6])$/
const NUMERIC_CLASS_RE = /^docx_([1-6])$/
const CHAPTER_RE = /^第[一二三四五六七八九十百千0-9]+[章节篇卷部回]/
const NUMERIC_MIN_RATIO = 1.15

/** 纯数字 styleId（docx_1…docx_6）→ 1~6；不是这类 class 返回 0。 */
export function numericHeadingLevel(classList = []) {
  for (const cls of classList || []) {
    const m = NUMERIC_CLASS_RE.exec(cls)
    if (m) return Number(m[1])
  }
  return 0
}

/**
 * 语义标签（h1~h6）、显式标题 class、纯数字 styleId → 1~6；无法判定返回 0。
 * 纯数字 styleId 需同时传 fontSize 与 medianFontSize 才做字号复核；
 * 两者任一缺失时保持旧行为（直接当标题），避免无布局信息时目录全空。
 */
export function headingLevelOf({
  tagName = '',
  classList = [],
  fontSize = 0,
  medianFontSize = 0,
} = {}) {
  const byTag = TAG_RE.exec(String(tagName || '').toUpperCase())
  if (byTag) return Number(byTag[1])
  for (const cls of classList || []) {
    const explicit = EXPLICIT_CLASS_RE.exec(cls)
    if (explicit) return Number(explicit[1])
  }
  const numeric = numericHeadingLevel(classList)
  if (!numeric) return 0
  if (!fontSize || !medianFontSize) return numeric
  return fontSize >= medianFontSize * NUMERIC_MIN_RATIO ? numeric : 0
}

/** 没套标题样式的文档：短段落且以"第X章/节/篇/卷/部/回"开头 → 一级标题。 */
export function fallbackChapterLevel(text) {
  const value = String(text || '').trim()
  return value && value.length <= 60 && CHAPTER_RE.test(value) ? 1 : 0
}
