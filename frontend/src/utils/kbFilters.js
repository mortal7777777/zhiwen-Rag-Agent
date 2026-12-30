/**
 * 知识库文档列表的本地筛选与分面（纯函数，无 Vue / 无 IO，供视图与 Node 单测共用）。
 *
 * 口径：
 * - 关键词按空白分词，所有词都需命中（名称/路径/分类/人工标签/AI 标签/简介/备注）；
 * - 分类精确匹配；UNCATEGORIZED 表示筛出"未分类"；
 * - 标签多选为 AND（文档需同时拥有全部所选标签，人工 ∪ AI 标签都算）；
 * - 分面计数忽略自身维度（分类计数按关键词+标签算，标签计数按关键词+分类算）。
 */

export const UNCATEGORIZED = '__uncategorized__'

/** 逗号串（含中文逗号/换行）→ 去重标签数组 */
export function parseTagList(raw) {
  const out = []
  for (const piece of String(raw || '').split(/[,，\n]/)) {
    const tag = piece.trim()
    if (tag && !out.includes(tag)) out.push(tag)
  }
  return out
}

/** 人工标签（列表行优先，其次元数据缓存） */
export function documentTags(doc, meta) {
  return parseTagList(doc?.tags || meta?.tags || '')
}

/** AI 生成的标签 */
export function documentAiTags(doc, meta) {
  return parseTagList(doc?.auto_tags || meta?.auto_tags || '')
}

/** 可筛选标签 = 人工标签 ∪ AI 标签（去重） */
export function documentFilterTags(doc, meta) {
  return [...new Set([...documentTags(doc, meta), ...documentAiTags(doc, meta)])]
}

/** 一句话简介：AI 描述优先，其次人工备注 */
export function documentDescription(doc, meta) {
  return String(doc?.description || meta?.description || meta?.notes || '').trim()
}

function categoryOf(doc, meta) {
  return String(doc?.category || meta?.category || '').trim()
}

