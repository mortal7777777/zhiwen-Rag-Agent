/**
 * 轻量代码行语法着色（纯函数，无 DOM）：产出 `{ text, cls }` 分段，由模板逐段
 * 渲染（不拼 HTML / 不用 v-html，与 utils/jsonHighlight.js 同一方案）。
 * 用于「改动审查」diff 行的关键字/字符串/注释/数字着色；覆盖常见语言，未知语言回退纯文本。
 */
import { tokenizeJson } from './jsonHighlight.js'

const EXT_LANG = {
  py: 'python',
  js: 'js',
  mjs: 'js',
  cjs: 'js',
  jsx: 'js',
  ts: 'js',
  tsx: 'js',
  vue: 'js',
  json: 'json',
  css: 'css',
  scss: 'css',
  less: 'css',
  html: 'html',
  htm: 'html',
  xml: 'html',
  md: 'markdown',
  markdown: 'markdown',
  sh: 'shell',
  bash: 'shell',
  zsh: 'shell',
  ps1: 'shell',
  bat: 'shell',
  cmd: 'shell',
  sql: 'sql',
  yaml: 'yaml',
  yml: 'yaml',
  toml: 'yaml',
  ini: 'yaml',
  c: 'clike',
  h: 'clike',
  cc: 'clike',
  cpp: 'clike',
  hpp: 'clike',
  java: 'clike',
  go: 'clike',
  rs: 'clike',
  php: 'clike',
  rb: 'shell',
}

export function languageFromPath(pathOrLang) {
  const raw = String(pathOrLang || '').trim().toLowerCase()
  if (!raw) return 'text'
  if (raw.includes('/') || raw.includes('\\') || raw.includes('.')) {
    const name = raw.split(/[\\/]/).pop() || raw
    const ext = name.includes('.') ? name.slice(name.lastIndexOf('.') + 1) : ''
    return EXT_LANG[ext] || 'text'
  }
  return EXT_LANG[raw] || raw
}

/** 把 Markdown 围栏信息串（"python title=..." / "json"）归一成着色语言名。 */
export function normalizeLanguage(langOrPath) {
  const raw = String(langOrPath || '').trim().toLowerCase()
  if (!raw) return 'text'
  const head = raw.split(/\s+/)[0].replace(/^\{\.?|\}$/g, '')
  return languageFromPath(head)
}

const COMMON_KEYWORDS = new Set([
  'if', 'else', 'for', 'while', 'return', 'break', 'continue', 'switch',
  'case', 'default', 'class', 'new', 'try', 'catch', 'finally', 'throw',
  'async', 'await', 'import', 'from', 'export', 'as', 'in', 'of', 'this',
  'super', 'extends', 'implements', 'interface', 'type', 'enum', 'const',
  'let', 'var', 'function', 'def', 'lambda', 'yield', 'with', 'pass',
  'raise', 'del', 'global', 'nonlocal', 'assert', 'elif', 'not', 'and',
  'or', 'is', 'None', 'True', 'False', 'null', 'undefined', 'true', 'false',
  'nil', 'void', 'public', 'private', 'protected', 'static', 'final',
  'package', 'struct', 'impl', 'fn', 'pub', 'use', 'mod', 'match', 'select',
  'insert', 'update', 'delete', 'where', 'join', 'group', 'order', 'by',
  'limit', 'echo', 'fi', 'done', 'then', 'esac', 'do', 'function', 'local',
  'fi', 'until',
])

const LITERALS = new Set(['true', 'false', 'null', 'undefined', 'None', 'True', 'False', 'nil', 'NaN', 'Infinity'])

const COMMENT_MARKERS = {
  python: ['#'],
  shell: ['#'],
  yaml: ['#'],
  js: ['//', '/*'],
  clike: ['//', '/*'],
  css: ['/*'],
  sql: ['--', '/*'],
}

function isIdentStart(ch) {
  return /[A-Za-z_$]/.test(ch)
}

function isIdentChar(ch) {
  return /[A-Za-z0-9_$]/.test(ch)
}

function pushToken(out, text, cls) {
  if (!text) return
  const last = out[out.length - 1]
  if (last && last.cls === cls) last.text += text
  else out.push({ text, cls })
}

function highlightJsonLine(text) {
  return tokenizeJson(text).map((tok) => ({
    text: tok.text,
    cls: tok.cls === 'key' ? 'key' : tok.cls === 'string' ? 'str' : tok.cls === 'number' ? 'num' : tok.cls === 'literal' ? 'lit' : 'plain',
  }))
}

