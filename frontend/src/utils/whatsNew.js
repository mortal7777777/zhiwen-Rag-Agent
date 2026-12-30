/**
 * 更新后 What's New（C1）纯逻辑：解析打包的 CHANGELOG.md 最新条目 + 已读版本记忆。
 *
 * CHANGELOG 约定 Keep a Changelog：`## [x.y.z] — YYYY-MM-DD` 为版本段，
 * 取第一个版本段到下一个 `## [` 之间的正文作为本次更新内容。
 */

export const WHATS_NEW_SEEN_KEY = 'rag_whats_new_seen'
export const GITHUB_REPO = 'mortal7777777/zhiwen-Rag-Agent'
export const GITHUB_ISSUES_URL = `https://github.com/${GITHUB_REPO}/issues`
export const CHANGELOG_URL = `https://github.com/${GITHUB_REPO}/blob/main/CHANGELOG.md`

/** 把 CHANGELOG markdown 拆成版本条目（版本号 + 标题 + 正文）。 */
export function parseChangelogEntries(markdown) {
  const text = String(markdown || '')
  const heading = /^##\s+\[([^\]]+)\]([^\n]*)$/gm
  const matches = [...text.matchAll(heading)]
  return matches
    .map((match, index) => {
      const start = match.index + match[0].length
      const end = index + 1 < matches.length ? matches[index + 1].index : text.length
      return {
        version: String(match[1] || '').trim(),
        title: match[0].replace(/^##\s+/, '').trim(),
        body: text.slice(start, end).trim(),
      }
    })
    .filter((entry) => entry.version && entry.body)
}

export function latestChangelogEntry(markdown) {
  return parseChangelogEntries(markdown)[0] || null
}

/** 版本号归一化：去掉前导 v / 空白（桌面 app.getVersion 与 CHANGELOG 写法统一）。 */
export function normalizeVersion(value) {
  return String(value || '')
    .trim()
    .replace(/^v/i, '')
    .trim()
}

/** 按实际运行版本找 CHANGELOG 对应条目（找不到返回 null）。 */
export function findChangelogEntry(markdown, version) {
  const current = normalizeVersion(version)
  if (!current) return null
  return (
    parseChangelogEntries(markdown).find(
      (entry) => normalizeVersion(entry.version) === current,
    ) || null
  )
}

/**
 * 按实际版本解析 What's New 条目：
 * 1. 优先精确匹配实际版本（桌面 0.3.x / 服务器 1.0.0 各取各的）；
 * 2. 无对应条目时回退最新条目正文，但标题版本号使用实际版本（绝不冒充 1.0.0）。
 */
export function resolveWhatsNewEntry(markdown, version) {
  const current = normalizeVersion(version)
  if (!current) return null
  const exact = findChangelogEntry(markdown, current)
  if (exact) return { ...exact, version: current }
  const latest = latestChangelogEntry(markdown)
  if (!latest) return null
  return { ...latest, version: current }
}

export function readWhatsNewSeen(storage = globalThis.localStorage) {
  try {
    return normalizeVersion(storage?.getItem(WHATS_NEW_SEEN_KEY) || '')
  } catch {
    return ''
  }
}

/** 已读版本 ≠ 当前版本 → 更新后首次启动需要展示 What's New。 */
export function shouldShowWhatsNew(version, storage = globalThis.localStorage) {
  const current = normalizeVersion(version)
  if (!current) return false
  return readWhatsNewSeen(storage) !== current
}

export function markWhatsNewSeen(version, storage = globalThis.localStorage) {
  const current = normalizeVersion(version)
  if (!current) return
  try {
    storage?.setItem(WHATS_NEW_SEEN_KEY, current)
  } catch {
    // 存储不可用时忽略（仅影响下次是否再次提示）
  }
}
