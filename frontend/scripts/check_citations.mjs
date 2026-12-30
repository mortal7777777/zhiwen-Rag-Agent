/**
 * 引用角标渲染守门（src/utils/citations.js）。
 *
 * 背景：模型偶发把引用写成 LaTeX 转义形式 \[1] / \[1\]（实测 CLI 长文会话
 * 整段引用带反斜杠，Web 端渲染成纯文本、点击失效），或全角方括号 ［1］
 * （实测 2026-12-04 会话 668 整篇如此）。这里锁定：
 *   - 普通 [n]、转义 \[n]/\[n\]、全角 ［n］ 都转成可点击角标；
 *   - 代码段（围栏/行内）保持原样，不误伤 arr[1]；
 *   - 孤立 ~ 转义保持（marked 18 删除线坑）。
 * 无浏览器、无后端，Node 直接跑。
 */
import { prepareMarkdownSource } from '../src/utils/citations.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) {
    console.log(`  ok   ${name}`)
  } else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('引用角标渲染检查')

const plain = prepareMarkdownSource('结论见 [1] 与 [28]。')
check('普通 [n] 生成角标', (plain.match(/data-cite=/g) || []).length === 2, plain)

// 引用编号跨轮持续递增（2026-12-04 起不再每轮重排），长会话编号会到四位。
const fourDigit = prepareMarkdownSource('长会话引用 [1024] 与 ［2048］。')
check(
  '四位编号 [n] 生成角标',
  fourDigit.includes('data-cite="1024"') &&
    fourDigit.includes('data-cite="2048"'),
  fourDigit,
)

const escapedHalf = prepareMarkdownSource('结论见 \\[1] 与 \\[28]。')
check(
  '转义 \\[n] 归一化为角标',
  (escapedHalf.match(/data-cite=/g) || []).length === 2 &&
    !escapedHalf.includes('\\['),
  escapedHalf,
)

const escapedPair = prepareMarkdownSource('结论见 \\[1\\] 与 \\[2\\]。')
check(
  '转义 \\[n\\] 归一化为角标',
  (escapedPair.match(/data-cite="1"/g) || []).length === 1 &&
    (escapedPair.match(/data-cite="2"/g) || []).length === 1,
  escapedPair,
)

const mixed = prepareMarkdownSource('先 \\[2] 后 [1]，再 \\[3\\]。')
check(
  '转义与普通引用混排',
  ['1', '2', '3'].every((n) => mixed.includes(`data-cite="${n}"`)),
  mixed,
)

const fullwidth = prepareMarkdownSource('结论见 ［1］［2］ 与 ［28］。')
check(
  '全角 ［n］ 归一化为角标',
  ['1', '2', '28'].every((n) => fullwidth.includes(`data-cite="${n}"`)) &&
    !fullwidth.includes('［'),
  fullwidth,
)

const fullwidthMixed = prepareMarkdownSource('先 ［2] 后 [1］。')
check(
  '全角/半角混排引用',
  ['1', '2'].every((n) => fullwidthMixed.includes(`data-cite="${n}"`)),
  fullwidthMixed,
)

const fullwidthCode = prepareMarkdownSource('代码 `arr［1］` 不处理，正文 ［2］ 处理')
check(
  '全角引用在行内代码里不动',
  !fullwidthCode.includes('data-cite="1"') &&
    fullwidthCode.includes('arr［1］') &&
    fullwidthCode.includes('data-cite="2"'),
  fullwidthCode,
)

const inlineCode = prepareMarkdownSource('代码 `arr\\[1]` 与 `arr[1]` 不处理')
check(
  '行内代码不动',
  !inlineCode.includes('data-cite') && inlineCode.includes('arr\\[1]'),
  inlineCode,
)

const fenced = prepareMarkdownSource('```\nx = arr\\[1]\n```\n正文 [1]')
check(
  '围栏代码不动、正文照常',
  fenced.includes('arr\\[1]') &&
    (fenced.match(/data-cite=/g) || []).length === 1,
  fenced,
)

const tilde = prepareMarkdownSource('约 40~60 人，~~删除线~~')
check(
  '孤立波浪号转义保留',
  tilde.includes('40\\~60') && tilde.includes('~~删除线~~'),
  tilde,
)

const linkSafe = prepareMarkdownSource('[1](https://example.com)')
check('Markdown 链接形式不误转', !linkSafe.includes('data-cite'), linkSafe)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过：引用角标兼容转义形式，代码段与链接不误伤。')