function highlightMarkdownLine(text) {
  const line = String(text ?? '')
  if (/^\s{0,3}#{1,6}\s/.test(line)) return [{ text: line, cls: 'kw' }]
  if (/^\s*([-*+]|\d+\.)\s/.test(line)) return [{ text: line, cls: 'plain' }]
  if (/^\s*```/.test(line)) return [{ text: line, cls: 'com' }]
  return [{ text: line, cls: 'plain' }]
}

function highlightHtmlLine(text) {
  const source = String(text ?? '')
  const out = []
  let i = 0
  let plain = ''
  const flushPlain = () => {
    if (plain) {
      pushToken(out, plain, 'plain')
      plain = ''
    }
  }
  while (i < source.length) {
    if (source.startsWith('<!--', i)) {
      flushPlain()
      pushToken(out, source.slice(i), 'com')
      break
    }
    const ch = source[i]
    if (ch === '<') {
      flushPlain()
      const close = source.indexOf('>', i)
      const end = close < 0 ? source.length : close + 1
      const tagText = source.slice(i, end)
      const match = tagText.match(/^(<\/?)([A-Za-z0-9:-]*)([\s\S]*)$/)
      if (match) {
        pushToken(out, match[1], 'plain')
        pushToken(out, match[2], 'tag')
        const attrs = match[3]
        // 属性名（含引号的属性值整体按字符串）
        const attrRe = /([A-Za-z_:@][\w:.-]*)(\s*=\s*)("[^"]*"|'[^']*')?/g
        let last = 0
        for (const m of attrs.matchAll(attrRe)) {
          if (m.index > last) pushToken(out, attrs.slice(last, m.index), 'plain')
          pushToken(out, m[1], 'attr')
          pushToken(out, m[2], 'plain')
          if (m[3]) pushToken(out, m[3], 'str')
          last = m.index + m[0].length
        }
        if (last < attrs.length) pushToken(out, attrs.slice(last), 'plain')
      } else {
        pushToken(out, tagText, 'tag')
      }
      i = end
      continue
    }
    plain += ch
    i += 1
  }
  flushPlain()
  return out
}

/** 把一行代码切成 [{ text, cls }]（cls: kw/str/num/com/fn/key/lit/tag/attr/plain）。 */
export function highlightLine(text, lang = 'text') {
  const source = String(text ?? '')
  if (!source) return []
  const language = normalizeLanguage(lang)
  if (language === 'json') return highlightJsonLine(source)
  if (language === 'markdown') return highlightMarkdownLine(source)
  if (language === 'html') return highlightHtmlLine(source)
  if (language === 'text') return [{ text: source, cls: 'plain' }]

  const comments = COMMENT_MARKERS[language] || []
  const out = []
  let i = 0
  while (i < source.length) {
    const rest = source.slice(i)
    const marker = comments.find((m) => rest.startsWith(m))
    if (marker) {
      // 行内块注释按整行剩余处理（轻量方案；不跨行状态）
      pushToken(out, rest, 'com')
      break
    }
    const ch = source[i]
    // 字符串（含转义；未闭合时到行尾）
    if (ch === '"' || ch === "'" || (ch === '`' && language === 'js')) {
      let j = i + 1
      while (j < source.length) {
        if (source[j] === '\\') {
          j += 2
          continue
        }
        if (source[j] === ch) {
          j += 1
          break
        }
        j += 1
      }
      pushToken(out, source.slice(i, Math.min(j, source.length)), 'str')
      i = Math.min(j, source.length)
      continue
    }
    // 数字
    const numMatch = rest.match(/^(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/)
    if (numMatch) {
      pushToken(out, numMatch[0], 'num')
      i += numMatch[0].length
      continue
    }
    // 标识符 / 关键字 / 函数名
    if (isIdentStart(ch)) {
      let j = i + 1
      while (j < source.length && isIdentChar(source[j])) j += 1
      const word = source.slice(i, j)
      let cls = 'plain'
      if (LITERALS.has(word)) cls = 'lit'
      else if (COMMON_KEYWORDS.has(word)) cls = 'kw'
      else if (source[j] === '(') cls = 'fn'
      pushToken(out, word, cls)
      i = j
      continue
    }
    pushToken(out, ch, 'plain')
    i += 1
  }
  return out.length ? out : [{ text: source, cls: 'plain' }]
}

export function escapeCodeHtml(text) {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

/** 把整段代码按行着色，返回 [{ no, text, tokens }]（去掉末尾单个换行产生的空行）。 */
export function highlightCodeLines(text, lang = 'text', startLine = 1) {
  const source = String(text ?? '').replace(/\r\n?/g, '\n')
  if (!source) return []
  const lines = source.split('\n')
  if (lines.length > 1 && lines[lines.length - 1] === '') lines.pop()
  const language = normalizeLanguage(lang)
  return lines.map((line, index) => ({
    no: startLine + index,
    text: line,
    tokens: highlightLine(line, language),
  }))
}

export function tokensToHtml(tokens) {
  return (tokens || [])
    .map((tok) =>
      tok.cls && tok.cls !== 'plain'
        ? `<span class="hl-${escapeCodeHtml(tok.cls)}">${escapeCodeHtml(tok.text)}</span>`
        : escapeCodeHtml(tok.text),
    )
    .join('')
}

/** 编译器风格代码块内部 HTML：每行带行号槽 + 语法着色 token（全部转义，可直接 v-html）。 */
export function highlightCodeHtml(text, lang = 'text', startLine = 1) {
  return highlightCodeLines(text, lang, startLine)
    .map(
      (line) =>
        '<span class="code-line" data-line="' + line.no + '">' +
        `<span class="code-line-text">${tokensToHtml(line.tokens)}</span>` +
        '</span>',
    )
    .join('')
}
