/**
 * 阅读器 TXT 章节解析守门（2026-11-25）。
 *
 * 纯 Node：直接调用 src/components/viewer/txtOutline.js 与 epubHref.js，
 * 用小型合成 fixtures 回归真实样本（data/ 里的书）暴露的形态：
 *   - 与神对话1：独立数字行 1..N 分章；
 *   - 与神对话3：中文数字顿号标题（正文列表以句读结尾，不得误判）；
 *   - 梦与意识投射：第X部 + "1、标题" 两级结构；
 *   - 扬升书：网页连载页眉噪声，应如实报告"未检测到章节标记"；
 *   - 个人实相：目录页条目带页码后缀，不得复刻进目录；
 *   - 时空之外：第X章 正常基线；
 *   - 与神对话2：无任何标记 → 按长度分段。
 * 期望值按"节数/首尾标题/诊断字段"断言，防止启发式回退。
 */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import {
  buildTxtOutline,
  outlineHint,
  tocFromSections,
} from '../src/components/viewer/txtOutline.js'
import {
  epubHrefKey,
  resolveSpineHref,
  splitEpubHref,
} from '../src/components/viewer/epubHref.js'
import {
  fallbackChapterLevel,
  headingLevelOf,
  numericHeadingLevel,
} from '../src/components/viewer/docxOutline.js'

const FIXTURES = fileURLToPath(new URL('./fixtures/reader-outline/', import.meta.url))

