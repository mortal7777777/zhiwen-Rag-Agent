'use strict'

/**
 * 本机文件链接的路径解析与分类（主进程/单测共用，不依赖 Electron）。
 *
 * 安全边界：
 * - 只允许 projectRoot 内的真实路径（realpath 之后校验，防符号链接逃逸）；
 * - 拒绝 UNC / 设备路径、空值、超长、NUL；
 * - baseDir（会话工作区）必须存在且也在 projectRoot 内；
 * - 敏感文件只允许“在文件夹中显示”，不允许读取预览。
 */

const fs = require('fs')
const path = require('path')
const { fileURLToPath } = require('url')

const MAX_PATH_LEN = 4096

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

const MIME = {
  '.md': 'text/markdown; charset=utf-8',
  '.markdown': 'text/markdown; charset=utf-8',
  '.mdx': 'text/markdown; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.log': 'text/plain; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.jsonl': 'application/json; charset=utf-8',
  '.csv': 'text/csv; charset=utf-8',
  '.tsv': 'text/tab-separated-values; charset=utf-8',
  '.html': 'text/plain; charset=utf-8',
  '.htm': 'text/plain; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
  '.bmp': 'image/bmp',
  '.ico': 'image/x-icon',
  '.svg': 'image/svg+xml',
  '.pdf': 'application/pdf',
  '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  '.epub': 'application/epub+zip',
}

const SENSITIVE_NAMES = new Set([
  'credentials',
  'credentials.json',
  'id_rsa',
  'id_dsa',
  'id_ecdsa',
  'id_ed25519',
])

const SENSITIVE_EXTS = new Set(['.pem', '.key', '.pfx', '.p12', '.jks', '.keystore'])

const SENSITIVE_DIRS = new Set(['.git', '.ssh', '.aws'])

function fail(message) {
  throw new Error(message)
}

function extOf(filePath) {
  return path.extname(String(filePath || '')).toLowerCase()
}

function classifyFile(filePath) {
  const ext = extOf(filePath)
  if (MARKDOWN_EXTS.has(ext)) return 'markdown'
  if (PDF_EXTS.has(ext)) return 'pdf'
  if (DOCX_EXTS.has(ext)) return 'docx'
  if (EPUB_EXTS.has(ext)) return 'epub'
  if (IMAGE_EXTS.has(ext)) return 'image'
  if (TEXT_EXTS.has(ext)) return 'text'
  return 'binary'
}

function mimeForPath(filePath) {
  return MIME[extOf(filePath)] || 'application/octet-stream'
}

function maxBytesForKind(kind) {
  if (kind === 'text' || kind === 'markdown') return 2 * 1024 * 1024
  if (kind === 'image') return 20 * 1024 * 1024
  if (kind === 'pdf' || kind === 'docx' || kind === 'epub') return 80 * 1024 * 1024
  return 0
}

function isSensitive(filePath) {
  const resolved = path.resolve(String(filePath || ''))
  const lower = resolved.toLowerCase()
  const parts = lower.split(/[\\/]+/).filter(Boolean)
  if (parts.some((part) => SENSITIVE_DIRS.has(part))) return true
  const name = path.basename(lower)
  if (name === '.env' || name.startsWith('.env.')) return true
  if (SENSITIVE_NAMES.has(name)) return true
  if (SENSITIVE_EXTS.has(path.extname(name))) return true
  return false
}

function isInside(root, target) {
  const rel = path.relative(root, target)
  return rel === '' || (rel !== '..' && !rel.startsWith('..' + path.sep) && !path.isAbsolute(rel))
}

function normalizeRawPath(raw) {
  let value = String(raw || '').trim()
  if (!value) fail('文件路径不能为空')
  if (value.length > MAX_PATH_LEN) fail('文件路径过长')
  if (value.includes('\0')) fail('文件路径包含非法字符')
  if (/^<.*>$/.test(value)) value = value.slice(1, -1).trim()
  if (/^file:\/\//i.test(value)) {
    try {
      value = fileURLToPath(value)
    } catch {
      fail('文件 URL 无法解析')
    }
  }
  if (/^\\\\[?.]\\/.test(value)) fail('不支持设备路径')
  if (/^\\\\/.test(value)) fail('不支持网络共享路径')
  return value
}

function realDirectory(raw, label) {
  const value = String(raw || '').trim()
  if (!value) fail(`${label}未配置`)
  if (!path.isAbsolute(value)) fail(`${label}必须是绝对路径`)
  let real
  try {
    real = fs.realpathSync(value)
  } catch {
    fail(`${label}不存在或不可访问`)
  }
  const stat = fs.statSync(real)
  if (!stat.isDirectory()) fail(`${label}不是目录`)
  return real
}

