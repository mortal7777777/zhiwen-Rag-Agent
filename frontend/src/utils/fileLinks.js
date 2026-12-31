/**
 * 正文文件引用识别（纯函数，无 DOM / IPC）：
 * - Markdown 链接 href、行内代码、纯文本中的路径 → 本地文件路径；
 * - 只做保守识别，宁可少识别，不把 URL / 版本号 / 普通文本误变成文件链接。
 */

const MARKDOWN_EXTS = new Set(['.md', '.markdown', '.mdx'])
const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.ico', '.svg'])
const PDF_EXTS = new Set(['.pdf'])
const DOCX_EXTS = new Set(['.docx'])
const EPUB_EXTS = new Set(['.epub'])
const TEXT_EXTS = new Set([
  '.txt', '.log', '.ini', '.conf', '.cfg', '.yaml', '.yml', '.toml',
  '.json', '.jsonl', '.xml', '.csv', '.tsv', '.sql',
  '.py', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.vue',
  '.css', '.scss', '.less', '.html', '.htm', '.sh', '.bash',
  '.bat', '.cmd', '.ps1', '.java', '.c', '.cc', '.cpp', '.h', '.hpp',
  '.go', '.rs', '.rb', '.php', '.lua', '.r', '.tex',
])

// 纯文本路径段尽量保守：
// - Windows 绝对路径允许空格（盘符边界足够明确）；
// - 普通相对路径（含 ./ ../）不含空格，避免把“见 desktop/foo.exe”前面的自然语言吞进来；
// - 带空格的相对路径请使用 Markdown 链接或行内代码。
const WINDOWS_PATH_RE =
  /[A-Za-z]:[\\/](?:[^<>:"|?*\r\n]+[\\/])*[^<>:"|?*\r\n]+\.[A-Za-z0-9]{1,8}/g
const RELATIVE_PATH_RE =
  /[^<>:"|?*\r\n\\/\s]+[\\/](?:[^<>:"|?*\r\n\\/\s]+[\\/])*[^<>:"|?*\r\n\\/\s]+\.[A-Za-z0-9]{1,8}/g
const URL_SPLIT_RE = /(\b(?:https?|ftp):\/\/[^\s<>"']+)/gi
// 行内代码里的 `path/to/file.py:12` / `:12-20` / `#L12-L20`（审查模式常带行号），
// 后面允许跟一段说明（如 `api/settings.py:419 /settings/import`）。
const LINE_SUFFIX_RE = /^(.*?)(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)(?=$|[\s,，;；、)）])/

function hasFileExtension(value) {
  // 扩展名至少包含一个字母：避免把 0.3.4 这类版本号当成 .4 文件。
  return /\.[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]{0,7}$/.test(String(value || '').trim())
}

function extname(value) {
  const clean = String(value || '').split(/[?#]/, 1)[0]
  const name = clean.split(/[\\/]/).pop() || ''
  const index = name.lastIndexOf('.')
  return index >= 0 ? name.slice(index).toLowerCase() : ''
}

export function fileKind(pathOrExt) {
  const ext = String(pathOrExt || '').startsWith('.') && !/[\\/]/.test(pathOrExt)
    ? String(pathOrExt).toLowerCase()
    : extname(pathOrExt)
  if (MARKDOWN_EXTS.has(ext)) return 'markdown'
  if (PDF_EXTS.has(ext)) return 'pdf'
  if (DOCX_EXTS.has(ext)) return 'docx'
  if (EPUB_EXTS.has(ext)) return 'epub'
  if (IMAGE_EXTS.has(ext)) return 'image'
  if (TEXT_EXTS.has(ext)) return 'text'
  return 'binary'
}

export function isPreviewable(kind) {
  return ['markdown', 'text', 'image', 'pdf', 'docx', 'epub'].includes(kind)
}

export function fileNameFromPath(value) {
  const text = String(value || '')
  return text.split(/[\\/]/).filter(Boolean).pop() || text
}

function stripLineSuffix(value) {
  const match = LINE_SUFFIX_RE.exec(value)
  if (!match) return value
  const base = match[1].trim()
  return hasFileExtension(base) ? base : value
}

export function normalizeFileHref(href) {
  let value = String(href || '').trim()
  if (!value) return ''
  if (value.startsWith('<') && value.endsWith('>')) value = value.slice(1, -1).trim()
  if (/^file:\/\//i.test(value)) {
    try {
      const url = new URL(value)
      if (url.host && url.host !== 'localhost') return ''
      value = decodeURIComponent(url.pathname)
      if (/^\/[A-Za-z]:\//.test(value)) value = value.slice(1)
      value = value.replace(/\//g, '\\')
    } catch {
      return ''
    }
  } else if (/%[0-9A-Fa-f]{2}/.test(value)) {
    // Markdown 链接常把空格编码成 %20；只对明确含百分号转义的 href 解码。
    try {
      value = decodeURIComponent(value)
    } catch {
      // 保留原值，让主进程给出路径错误
    }
  }
  return stripLineSuffix(value)
}

/** 是否为本地文件 href（Markdown 链接 / 行内代码）。 */
export function isLocalFileHref(href) {
  const value = normalizeFileHref(href)
  if (!value) return false
  if (/[*?]/.test(value)) return false // 通配符（如 check_*.mjs）不是可打开的本地文件
  const isWindowsDrive = /^[A-Za-z]:[\\/]/.test(value)
  if (!isWindowsDrive && /^[A-Za-z][A-Za-z0-9+.-]*:/.test(value)) return false // http/mailto/javascript/data...
  if (value.startsWith('#') || value.startsWith('//')) return false
  if (value.startsWith('\\\\')) return false
  if (!hasFileExtension(value)) return false
  // 带分隔符、盘符或 ./ ../ 的路径；单独的 foo.exe 也允许作为显式链接目标。
  return true
}

/**
 * 把一段纯文本切成 [{ text }] / [{ path }] 片段，供 DOM 包装成文件链接。
 * URL 段整体保留，不做识别。
 */
export function splitPlainFilePaths(text) {
  const source = String(text || '')
  if (!source) return [{ text: '' }]
  const result = []
  const parts = source.split(URL_SPLIT_RE)
  const combined = new RegExp(
    `${WINDOWS_PATH_RE.source}|${RELATIVE_PATH_RE.source}`,
    'g',
  )
  for (let index = 0; index < parts.length; index += 1) {
    const part = parts[index]
    if (index % 2 === 1) {
      if (part) result.push({ text: part })
      continue
    }
    let last = 0
    for (const match of part.matchAll(combined)) {
      const start = match.index ?? 0
      const value = match[0]
      if (!value) continue
      if (start > last) result.push({ text: part.slice(last, start) })
      result.push({ path: value })
      last = start + value.length
    }
    if (last < part.length) result.push({ text: part.slice(last) })
  }
  return result.length ? result : [{ text: source }]
}
