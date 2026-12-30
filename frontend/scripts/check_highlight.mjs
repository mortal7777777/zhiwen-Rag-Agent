/**
 * 高亮片段解析守门（src/utils/highlight.js）。
 *
 * 锁定：CJK 词间空格折叠、英文空格保留、[[hl]] 标记切段、
 * 无标记/残缺标记回退为纯文本。无浏览器/后端，Node 直接跑。
 */
import {
  collapseCjkSpaces,
  highlightSnippet,
  parseHighlight,
} from '../src/utils/highlight.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) {
    console.log(`  ok   ${name}`)
  } else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('高亮片段解析检查')

check(
  'CJK 词间空格折叠',
  collapseCjkSpaces('检索 增强 生成') === '检索增强生成',
  collapseCjkSpaces('检索 增强 生成'),
)
check(
  '英文/数字空格保留',
  collapseCjkSpaces('RAG retrieval 2026') === 'RAG retrieval 2026',
  collapseCjkSpaces('RAG retrieval 2026'),
)

const segments = parseHighlight('检索 [[hl]]增强[[/hl]] 生成')
check(
  '标记切段',
  segments.length === 3 &&
    segments[0].hit === false &&
    segments[1].hit === true &&
    segments[1].text === '增强' &&
    segments[2].hit === false,
  JSON.stringify(segments),
)

const noMark = parseHighlight('普通文本')
check(
  '无标记回退',
  noMark.length === 1 && noMark[0].hit === false && noMark[0].text === '普通文本',
  JSON.stringify(noMark),
)

const broken = parseHighlight('前缀 [[hl]]未闭合')
check(
  '未闭合标记按命中处理',
  broken.length === 2 && broken[1].hit === true && broken[1].text === '未闭合',
  JSON.stringify(broken),
)

check(
  '多段合并为纯文本',
  highlightSnippet(['第一 [[hl]]段[[/hl]]', '第二 段']) === '第一段 … 第二段',
  highlightSnippet(['第一 [[hl]]段[[/hl]]', '第二 段']),
)

if (failures.length) {
  console.error(`高亮检查失败：${failures.join(', ')}`)
  process.exit(1)
}
console.log('高亮检查通过')