// 正文常写缩写路径（`api_auth.py`、`agent/nodes/tools.py`、`backend/app/x.py:12-20`）：
// 直接拼工作区根不存在时，按路径段后缀在工作区内唯一匹配。跳过依赖/构建/运行数据目录，
// 避免同名噪声与慢扫描。
const SEARCH_SKIP_DIRS = new Set([
  '.git', '.svn', '.hg', '.venv', 'venv', 'node_modules', '__pycache__',
  '.pytest_cache', '.mypy_cache', '.ruff_cache', '.tox', '.cache',
  'site-packages', '.mcp-servers', 'dist', 'build', 'release', 'backend-core',
  'target', '.next', '.nuxt', 'coverage', '.agent_trash',
  'benchmarks', 'scratch', 'ocr_cache',
])
const SEARCH_MAX_ENTRIES = 20000
const SEARCH_MAX_DEPTH = 14
const LINE_SUFFIX_RE = /(?::\d+(?:-\d+)?|#L\d+(?:-L\d+)?)$/

function stripLineSuffix(value) {
  const stripped = String(value || '').replace(LINE_SUFFIX_RE, '')
  return stripped || value
}

function suffixMatches(base, value) {
  const needle = String(value || '')
    .replace(/\\/g, '/')
    .replace(/^\.\//, '')
    .replace(/\/+$/, '')
    .toLowerCase()
  if (!needle || needle.startsWith('/')) return []
  const segments = needle.split('/')
  if (segments.some((part) => !part || part === '.' || part === '..')) return []
  const matches = []
  const stack = [{ dir: base, rel: '', depth: 0 }]
  let visited = 0
  while (stack.length) {
    const { dir, rel, depth } = stack.pop()
    let entries
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true })
    } catch {
      continue
    }
    for (const entry of entries) {
      if (entry.isSymbolicLink()) continue
      visited += 1
      if (visited > SEARCH_MAX_ENTRIES) return matches
      const relPath = rel ? `${rel}/${entry.name}` : entry.name
      if (entry.isDirectory()) {
        if (depth >= SEARCH_MAX_DEPTH) continue
        if (SEARCH_SKIP_DIRS.has(entry.name.toLowerCase())) continue
        stack.push({ dir: path.join(dir, entry.name), rel: relPath, depth: depth + 1 })
        continue
      }
      if (!entry.isFile()) continue
      const lower = relPath.toLowerCase()
      if (lower === needle || lower.endsWith(`/${needle}`)) matches.push(relPath)
    }
  }
  return matches
}

function findSuffixMatch(base, value) {
  const matches = suffixMatches(base, value)
  if (!matches.length) return ''
  const depthOf = (item) => item.split('/').length
  matches.sort((a, b) => depthOf(a) - depthOf(b) || a.length - b.length || a.localeCompare(b))
  const shallowest = depthOf(matches[0])
  const tied = matches.filter((item) => depthOf(item) === shallowest)
  if (tied.length > 1) {
    const sample = tied.slice(0, 3).join('、')
    fail(`匹配到多个同名文件（${sample}${tied.length > 3 ? ' 等' : ''}），请写相对工作区根的完整路径`)
  }
  return matches[0]
}

function tryRealpath(filePath) {
  try {
    return fs.realpathSync(filePath)
  } catch {
    return ''
  }
}

// 依次尝试：按原值解析 → 去掉 `:行号` 后解析 → 工作区内后缀唯一匹配。
function resolveRealTarget(base, value) {
  const direct = path.isAbsolute(value) ? path.resolve(value) : path.resolve(base, value)
  let real = tryRealpath(direct)
  if (real) return real
  const stripped = stripLineSuffix(value)
  if (stripped !== value) {
    const candidate = path.isAbsolute(stripped) ? path.resolve(stripped) : path.resolve(base, stripped)
    real = tryRealpath(candidate)
    if (real) return real
  }
  if (path.isAbsolute(stripped)) return ''
  const relative = findSuffixMatch(base, stripped)
  if (!relative) return ''
  return tryRealpath(path.join(base, relative))
}

/**
 * 把链接里的路径解析为 projectRoot 内的真实路径。
 * @param {string} raw 链接或正文中的路径
 * @param {{baseDir?: string, projectRoot?: string}} options
 * @returns {{absPath: string, stat: fs.Stats, kind: string, ext: string, name: string}}
 */
function resolveLocalTarget(raw, options = {}) {
  const root = realDirectory(options.projectRoot, '项目根目录')
  const value = normalizeRawPath(raw)

  let base = root
  const rawBase = String(options.baseDir || '').trim()
  if (rawBase) {
    base = realDirectory(rawBase, '会话工作区')
    if (!isInside(root, base)) fail('会话工作区不在项目根目录内')
  }

  const real = resolveRealTarget(base, value)
  if (!real) fail('文件不存在或不可访问')
  if (!isInside(root, real)) fail('文件不在项目根目录内')
  const stat = fs.statSync(real)
  return {
    absPath: real,
    stat,
    kind: classifyFile(real),
    ext: extOf(real),
    name: path.basename(real),
  }
}

/**
 * 把路径解析为指定工作区内的真实路径（不要求工作区位于 projectRoot 内）。
 * 供设置里用户选定的工作区（可在仓库外）做打开/定位/预览；严格限制在工作区内。
 */
function resolveWorkspaceTarget(raw, options = {}) {
  const workspaceText = String(options.workspace || '').trim()
  if (!workspaceText) fail('工作区未配置')
  const workspaceRaw = normalizeRawPath(workspaceText)
  const ws = realDirectory(workspaceRaw, '工作区')
  const value = normalizeRawPath(raw)
  const real = resolveRealTarget(ws, value)
  if (!real) fail('文件不存在或不可访问')
  if (!isInside(ws, real)) fail('文件不在工作区内')
  const stat = fs.statSync(real)
  return {
    absPath: real,
    stat,
    kind: classifyFile(real),
    ext: extOf(real),
    name: path.basename(real),
    workspace: ws,
  }
}

module.exports = {
  MAX_PATH_LEN,
  classifyFile,
  mimeForPath,
  maxBytesForKind,
  isSensitive,
  resolveLocalTarget,
  resolveWorkspaceTarget,
  extOf,
}