let failures = 0
function check(name, cond, extra = '') {
  if (cond) {
    console.log(`  ok   ${name}`)
  } else {
    failures += 1
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

function fixture(name) {
  return readFileSync(FIXTURES + name, 'utf8')
}

function outline(name, markdown = false) {
  return buildTxtOutline(fixture(name), markdown)
}

// ---- 1. 独立数字行分章（与神对话1）----
{
  const o = outline('digit-chapters.txt')
  const labels = tocFromSections(o.sections).map((t) => t.label)
  check('digit: 识别 6 章', o.diagnostics.headingCount === 6, `got ${o.diagnostics.headingCount}`)
  check('digit: 章节标题为“第 N 章”', labels[0] === '第 1 章' && labels[5] === '第 6 章', labels.join('|'))
  check('digit: 目录 6 项且不缩进', labels.length === 6 && tocFromSections(o.sections).every((t) => t.indent === 0))
  check('digit: 分段模式关闭', o.diagnostics.segmented === false)
  check('digit: markerKinds.digit=6', o.diagnostics.markerKinds.digit === 6)
}

// ---- 2. 中文数字顿号标题（与神对话3）----
{
  const o = outline('cn-chapters.txt')
  const labels = tocFromSections(o.sections).map((t) => t.label)
  check('chinese: 识别 5 章', o.diagnostics.headingCount === 5, `got ${o.diagnostics.headingCount}`)
  check('chinese: 首尾标题', labels[0] === '一、你教的，正是你必须学的' && labels[4] === '五、宇宙间没有意外', labels.join('|'))
  check('chinese: 正文列表不被误判', !labels.some((l) => l.includes('所有的意念')))
  check('chinese: markerKinds.chinese=5', o.diagnostics.markerKinds.chinese === 5)
}

// ---- 3. 部 + 数字顿号两级结构（梦与意识投射）----
{
  const o = outline('part-numbered.txt')
  const toc = tocFromSections(o.sections)
  const labels = toc.map((t) => t.label)
  check('part: 8 个标题（2 部 + 6 章）', o.diagnostics.headingCount === 8, `got ${o.diagnostics.headingCount}`)
  check('part: markerKinds.part=2', o.diagnostics.markerKinds.part === 2)
  check('part: markerKinds.numbered=6', o.diagnostics.markerKinds.numbered === 6)
  const idx2 = labels.indexOf('2、主观背景')
  check('part: 章级目录缩进 1', idx2 > 0 && toc[idx2].indent === 1, `indent=${toc[idx2]?.indent}`)
  check('part: 部级目录不缩进', toc[0].label === '第一部 来自内在的记录' && toc[0].indent === 0)
}

// ---- 4. 网页连载页眉（扬升书）：不伪造目录 ----
{
  const o = outline('web-header.txt')
  check('header: 不建节', o.diagnostics.headingCount === 0, `got ${o.diagnostics.headingCount}`)
  check('header: 识别 8 处页眉', o.diagnostics.headerLines === 8, `got ${o.diagnostics.headerLines}`)
  check('header: segmented=true', o.diagnostics.segmented === true)
  const hint = outlineHint(o.diagnostics)
  check('header: 提示未检测到章节标记', hint.includes('未检测到章节标记'), hint)
  check('header: 提示已忽略页眉', hint.includes('已忽略 8 处网页页眉'), hint)
  check('header: 目录为空', tocFromSections(o.sections).length === 0)
}

// ---- 5. 目录页条目带页码（个人实相）：排除目录行、清洗页码后缀 ----
{
  const o = outline('toc-page-numbers.txt')
  const labels = tocFromSections(o.sections).map((t) => t.label)
  check('toc: 只识别正文 3 章', o.diagnostics.headingCount === 3, `got ${o.diagnostics.headingCount}`)
  check('toc: 页码后缀被清洗', labels[0] === '第一章 世间生相', labels[0])
  check('toc: 目录行未被复刻', labels.filter((l) => l.includes('...')).length === 0)
  check('toc: 目录行计数 >=4', o.diagnostics.tocListingLines >= 4, `got ${o.diagnostics.tocListingLines}`)
}

// ---- 6. 第X章 基线（时空之外）----
{
  const o = outline('normal-chapters.txt')
  const labels = tocFromSections(o.sections).map((t) => t.label)
  check('normal: 4 章', o.diagnostics.headingCount === 4, `got ${o.diagnostics.headingCount}`)
  check('normal: 首尾标题', labels[0].startsWith('第一章') && labels[3].startsWith('第四章'), labels.join('|'))
}

// ---- 7. 装饰性章尾与带句号的标题（个人实相形态）----
{
  const o = outline('prose-titles.txt')
  const labels = tocFromSections(o.sections).map((t) => t.label)
  check('prose: 3 章（~~~ 章完 ~~~ 不吞后续标题）', o.diagnostics.headingCount === 3, `got ${o.diagnostics.headingCount}`)
  check('prose: 标题中的句号被保留', labels[1] === '第二章 带句号的标题。第二个句子。', labels[1])
  check('prose: 章尾标记不入目录', !labels.some((l) => l.includes('完')), labels.join('|'))
}

// ---- 8. 无标记长文（与神对话2）：按每 120 行分段且如实提示 ----
{
  const prose = Array.from(
    { length: 260 },
    (_, i) => `这是第 ${i + 1} 行连续正文，没有任何章节标记，用来验证按长度分段。`,
  ).join('\n')
  const o = buildTxtOutline(prose, false)
  check('plain: 无章节', o.diagnostics.headingCount === 0)
  check('plain: segmented=true 且发生分段', o.diagnostics.segmented && o.diagnostics.fallbackSegments >= 1, `segs=${o.diagnostics.fallbackSegments}`)
  check('plain: 分段数符合 120 行上限', o.sections.length === 3, `sections=${o.sections.length}`)
  check('plain: 提示含 120', outlineHint(o.diagnostics).includes('按每 120 行分段'))
  check('plain: 目录为空（不伪造）', tocFromSections(o.sections).length === 0)
}

// ---- 9. Markdown 标题层级不变 ----
{
  const o = outline('outline.md', true)
  const toc = tocFromSections(o.sections, { markdown: true })
  check('markdown: 3 个标题', o.diagnostics.headingCount === 3, `got ${o.diagnostics.headingCount}`)
  check('markdown: 层级 [1,2,3]', JSON.stringify(toc.map((t) => t.indent)) === JSON.stringify([0, 1, 2]))
  check('markdown: 无提示', outlineHint(o.diagnostics) === '')
}

// ---- 9b. Markdown Setext 标题 / frontmatter / 围栏 / 前导空格 / 同名标题 ----
{
  const setext = '# 前言\n\n正文\n\n主标题\n=====\n\n章节\n---\n\n内容'
  const o = buildTxtOutline(setext, true)
  const labels = tocFromSections(o.sections, { markdown: true }).map((t) => t.label)
  check('markdown setext: 识别 === 为 H1、--- 为 H2', labels.includes('主标题') && labels.includes('章节'), labels.join('|'))
  const toc = tocFromSections(o.sections, { markdown: true })
  const main = toc.find((t) => t.label === '主标题')
  const sub = toc.find((t) => t.label === '章节')
  check('markdown setext: 层级缩进正确', main?.indent === 0 && sub?.indent === 1, JSON.stringify(toc))
}
{
  const fm = '---\ntitle: note\n# not a heading\n---\n\n# 真实标题\n\n正文'
  const o = buildTxtOutline(fm, true)
  const labels = tocFromSections(o.sections, { markdown: true }).map((t) => t.label)
  check('markdown frontmatter: 不把 YAML 当标题', JSON.stringify(labels) === JSON.stringify(['真实标题']), labels.join('|'))
}
{
  const fenced = '```python title=demo\n# 代码里的注释\n## 不是标题\n```\n\n  ## 真正标题\n\n~~~md\n# 另一个围栏里的井号\n~~~\n\n结束'
  const o = buildTxtOutline(fenced, true)
  const labels = tocFromSections(o.sections, { markdown: true }).map((t) => t.label)
  check('markdown fence: 忽略带参数围栏内的 #', JSON.stringify(labels) === JSON.stringify(['真正标题']), labels.join('|'))
  check('markdown fence: 只计 1 个标题', o.diagnostics.headingCount === 1, String(o.diagnostics.headingCount))
}
{
  const deep = '## 从二级开始\n\n### 三级\n\n## 同级\n\n## 同名\n\n## 同名\n'
  const o = buildTxtOutline(deep, true)
  const toc = tocFromSections(o.sections, { markdown: true })
  const labels = toc.map((t) => t.label)
  check('markdown 归一: 最浅标题缩进 0', toc[0]?.indent === 0, JSON.stringify(toc))
  check('markdown 归一: ## 与 ### 缩进差 1', toc[0]?.indent === 0 && toc[1]?.indent === 1, JSON.stringify(toc))
  check('markdown 同名标题: 不折叠重复标题', labels.filter((l) => l === '同名').length === 2, labels.join('|'))
}
{
  const noHead = '只有正文，没有任何标题。\n第二行正文。'
  const o = buildTxtOutline(noHead, true)
  const toc = tocFromSections(o.sections, { markdown: true })
  check('markdown 无标题: 目录为空（不伪造正文项）', toc.length === 0, JSON.stringify(toc))
}

// ---- 10. 目录同名去重：只折叠相邻重复，跨部同名章保留 ----
{
  const fake = [
    { id: 'a', title: '第一部 上卷', level: 1 },
    { id: 'b', title: '第一章 总则', level: 2 },
    { id: 'c', title: '第一章 总则', level: 2 },
    { id: 'd', title: '第二章 其他', level: 2 },
    { id: 'e', title: '第二部 下卷', level: 1 },
    { id: 'f', title: '第一章 总则', level: 2 },
  ]
  const toc = tocFromSections(fake)
  check('toc: 相邻同名只保留第一个', toc.some((t) => t.id === 'b') && !toc.some((t) => t.id === 'c'))
  check('toc: 跨部同名章保留', toc.some((t) => t.id === 'f'))
  check('toc: 去重后 5 项', toc.length === 5, `got ${toc.length}`)
}

// ---- 11. EPUB href 归一化 ----
{
  const spine = ['Text/Volume01.xhtml', 'Text/Volume02.xhtml']
  check('epub: 重复扩展名拆分', splitEpubHref('Text/Volume01.xhtml.xhtml#a').path === 'Text/Volume01.xhtml')
  check('epub: 重复扩展名解析到 spine', resolveSpineHref('Text/Volume01.xhtml.xhtml#a', spine) === 'Text/Volume01.xhtml#a')
  check('epub: basename 兜底保留锚点', resolveSpineHref('Volume02.xhtml#c1', spine) === 'Text/Volume02.xhtml#c1')
  check('epub: 不存在的 href 返回空', resolveSpineHref('Missing.xhtml', spine) === '')
  check('epub: 比较键去层级/锚点/重复扩展名', epubHrefKey('./Text/Volume01.xhtml.xhtml#x') === 'volume01.xhtml')
}

// ---- 12. DOCX 标题识别（docx-preview class / 章节兜底） ----
{
  check('docx: h1~h6 标签', headingLevelOf({ tagName: 'H3' }) === 3)
  check('docx: docx_heading1', headingLevelOf({ classList: ['docx_heading1'] }) === 1)
  check('docx: docx_heading-2', headingLevelOf({ classList: ['docx_heading-2'] }) === 2)
  check('docx: docx_标题-2', headingLevelOf({ classList: ['docx_标题-2'] }) === 2)
  check('docx: docx_1 纯数字 styleId', headingLevelOf({ classList: ['docx_1'] }) === 1)
  check('docx: docx_6 上限', headingLevelOf({ classList: ['docx_6'] }) === 6)
  check('docx: 非标题 class 忽略', headingLevelOf({ classList: ['docx_normal', 'docx_2023'] }) === 0)
  check('docx: numericHeadingLevel 识别 1~6', numericHeadingLevel(['docx_3']) === 3)
  check('docx: numericHeadingLevel 非数字 class 为 0', numericHeadingLevel(['docx_heading1']) === 0)
  check(
    'docx: 纯数字 class 字号达标才算标题',
    headingLevelOf({ classList: ['docx_1'], fontSize: 18, medianFontSize: 14 }) === 1,
  )
  check(
    'docx: 纯数字 class 字号不足按正文',
    headingLevelOf({ classList: ['docx_1'], fontSize: 14, medianFontSize: 14 }) === 0,
  )
  check(
    'docx: 字号阈值 1.15（刚好不达标）',
    headingLevelOf({ classList: ['docx_2'], fontSize: 16, medianFontSize: 14 }) === 0,
  )
  check(
    'docx: 字号阈值 1.15（超过达标）',
    headingLevelOf({ classList: ['docx_2'], fontSize: 16.2, medianFontSize: 14 }) === 2,
  )
  check(
    'docx: 显式标题 class 不受字号影响',
    headingLevelOf({ classList: ['docx_heading1'], fontSize: 12, medianFontSize: 14 }) === 1,
  )
  check(
    'docx: h1~h6 标签不受字号影响',
    headingLevelOf({ tagName: 'H2', fontSize: 12, medianFontSize: 14 }) === 2,
  )
  check('docx: 普通短段落不兜底', fallbackChapterLevel('前言') === 0)
  check('docx: 第X章短段落兜底', fallbackChapterLevel('第十二章 结论') === 1)
  check('docx: 第X节兜底', fallbackChapterLevel('第3节 方法') === 1)
  check('docx: 长段落不兜底', fallbackChapterLevel('第一章 总则 ' + '很长'.repeat(40)) === 0)
  check('docx: 句中出现章号不兜底', fallbackChapterLevel('他说第一章讲的是总则。') === 0)
}

if (failures) {
  console.error(`阅读器大纲解析检查失败 ${failures} 项`)
  process.exit(1)
}
console.log('全部通过：TXT/Markdown 章节解析与 EPUB href 归一化符合样本预期。')
