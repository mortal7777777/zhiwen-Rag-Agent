/**
 * 把正文里的 [n] 引用标记转成可点击角标。
 *
 * 必须在 Markdown 解析之前做，否则角标会被当成普通文本转义；但也不能
 * 对代码段做替换，否则 `arr[1]`、代码示例里的 [0] 会被改写成可见的
 * <sup> 文本。这里按围栏代码块 / 行内代码切段，只处理普通正文。
 */
// 引用编号跨轮持续递增（2026-12-04 起不再每轮从 1 重排），编号可能到四位；
// 与后端 finalize.citation_indices 的 {1,4} 保持一致。
const CITE_RE = /(?<!\\)\[(\d{1,4})\](?!\()/g
// 模型偶尔把引用写成 LaTeX 转义形式：\[1]、\[1\]（实测 CLI 长文会话出现过
// 整段引用全部带反斜杠，Web 端渲染成纯文本、无法点击）。先归一化回 [n]，
// 代码段由 mapProse 保护，不会改到 `arr[1]` 或公式。
const ESCAPED_CITE_PAIR_RE = /\\\[(\d{1,4})\\\]/g
const ESCAPED_CITE_HALF_RE = /\\\[(\d{1,4})\]/g
// 模型偶尔用全角方括号写引用：［1］（实测 2026-12-04 会话 668 整篇如此）。
// 与后端 finalize.citation_indices 同一口径，否则正文角标与来源卡片都失效。
const ANYWIDTH_CITE_RE = /[［[](\d{1,4})[］\]]/g
const CODE_SPLIT_RE = /(```[\s\S]*?```|`[^`\n]*`)/g
// marked 18 把单个 ~ 也当删除线：40~60 会渲染成 40<del>60</del>。
// 只转义孤立波浪号，保留 GFM 的 ~~删除线~~。
const SINGLE_TILDE_RE = /(?<!~)(?<!\\)~(?![~])/g

function mapProse(text, fn) {
  return String(text || '')
    .split(CODE_SPLIT_RE)
    .map((part, index) => {
      // split 带捕获组：奇数下标是代码段，原样保留
      if (index % 2 === 1) return part
      return fn(part)
    })
    .join('')
}

function normalizeCitationMarkers(part) {
  return part
    .replace(ESCAPED_CITE_PAIR_RE, '[$1]')
    .replace(ESCAPED_CITE_HALF_RE, '[$1]')
    .replace(ANYWIDTH_CITE_RE, '[$1]')
}

function renderCitations(part) {
  return normalizeCitationMarkers(part).replace(
    CITE_RE,
    '<sup class="cite" data-cite="$1">[$1]</sup>',
  )
}

export function injectCitations(text) {
  return mapProse(text, renderCitations)
}

/** Markdown 源码预处理：引用角标 + 孤立波浪号转义（代码段不动）。 */
export function prepareMarkdownSource(text) {
  return mapProse(text, (part) =>
    renderCitations(part).replace(SINGLE_TILDE_RE, '\\~'),
  )
}
