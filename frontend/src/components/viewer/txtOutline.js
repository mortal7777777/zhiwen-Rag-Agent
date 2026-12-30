// 纯文本 / Markdown 的章节识别（纯函数，不依赖 DOM）。
// Node 单测：frontend/scripts/check_reader_outline.mjs（npm run check）。
//
// 识别策略（按优先级）：
// 1. Markdown：ATX 标题（# ~ ######）；
// 2. 显式章节标记：第X章/节/回、第X部/篇/卷、Chapter N、序言/附录等；
// 3. 独立数字行（"1"、"2"…各占一行且前后空行，全文 >= 5 个不同数字）——
//    与神对话1 这类以数字分章的纯文本；
// 4. 中文数字顿号标题（"一、xxx"，全文 >= 3 条，不以句读结尾）——
//    与神对话3；
// 5. 阿拉伯数字顿号标题（"1、xxx"，全文 >= 5 条，排除 "7.1" 式小节号）——
//    梦与意识投射。
// 目录页不入节：连续 >= 3 行的目录清单（允许空行间隔，含"第X章"或多列条目）
// 整段忽略；网页连载页眉（"连载｜第一章-1《…》"，扬升书）与整行重复 >= 5 次
// 的版式行也不建节。没有任何章节标记时按 MAX_PLAIN_LINES 行分段，
// diagnostics 如实报告，UI 据此提示"未检测到章节标记"，不伪造目录。

export const MAX_PLAIN_LINES = 120

