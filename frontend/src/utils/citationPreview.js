/**
 * 引用角标 [n] 的来源定位与悬浮预览文案（C2·知识库差异化）。
 * 纯函数：无 DOM / 无 Vue，供 MarkdownContent、useChatViewer 与 Node 单测共用。
 */

/** 按引用编号定位来源（兼容旧数据无 index 时按第 n 条兜底）。 */
export function locateCitationSource(sources, no) {
  const list = Array.isArray(sources) ? sources : []
  const n = Number(no)
  if (!list.length || !Number.isFinite(n) || n < 1) return null
  let position = list.findIndex((src) => Number(src?.index) === n)
  const anyIndexed = list.some((src) => Number.isFinite(Number(src?.index)))
  if (position < 0 && !anyIndexed && n <= list.length) position = n - 1
  if (position < 0 || !list[position]) return null
  return { source: list[position], position, indexed: anyIndexed }
}

export function findCitationSource(sources, no) {
  return locateCitationSource(sources, no)?.source || null
}

function pageRangeText(source) {
  const pages = Array.isArray(source?.pages)
    ? source.pages.map(Number).filter(Number.isFinite)
    : []
  if (pages.length === 1) return `第 ${pages[0]} 页`
  if (pages.length > 1) {
    return `第 ${Math.min(...pages)}–${Math.max(...pages)} 页`
  }
  if (source?.page != null && Number.isFinite(Number(source.page))) {
    return `第 ${Number(source.page)} 页`
  }
  return ''
}

/** 把来源对象整理成角标悬浮卡内容（标题 / 页码 / 片段 / 链接）。 */
export function buildCitationPreview(source, fallbackIndex = null) {
  if (!source || typeof source !== 'object') return null
  const isWeb = source.type === 'web'
  const title = String(
    source.source || source.title || source.url || source.relative_path || '未知来源',
  )
  let snippet = ''
  if (Array.isArray(source.highlight) && source.highlight.length) {
    snippet = source.highlight.filter(Boolean).join(' … ')
  } else if (source.content) {
    snippet = String(source.content)
  } else if (source.snippet) {
    snippet = String(source.snippet)
  }
  snippet = snippet.replace(/\s+/g, ' ').trim()
  if (snippet.length > 180) snippet = `${snippet.slice(0, 180)}…`
  const index = Number.isFinite(Number(source.index))
    ? Number(source.index)
    : fallbackIndex
  return {
    index,
    kind: isWeb ? 'web' : 'knowledge',
    kindLabel: isWeb ? '联网' : '知识库',
    title,
    pageText: isWeb ? '' : pageRangeText(source),
    snippet,
    url: isWeb ? String(source.url || '') : '',
  }
}