/** ��键词检索用的文本（已转小写） */
export function documentSearchText(doc, meta) {
  return [
    doc?.name,
    doc?.relative_path,
    doc?.category,
    meta?.category,
    doc?.tags,
    meta?.tags,
    doc?.auto_tags,
    meta?.auto_tags,
    doc?.description,
    meta?.description,
    meta?.notes,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase()
}

export function keywordTokens(keyword) {
  return String(keyword || '').trim().toLowerCase().split(/\s+/).filter(Boolean)
}

export function matchesKeyword(doc, meta, tokens) {
  if (!tokens.length) return true
  const haystack = documentSearchText(doc, meta)
  return tokens.every((token) => haystack.includes(token))
}

export function matchesCategory(doc, meta, category) {
  if (!category) return true
  const value = categoryOf(doc, meta)
  if (category === UNCATEGORIZED) return !value
  return value === category
}

export function matchesTags(doc, meta, tags) {
  if (!tags || !tags.length) return true
  const own = documentFilterTags(doc, meta)
  return tags.every((tag) => own.includes(tag))
}

/** 组合筛选：关键词 ∧ 分类 ∧ 标签 */
export function filterDocuments(docs, { keyword = '', category = '', tags = [], metas = {} } = {}) {
  const tokens = keywordTokens(keyword)
  const selectedTags = Array.isArray(tags) ? tags : [tags]
  return (docs || []).filter((doc) => {
    const meta = metas?.[doc.relative_path] || {}
    return (
      matchesKeyword(doc, meta, tokens) &&
      matchesCategory(doc, meta, category) &&
      matchesTags(doc, meta, selectedTags)
    )
  })
}

/**
 * 分面：分类（含未分类）与标签的选项及计数。
 * categories 计数按「关键词 + 标签」计算；tags 计数按「关键词 + 分类」计算。
 * 标签选项只取当前「关键词 + 分类」结果里的标签（人工 ∪ AI），
 * 不列出与当前结果无关的全库标签；AI 标签带 ai 标记供界面区分。
 * 当前已选中的分类/标签即使计数为 0 也保留在选项里（便于取消选择）。
 */
export function buildFacets(
  docs,
  { keyword = '', category = '', tags = [], metas = {} } = {},
) {
  const tokens = keywordTokens(keyword)
  const selectedTags = Array.isArray(tags) ? tags : [tags]
  const list = docs || []
  const metaOf = (doc) => metas?.[doc.relative_path] || {}

  const categoryCounts = new Map()
  for (const doc of list) {
    const meta = metaOf(doc)
    if (!matchesKeyword(doc, meta, tokens) || !matchesTags(doc, meta, selectedTags)) continue
    const value = categoryOf(doc, meta) || UNCATEGORIZED
    categoryCounts.set(value, (categoryCounts.get(value) || 0) + 1)
  }
  if (category && !categoryCounts.has(category)) categoryCounts.set(category, 0)
  const categories = [...categoryCounts.entries()]
    .map(([value, count]) => ({
      value,
      label: value === UNCATEGORIZED ? '未分类' : value,
      count,
    }))
    .sort((a, b) => {
      if (a.value === UNCATEGORIZED) return 1
      if (b.value === UNCATEGORIZED) return -1
      return b.count - a.count || a.label.localeCompare(b.label, 'zh')
    })

  // 候选集 = 关键词 + 分类命中的文档（忽略标签筛选本身）
  const candidates = list.filter((doc) => {
    const meta = metaOf(doc)
    return matchesKeyword(doc, meta, tokens) && matchesCategory(doc, meta, category)
  })
  const manualInCandidates = new Set()
  const globalManual = new Set()
  for (const doc of list) {
    for (const tag of documentTags(doc, metaOf(doc))) globalManual.add(tag)
  }
  const tagCounts = new Map()
  for (const doc of candidates) {
    const meta = metaOf(doc)
    for (const tag of documentTags(doc, meta)) manualInCandidates.add(tag)
    for (const tag of documentFilterTags(doc, meta)) {
      tagCounts.set(tag, (tagCounts.get(tag) || 0) + 1)
    }
  }
  const tagValues = new Set([...tagCounts.keys(), ...selectedTags])
  const tagFacets = [...tagValues]
    .map((value) => {
      const count = tagCounts.get(value) || 0
      // AI 标记：计数内只有 AI 来源的标签；0 计数的已选标签按全库人工标签判定
      const ai = count > 0 ? !manualInCandidates.has(value) : !globalManual.has(value)
      return { value, count, ai }
    })
    .sort((a, b) => b.count - a.count || a.value.localeCompare(b.value, 'zh'))

  return { categories, tags: tagFacets }
}

/** 全库分类计数（标签/分类管理用，不受当前筛选影响） */
export function collectCategoryStats(docs, metas = {}) {
  const counts = new Map()
  for (const doc of docs || []) {
    const value = categoryOf(doc, metas?.[doc.relative_path] || '') || UNCATEGORIZED
    counts.set(value, (counts.get(value) || 0) + 1)
  }
  return [...counts.entries()]
    .map(([value, count]) => ({
      value,
      label: value === UNCATEGORIZED ? '未分类' : value,
      count,
    }))
    .sort((a, b) => {
      if (a.value === UNCATEGORIZED) return 1
      if (b.value === UNCATEGORIZED) return -1
      return b.count - a.count || a.label.localeCompare(b.label, 'zh')
    })
}

/** 全库人工标签计数（标签管理 / 批量标签建议用） */
export function collectTagStats(docs, metas = {}) {
  const counts = new Map()
  for (const doc of docs || []) {
    for (const tag of documentTags(doc, metas?.[doc.relative_path] || {})) {
      counts.set(tag, (counts.get(tag) || 0) + 1)
    }
  }
  return [...counts.entries()]
    .map(([value, count]) => ({ value, count }))
    .sort((a, b) => b.count - a.count || a.value.localeCompare(b.value, 'zh'))
}
