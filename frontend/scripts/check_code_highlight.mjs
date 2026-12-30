/**
 * 代码行语法着色检查（Node，无浏览器/后端）：
 * 分段拼回原文 / 关键字/字符串/注释/数字分类 / JSON 复用 / 语言识别与回退。
 */
import {
  highlightCodeHtml,
  highlightCodeLines,
  highlightLine,
  languageFromPath,
  normalizeLanguage,
} from '../src/utils/codeHighlight.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('代码语法着色检查')

const joined = (tokens) => tokens.map((t) => t.text).join('')
const clsOf = (tokens, text) => tokens.find((t) => t.text === text)?.cls

check('语言识别：py', languageFromPath('a/b/main.py') === 'python')
check('语言识别：vue → js', languageFromPath('src/App.vue') === 'js')
check('语言识别：未知扩展 → text', languageFromPath('a.xyz') === 'text')
check('语言识别：直接语言名', languageFromPath('python') === 'python')

const py = highlightLine('def foo(x):  # 计算', 'python')
check('Python 行拼回原文', joined(py) === 'def foo(x):  # 计算')
check('Python 关键字 def', clsOf(py, 'def') === 'kw')
check('Python 函数名 foo', py.find((t) => t.text === 'foo' && t.cls === 'fn')?.cls === 'fn')
check('Python 注释', py.some((t) => t.cls === 'com' && t.text.includes('# 计算')))
const pyStr = highlightLine('x = "hello world"', 'python')
check('Python 字符串', clsOf(pyStr, '"hello world"') === 'str')
check('Python 字符串拼回', joined(pyStr) === 'x = "hello world"')

const js = highlightLine('const n = 42 // 注释', 'js')
check('JS 关键字 const', clsOf(js, 'const') === 'kw')
check('JS 数字 42', clsOf(js, '42') === 'num')
check('JS 行注释', clsOf(js, '// 注释') === 'com')
const jsTpl = highlightLine('const s = `a${b}`', 'js')
check('JS 模板字符串', jsTpl.some((t) => t.cls === 'str' && t.text === '`a${b}`'))

const sh = highlightLine('echo "hi" # done', 'shell')
check('Shell 字符串与注释', clsOf(sh, '"hi"') === 'str' && clsOf(sh, '# done') === 'com')

const json = highlightLine('{"a": 1, "ok": true}', 'json')
check('JSON key 分类', clsOf(json, '"a"') === 'key')
check('JSON 数字', clsOf(json, '1') === 'num')
check('JSON 字面量', clsOf(json, 'true') === 'lit')
check('JSON 拼回原文', joined(json) === '{"a": 1, "ok": true}')

const html = highlightLine('<div class="box">hi</div>', 'html')
check('HTML 拼回原文', joined(html) === '<div class="box">hi</div>')
check('HTML 标签与属性', html.some((t) => t.cls === 'tag' && t.text === 'div') && html.some((t) => t.cls === 'attr' && t.text === 'class'))

const md = highlightLine('## 标题', 'markdown')
check('Markdown 标题着色', md.some((t) => t.cls === 'kw'))
const plain = highlightLine('hello world', 'text')
check('未知语言回退纯文本', plain.length === 1 && plain[0].cls === 'plain')
check('空行返回空数组', highlightLine('', 'js').length === 0)
check('单引号转义字符串', joined(highlightLine("s = 'it\\'s'", 'python')) === "s = 'it\\'s'")

// 编译器风格代码块（Markdown 代码块 / 代码文件阅读器共用）
check('围栏信息串归一', normalizeLanguage('python title=demo') === 'python')
check('围栏花括号语言归一', normalizeLanguage('{.json}') === 'json')
{
  const lines = highlightCodeLines('def f():\n    return "<x>"\n', 'python')
  check('代码块按行切分且去掉末尾空行', lines.length === 2, String(lines.length))
  check('代码块行号从 1 开始', lines[0].no === 1 && lines[1].no === 2)
  const offset = highlightCodeLines('a\nb', 'js', 41)
  check('代码块支持起始行号', offset[0].no === 41 && offset[1].no === 42, JSON.stringify(offset.map((l) => l.no)))
  const html = highlightCodeHtml('const x = "<tag>" // c\n', 'js')
  check('代码块 HTML 含行号槽', html.includes('data-line="1"') && html.includes('code-line-text'))
  check('代码块 HTML 转义标签', html.includes('&lt;tag&gt;') && !html.includes('<tag>'))
  check('代码块 HTML 含语法 token', html.includes('hl-kw') && html.includes('hl-str') && html.includes('hl-com'))
  check('空代码块返回空 HTML', highlightCodeHtml('', 'js') === '')
}

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')
