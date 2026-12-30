/**
 * OpenSearch highlight 片段解析。
 *
 * 后端 highlight 用 [[hl]]…[[/hl]] 标记（不是 HTML），这里只切段，
 * 由 Vue 模板渲染 <mark>；不生成 HTML 字符串，避免 v-html 注入面。
 *
 * content_seg 是 jieba 分词后用空格拼起来的索引字段，高亮片段里
 * 中文词之间会带空格（如「检索 增强 生成」）；展示时只折叠 CJK
 * 字符之间的空格，英文单词之间的空格保留。
 */

const HL_OPEN = '[[hl]]'
const HL_CLOSE = '[[/hl]]'
const CJK_SPACE_RE = /([㐀-鿿豈-﫿])[ \t]+(?=[㐀-鿿豈-﫿])/gu

/** 只删除 CJK 字符之间的空格，不动英文/数字之间的空格。 */
export function collapseCjkSpaces(text) {
  return String(text || '').replace(CJK_SPACE_RE, '$1')
}

/** 把一段 highlight 片段切成 [{text, hit}]，hit=true 表示命中词。 */
export function parseHighlight(fragment) {
  const text = collapseCjkSpaces(fragment)
  const segments = []
  let cursor = 0
  while (cursor < text.length) {
    const open = text.indexOf(HL_OPEN, cursor)
    if (open < 0) {
      segments.push({ text: text.slice(cursor), hit: false })
      break
    }
    if (open > cursor) {
      segments.push({ text: text.slice(cursor, open), hit: false })
    }
    const close = text.indexOf(HL_CLOSE, open + HL_OPEN.length)
    if (close < 0) {
      segments.push({ text: text.slice(open + HL_OPEN.length), hit: true })
      break
    }
    segments.push({ text: text.slice(open + HL_OPEN.length, close), hit: true })
    cursor = close + HL_CLOSE.length
  }
  return segments.filter((seg) => seg.text.length > 0)
}

/** 去掉标记，返回纯文本片段（先删标记再折叠，标记两侧的空格也能处理）。 */
export function plainHighlight(fragment) {
  const text = String(fragment || '')
    .split(HL_OPEN)
    .join('')
    .split(HL_CLOSE)
    .join('')
  return collapseCjkSpaces(text)
}

/** 多段片段合并成一行纯文本（用于不支持 <mark> 的场景）。 */
export function highlightSnippet(fragments) {
  return (fragments || []).map(plainHighlight).filter(Boolean).join(' … ')
}