const MD_HEADING = /^ {0,3}(#{1,6})(?:[ \t]+(.+?))?[ \t]*#*[ \t]*$/
const MD_SETEXT = /^ {0,3}(=+|-+)[ \t]*$/
const MD_FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})(.*)$/
const MD_FENCE_CLOSE = /^ {0,3}(`{3,}|~{3,})[ \t]*$/

function mdFenceOpen(line) {
  const m = MD_FENCE_OPEN.exec(line)
  if (!m) return null
  const marker = m[1]
  if (marker[0] === '`' && m[2].includes('`')) return null
  return { char: marker[0], len: marker.length }
}

function mdFenceClose(line, fence) {
  const m = MD_FENCE_CLOSE.exec(line)
  return Boolean(m && m[1][0] === fence.char && m[1].length >= fence.len)
}

// YAML frontmatter（文件首行 --- 到下一个 ---/...）：块内不作为标题扫描
function mdFrontmatterEnd(lines) {
  if (!lines.length || lines[0].trim() !== '---') return -1
  for (let i = 1; i < lines.length; i++) {
    const t = lines[i].trim()
    if (t === '---' || t === '...') return i
  }
  return -1
}

// 纯文书的章节标题：第X章/节/回、序言/附录等独立成行（允许冒号后缀如"第一章：xxx"）
const TXT_HEADING =
  /^\s*(第[一二三四五六七八九十百千万零〇0-9]+[章节篇卷部回][:：\s][^。！？；，]{0,24}|第[一二三四五六七八九十百千万零〇0-9]+[章节篇卷部回]|序章|序言|前言|引言|绪论|后记|结语|目录|附录[^。！？；，]{0,20}|Chapter\s+\d+.*|CHAPTER\s+\d+.*)\s*$/

// 章节标记："第X章/节/篇/卷/回/部"
const CHAP_MARK_RE = /第[一二三四五六七八九十百千万零〇0-9]+[章节篇卷部回]/g
const PART_MARK_RE = /^第\s*[一二三四五六七八九十百千万零〇0-9]+\s*[部卷篇]/

// 章尾/章首导航词（网页转书籍的常见标记）
const NAV_TITLES = new Set([
  '上一章', '下一章', '本章', '目录', '返回目录', '章节列表', '回到目录', '更多',
])

// 导航式行：含导航词（防"目录 下一章"、"**第X章完***"、"（第二卷结束）"式
// 章尾标记）：这类行在书里是页眉/页脚元素而非章节标题，一律不建节
const NAV_LINE_RE = /(目录|上一章|下一章|本章完|返回目录|章节列表)/
const MARKED_END_RE =
  /^[*#_~\s]*第[^。！？]*章?完[*#_~\s]*$|^[*#_~]{2,}|[（(]?第[一二三四五六七八九十百千万〇0-9]+[卷篇章部][^）)\n]{0,8}[（(]?(完|结束)[）)]?$/
const ENDMARK_LIMIT = 18

// 代码围栏：整行只有 ```/~~~（可带语言标记）。书里的"~~~ 第九章完 ~~~"
// 是装饰性章尾，不能被当成围栏开关——否则其后全文的标题都不再识别。
const FENCE_RE = /^\s*(`{3,}|~{3,})\s*[\w.+#-]*\s*$/

// 独立数字行 / 数字顿号 / 中文数字顿号
const DIGIT_ONLY_RE = /^(\d{1,3})$/
const ARABIC_HEAD_RE = /^(\d{1,3})[、.．]\s*([^\d\s].*)$/
const CN_NUM_HEAD_RE = /^([一二三四五六七八九十百]+)[、.．]\s*(\S.*)$/

// 句读结尾 / 标题长度上限（标题里带句子标点的多为正文）
const SENTENCE_TAIL_RE = /[。；，、：:]$/
const TITLE_MAX = 40
// 目录条目的页码后缀："第一章 引言... 13" / "第一章 引言····13"
const PAGE_SUFFIX_RE = /\s*[.．·…—–-]{2,}\s*\d{1,4}\s*$/

// 网页连载页眉：扬升书样本的 "连载｜第一章-2《扬升书》"、
// "《扬升书》连载2｜第一章-1"、"独家连载｜…"、"《扬升书》17 | 第六章…"
const WEB_HEADER_RE =
  /连载\s*[｜|]|[｜|]\s*第\s*[一二三四五六七八九十百千0-9]+\s*[章节篇卷部回]|^《[^》]{1,40}》\s*(?:连载\s*\d*|\d+)?\s*[｜|]/

function navKey(text) {
  return String(text || '').replace(/[：:·.—–]+/g, '').trim()
}

// 目录清单行：短行、含章节标记或导航词（章尾按钮/目录条目）。
// 目录条目可能含逗号/问号（"第二章：A，以及B 第十九章：C"），不以句读结尾过滤。
function isTocListingLine(trimmed) {
  if (!trimmed || trimmed.length > 52) return false
  // 以句读结尾的是正文句子（"第二章正文。"），哪怕含章节标记也不进目录段
  if (SENTENCE_TAIL_RE.test(trimmed)) return false
  const compact = navKey(trimmed)
  if (NAV_TITLES.has(compact)) return true
  // 章尾标记（"第八章完""~~~ 第九章完 ~~~"）是收尾元素，不是目录条目：
  // 把它算进目录段会把紧邻的真实章节标题一起误伤
  if (trimmed.length <= ENDMARK_LIMIT && MARKED_END_RE.test(trimmed)) return false
  if (trimmed.length <= 14 && NAV_LINE_RE.test(trimmed)) return false
  if ((trimmed.match(CHAP_MARK_RE) || []).length >= 1) return true
  return false
}

function isWebHeaderLine(trimmed) {
  return WEB_HEADER_RE.test(trimmed)
}

function cleanTitle(text) {
  return String(text || '').replace(PAGE_SUFFIX_RE, '').trim()
}

function headingLevelOf(title) {
  if (PART_MARK_RE.test(title)) return 1
  if (/^第\s*[一二三四五六七八九十百千万零〇0-9]+\s*[章节回]/.test(title)) return 2
  return 1
}

// 带句读的长行是正文：短句尾（"第三章结束。"）与括号插入语（"第五章（稍停。）…"）
// 明确排除；"第九章 …健康。意识的诞生。"（书名号内的句号在标题中间）保留。
function looksLikeProseLine(trimmed) {
  if (SENTENCE_TAIL_RE.test(trimmed)) return true
  if (trimmed.includes('。') && (trimmed.length < 14 || /[（(]/.test(trimmed))) return true
  return false
}

// 软标记行：数字/中文数字/阿拉伯数字编号的短标题候选。它们既可能是章节，
// 也可能是目录副本或正文列表——连续成段（>=3，允许空行间隔）时判为列表。
function softFamilyOf(t) {
  if (!t) return ''
  if (DIGIT_ONLY_RE.test(t)) return Number(t) >= 1 ? 'digit' : ''
  if (looksLikeProseLine(t) || t.length > TITLE_MAX) return ''
  if (CN_NUM_HEAD_RE.test(t)) return 'chinese'
  if (ARABIC_HEAD_RE.test(t)) return 'numbered'
  return ''
}

// 预扫描：
// 1) 连续 >= 3 行的目录/导航清单行（空行与编号条目不打断，目录条目常隔行
//    排版且与"第X部"混排）→ 整段不建节（书本 TOC 乱入的主因）；
// 2) 同族编号条目的连续段（>=3）→ 目录副本/正文列表，不建节；
// 3) 网页连载页眉 → 行级忽略；
// 4) 统计短行文本出现次数：封面书名/栏目名重复出现多为版式而非章节标题。
function prescan(lines, markdown) {
  const bad = new Set()
  const softBad = new Set()
  const headerLines = new Set()
  const textCount = new Map()
  if (markdown) return { bad, softBad, headerLines, textCount }
  let run = []
  const flush = () => {
    if (run.length >= 3) {
      const hasChap = run.some((i) => (lines[i].match(CHAP_MARK_RE) || []).length >= 1)
      const hasNav = run.some((i) => NAV_TITLES.has(navKey(lines[i])))
      if (hasChap || hasNav) run.forEach((i) => bad.add(i))
    }
    run = []
  }
  const softRuns = { digit: [], chinese: [], numbered: [] }
  const softFlush = (family) => {
    const list = softRuns[family]
    if (list.length >= 3) list.forEach((i) => softBad.add(i))
    softRuns[family] = []
  }
  const flushSoftExcept = (family) => {
    for (const key of Object.keys(softRuns)) {
      if (key !== family) softFlush(key)
    }
  }
  lines.forEach((line, i) => {
    const t = line.trim()
    if (!t) return // 空行不打断目录连续段，也不结束 run
    const tocLine = isTocListingLine(t)
    const family = softFamilyOf(t)
    if (tocLine) run.push(i)
    else if (!family) flush()
    if (family) {
      flushSoftExcept(family)
      softRuns[family].push(i)
    } else if (!tocLine && !isWebHeaderLine(t)) {
      // 正文行结束编号段；目录行/页眉行不打断（目录与编号条目常混排）
      flushSoftExcept('')
    }
    if (isWebHeaderLine(t)) headerLines.add(i)
    if (t.length <= 24) textCount.set(t, (textCount.get(t) || 0) + 1)
  })
  flush()
  for (const key of Object.keys(softRuns)) softFlush(key)
  return { bad, softBad, headerLines, textCount }
}

// 数字/中文数字编号是否足够多、足够规律，可以当作章节标记（避免把正文列表当章节）
function detectModes(lines, markdown, pre) {
  const modes = { digit: false, chinese: false, numbered: false }
  if (markdown) return modes
  const digitValues = new Set()
  let chinese = 0
  let numbered = 0
  lines.forEach((line, i) => {
    if (pre.bad.has(i) || pre.softBad.has(i) || pre.headerLines.has(i)) return
    const t = line.trim()
    if (!t) return
    if ((pre.textCount.get(t) || 0) >= 5) return
    let m = DIGIT_ONLY_RE.exec(t)
    if (m) {
      const v = Number(m[1])
      if (v >= 1) digitValues.add(v)
      return
    }
    if (looksLikeProseLine(t)) return
    m = CN_NUM_HEAD_RE.exec(t)
    if (m && t.length <= TITLE_MAX) {
      chinese += 1
      return
    }
    m = ARABIC_HEAD_RE.exec(t)
    if (m && t.length <= TITLE_MAX) numbered += 1
  })
  modes.digit = digitValues.size >= 5
  modes.chinese = chinese >= 3
  modes.numbered = numbered >= 5
  return modes
}

function chapterKind(title, level) {
  return level === 1 && PART_MARK_RE.test(title) ? 'part' : 'chapter'
}

function textHeadingAt(i, line, lines, pre, modes) {
  const trimmed = line.trim()
  if (!trimmed) return null
  if (pre.headerLines.has(i) || pre.bad.has(i) || pre.softBad.has(i)) return null
  // 整行重复 >= 5 次：版式行（书名/栏目名/网页页眉），不建节
  if ((pre.textCount.get(trimmed) || 0) >= 5) return null

  const chapMarks = (trimmed.match(CHAP_MARK_RE) || []).length
  const isNavLine =
    NAV_TITLES.has(trimmed) ||
    (trimmed.length <= 14 && NAV_LINE_RE.test(trimmed)) ||
    (trimmed.length <= ENDMARK_LIMIT && MARKED_END_RE.test(trimmed))
  if (isNavLine) return null

  // 独立数字行 = 章节（前面与后面都是空行/文件边界，排除正文里孤立的数字）
  if (modes.digit) {
    const m = DIGIT_ONLY_RE.exec(trimmed)
    if (m && (i === 0 || !lines[i - 1].trim()) && (i === lines.length - 1 || !lines[i + 1].trim())) {
      return { level: 2, title: `第 ${Number(m[1])} 章`, line, kind: 'digit' }
    }
  }

  // 显式章节式标题（第X章：… / 绪论 / 附录…）；一行内 >= 2 个章节标记
  // （书的目录常一列排两个标题）不是章节标题
  if (chapMarks < 2 && trimmed.length <= 60 && TXT_HEADING.test(line)) {
    const title = cleanTitle(trimmed)
    if (title) {
      const level = headingLevelOf(title)
      return { level, title, line, kind: chapterKind(title, level) }
    }
  }

  // 行首"第X章 + 空格/冒号"是最强标题信号：允许标题里带句号
  // （"第九章 自然的恩宠，创造的架构，以及你身心的健康。意识的诞生。"），
  // 但排除括号插入语（"第五章（稍停。）…"）这类正文
  if (
    chapMarks === 1 &&
    /^第[一二三四五六七八九十百千万零〇0-9]+[章节篇卷部回][\s:：]/.test(trimmed) &&
    trimmed.length <= 60 &&
    !/[（(]/.test(trimmed) &&
    !/(结束|已近尾声|完)$/.test(trimmed)
  ) {
    const title = cleanTitle(trimmed)
    const level = headingLevelOf(title)
    return { level, title, line, kind: chapterKind(title, level) }
  }

  // 无冒号式章节标题（"第一章赤裸的真里"）：只限总长，排除正文行。
  // 必须从行首开始——"你在本书第一部所说的…"这类正文引用不是标题。
  if (
    chapMarks === 1 &&
    /^第[一二三四五六七八九十百千万零〇0-9]+[章节篇卷部回]/.test(trimmed) &&
    trimmed.length <= TITLE_MAX &&
    !looksLikeProseLine(trimmed)
  ) {
    const title = cleanTitle(trimmed)
    const level = headingLevelOf(title)
    return { level, title, line, kind: chapterKind(title, level) }
  }

  // 中文数字顿号标题（"一、你教的，正是你必须学的"）
  if (modes.chinese && !looksLikeProseLine(trimmed) && trimmed.length <= TITLE_MAX) {
    const m = CN_NUM_HEAD_RE.exec(trimmed)
    if (m) {
      const title = cleanTitle(trimmed)
      return { level: 2, title, line, kind: 'chinese' }
    }
  }

  // 阿拉伯数字顿号标题（"1、梦、创造性与无意识"）；"7.1 小节" 不算（后接数字）
  if (modes.numbered && !looksLikeProseLine(trimmed) && trimmed.length <= TITLE_MAX) {
    const m = ARABIC_HEAD_RE.exec(trimmed)
    if (m) {
      const title = cleanTitle(trimmed)
      return { level: 2, title, line, kind: 'numbered' }
    }
  }

  return null
}

/**
 * 解析正文为章节。
 * @param {string} content 原始文本
 * @param {boolean} markdown 是否 Markdown（标题走 # 语法）
 * @returns {{sections: Array<{id:string,title:string,level:number,source:string}>, diagnostics: object}}
 */
export function buildTxtOutline(content, markdown = false) {
  const lines = String(content || '').split('\n')
  const pre = prescan(lines, markdown)
  const modes = detectModes(lines, markdown, pre)
  const sections = []
  const markerKinds = { part: 0, chapter: 0, digit: 0, chinese: 0, numbered: 0, markdown: 0 }
  let headingCount = 0
  let fallbackSegments = 0
  let inFence = false
  let mdFence = null
  let frontmatterEnd = markdown ? mdFrontmatterEnd(lines) : -1
  let current = null

  const startSection = (heading) => {
    current = { heading, body: [] }
    sections.push(current)
  }

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    let heading = null
    if (markdown) {
      if (mdFence) {
        if (mdFenceClose(line, mdFence)) mdFence = null
      } else {
        const fence = mdFenceOpen(line)
        if (fence) {
          mdFence = fence
        } else if (i > frontmatterEnd) {
          const m = MD_HEADING.exec(line)
          if (m) {
            const title = String(m[2] || '').trim()
            if (title) heading = { level: m[1].length, title, line, kind: 'markdown' }
          } else if (
            line.trim() &&
            i + 1 < lines.length &&
            MD_SETEXT.test(lines[i + 1]) &&
            !MD_SETEXT.test(line) &&
            !/^ {0,3}([*+-]|\d+[.)])[ \t]/.test(line)
          ) {
            const underline = lines[i + 1]
            const level = underline.trim().startsWith('=') ? 1 : 2
            heading = {
              level,
              title: line.trim(),
              line: `${line}\n${underline}`,
              kind: 'markdown',
            }
            i += 1
          }
        }
      }
    } else {
      if (FENCE_RE.test(line)) inFence = !inFence
      if (!inFence) heading = textHeadingAt(i, line, lines, pre, modes)
    }
    if (heading) {
      headingCount += 1
      markerKinds[heading.kind] = (markerKinds[heading.kind] || 0) + 1
      startSection(heading)
      continue
    }
    if (!current) startSection(null)
    // 纯文本无标题节行数超限：开新节（"第 N 段"占位，避免巨型 pre 无法定位）。
    // 分段节本身也要继续按上限切分，否则 120 行之后会退化成单个巨型节。
    if (
      !markdown &&
      (!current.heading || current.heading.kind === 'segment') &&
      current.body.length >= MAX_PLAIN_LINES
    ) {
      fallbackSegments += 1
      startSection({ level: 1, title: `第 ${sections.length} 段`, line: '', kind: 'segment' })
    }
    current.body.push(line)
  }

  // 只有"部/卷/篇"存在时才保留章级缩进；否则章提升为一级（目录不出现无故缩进）。
  // Markdown 的 #/##/### 层级是作者显式声明的，只按文档中最浅标题归一到 1 级，
  // 避免从 ## 开始的文档目录整列缩进一格。
  const hasPart = sections.some((s) => s.heading?.kind === 'part')
  if (!markdown && !hasPart) {
    for (const sec of sections) {
      if (sec.heading && sec.heading.level > 1) sec.heading.level = 1
    }
  } else if (markdown) {
    const levels = sections
      .filter((s) => s.heading?.kind === 'markdown')
      .map((s) => s.heading.level)
    const minLevel = levels.length ? Math.min(...levels) : 1
    for (const sec of sections) {
      if (sec.heading?.kind === 'markdown') {
        sec.heading.level = sec.heading.level - minLevel + 1
      }
    }
  }

  return {
    sections: sections.map((s, idx) => ({
      id: `sec-${idx}`,
      title: s.heading?.title || '正文',
      level: s.heading?.level || 1,
      kind: s.heading?.kind || '',
      source: (s.heading?.line ? s.heading.line + '\n' : '') + s.body.join('\n'),
    })),
    diagnostics: {
      markdown: Boolean(markdown),
      headingCount,
      segmented: !markdown && headingCount === 0,
      segmentLines: MAX_PLAIN_LINES,
      fallbackSegments,
      tocListingLines: pre.bad.size,
      headerLines: pre.headerLines.size,
      markerKinds,
      modes,
    },
  }
}

// 目录项：无标题节（"正文""第 N 段"）不是章节。只折叠**相邻**同名标题
// （重复检测的产物）；不同部/卷里同名的"第一章"要保留——目录页副本已由
// prescan 的 bad 集合排除，不再需要全局按标题去重。
export function tocFromSections(sections, { markdown = false } = {}) {
  const toc = []
  let prevTitle = ''
  for (const s of sections || []) {
    if (!s) continue
    if (markdown) {
      // Markdown 只收显式标题节；前言/正文块（无标题节）不进目录
      if (s.kind !== 'markdown') continue
    } else {
      if (s.title === '正文' || /^第 ?\d+ ?段$/.test(s.title)) continue
      // 相邻同名只折叠纯文本重复检测的产物；Markdown 允许同名标题
      if (s.title === prevTitle) continue
    }
    prevTitle = s.title
    toc.push({ id: s.id, label: s.title, indent: Math.max(0, (s.level || 1) - 1) })
  }
  return toc
}

// 工具栏提示：区分"文件没有章节标记"与"解析失败"，不伪造目录。
export function outlineHint(diagnostics) {
  if (!diagnostics || diagnostics.markdown || diagnostics.code) return ''
  if (!diagnostics.headingCount) {
    const extra = diagnostics.headerLines ? `；已忽略 ${diagnostics.headerLines} 处网页页眉` : ''
    return `未检测到章节标记，按每 ${diagnostics.segmentLines} 行分段${extra}`
  }
  return ''
}
