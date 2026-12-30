/**
 * PDF 当前页判定守门（2026-12-15）。
 *
 * 回归「打开预览不是第 1 页 / 收起再展开跳到更大页码」：
 * 旧实现用带 rootMargin 的 IntersectionObserver 可见集取 max，视口下方
 * 700px 缓冲页会被算成当前页；这里直接测纯函数 pageAtViewport。
 */
import {
  PAGE_TOP_OFFSET,
  pageAtViewport,
  pageTopFraction,
} from '../src/components/viewer/pdfLayout.js'
import { decodeText, dirName, toBytes } from '../src/components/viewer/localSource.js'
import { findElementById, mergeLineRects } from '../src/components/viewer/textSearch.js'
import { layoutOcrLines } from '../src/components/viewer/ocrLayer.js'

let failures = 0
function check(name, cond, extra = '') {
  if (cond) {
    console.log(`  ok   ${name}`)
  } else {
    failures += 1
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

// ---- 1. 基本布局：3 页 × 400px，间距 20px ----
const small = [
  { page: 1, top: 0, height: 400 },
  { page: 2, top: 420, height: 400 },
  { page: 3, top: 840, height: 400 },
]
const smallH = 1240
check('顶部 -> 第 1 页（不会把下一屏缓冲页算进来）', pageAtViewport(small, 0, 400, smallH) === 1)
check('滚动 100px -> 仍第 1 页', pageAtViewport(small, 100, 400, smallH) === 1)
check(
  '第 2 页占视口多数 -> 第 2 页',
  pageAtViewport(small, 300, 400, smallH) === 2,
  String(pageAtViewport(small, 300, 400, smallH)),
)
check(
  '跳到第 2 页落点 -> 第 2 页',
  pageAtViewport(small, 420 - PAGE_TOP_OFFSET, 400, smallH) === 2,
)
check(
  '跳到第 3 页落点 -> 第 3 页',
  pageAtViewport(small, 840 - PAGE_TOP_OFFSET, 400, smallH) === 3,
)
check('滚到底 -> 第 3 页', pageAtViewport(small, 840, 400, smallH) === 3)
check('空布局 -> 0', pageAtViewport([], 0, 400, 100) === 0)

// ---- 2. 真实样本形态：210 页 × 1358px + 18px 间距 + 20px padding ----
const book = Array.from({ length: 210 }, (_, i) => ({
  page: i + 1,
  top: 20 + i * (1358 + 18),
  height: 1358,
}))
const bookH = book[209].top + 1358 + 20
check(
  '真实书顶部 scrollTop=0 -> 第 1 页（旧实现为 2）',
  pageAtViewport(book, 0, 778, bookH) === 1,
)
check(
  '真实书顶部向上偏移 1px 仍为第 1 页',
  pageAtViewport(book, 1, 778, bookH) === 1,
)
check(
  '真实书跳到第 2 页落点 -> 第 2 页',
  pageAtViewport(book, book[1].top - PAGE_TOP_OFFSET, 778, bookH) === 2,
)
check(
  '真实书跳到第 5 页落点 -> 第 5 页',
  pageAtViewport(book, book[4].top - PAGE_TOP_OFFSET, 778, bookH) === 5,
)

// ---- 3. 末页很短：滚到底仍应是末页 ----
const shortLast = [
  { page: 1, top: 0, height: 400 },
  { page: 2, top: 420, height: 400 },
  { page: 3, top: 840, height: 50 },
]
check('末页很短且滚到底 -> 末页', pageAtViewport(shortLast, 490, 400, 890) === 3)

// ---- 4. 页内比例与跳页公式互逆 ----
const layout2 = book[1]
const scrollFor = layout2.top + 0.4 * layout2.height - PAGE_TOP_OFFSET
check(
  'pageTopFraction 与 goToPage 落点互逆',
  Math.abs(pageTopFraction(layout2, scrollFor) - 0.4) < 1e-9,
  String(pageTopFraction(layout2, scrollFor)),
)
check('pageTopFraction 顶部夹到 0', pageTopFraction(book[0], 0) === 0)
check('pageTopFraction 底部夹到 0.98', pageTopFraction(book[0], 9999) === 0.98)

// ---- 5. 本地预览数据源辅助（桌面端 openLocal 用） ----
const utf8 = new TextEncoder().encode('桌面端本地文本')
const ab = utf8.buffer.slice(utf8.byteOffset, utf8.byteOffset + utf8.byteLength)
check('toBytes 接受 ArrayBuffer', toBytes(ab).length === utf8.length)
check(
  'toBytes 接受带偏移的 Uint8Array 视图',
  Array.from(toBytes(new Uint8Array(ab, 2, 4))).join(',') ===
    Array.from(utf8.slice(2, 6)).join(','),
)
check(
  'toBytes 接受 {type:"Buffer", data}',
  toBytes({ type: 'Buffer', data: [1, 2, 3] }).length === 3,
)
check('toBytes 兜底空数组', toBytes(null).length === 0)
check('decodeText UTF-8 中文', decodeText(utf8) === '桌面端本地文本')
// “中文”的 GB18030 编码：D6 D0 CE C4（非法 UTF-8 序列，走回退分支）
check('decodeText 回退 GB18030', decodeText(new Uint8Array([0xd6, 0xd0, 0xce, 0xc4])) === '中文')
check(
  'dirName 兼容 Windows 反斜杠',
  dirName('C:\\fake\\dir\\a.md') === 'C:\\fake\\dir',
)
check('dirName 兼容 POSIX 正斜杠', dirName('/home/u/a.md') === '/home/u')
check('dirName 无目录返回空串', dirName('a.md') === '')

// ---- 6. 章节 id 查找限定在查看器 root 内（多实例不串） ----
const fakeRoot = {
  querySelector(selector) {
    return selector === '[id="sec-0"]' ? { id: 'sec-0', owner: 'viewer' } : null
  },
}
const found = findElementById(fakeRoot, 'sec-0')
check('findElementById 在 root 内查找', found?.owner === 'viewer')
check('findElementById 空参数返回 null', findElementById(null, 'sec-0') === null)
const escapedRoot = {
  querySelector(selector) {
    return selector === '[id="a\\"b\\\\c"]' ? { id: 'a"b\\c' } : null
  },
}
check(
  'findElementById 转义引号与反斜杠',
  findElementById(escapedRoot, 'a"b\\c')?.id === 'a"b\\c',
)

// ---- 7. 引用高亮逐行矩形合并（PDF 文本层 span 很碎，需合并成连续行框） ----
const merged = mergeLineRects([
  { left: 100, right: 150, top: 10, bottom: 30 },
  { left: 154, right: 220, top: 10, bottom: 30 },
  { left: 100, right: 200, top: 40, bottom: 60 },
])
check('同一行相邻片段合并为一段', merged.length === 2 && merged[0].left === 100 && merged[0].right === 220)
check('不同行保持独立', merged[1]?.top === 40 && merged[1]?.right === 200)
const columns = mergeLineRects([
  { left: 100, right: 150, top: 10, bottom: 30 },
  { left: 300, right: 380, top: 10, bottom: 30 },
])
check('跨栏大间隔不合并', columns.length === 2)

// ---- 8. OCR 行框 → 页面坐标（扫描版 PDF 透明可划选文字层） ----
{
  const laid = layoutOcrLines(
    [
      { text: '第一行', bbox: [100, 200, 300, 240] },
      { text: '   ', bbox: [0, 0, 50, 50] },
      { text: 'bad', bbox: [1, 2] },
      { text: '越界', bbox: [900, 1900, 1200, 2100] },
    ],
    1000,
    2000,
    500,
    1000,
  )
  check('OCR 布局：过滤空文本/坏框', laid.length === 2, JSON.stringify(laid))
  check(
    'OCR 布局：按页面尺寸等比换算',
    Math.abs(laid[0].left - 50) < 1e-6 &&
      Math.abs(laid[0].top - 100) < 1e-6 &&
      Math.abs(laid[0].width - 100) < 1e-6 &&
      Math.abs(laid[0].height - 20) < 1e-6,
    JSON.stringify(laid[0]),
  )
  check('OCR 布局：字号随行高', laid[0].fontSize > 10 && laid[0].fontSize < 20)
  check('OCR 布局：越界框被裁到页内', laid[1].left + laid[1].width <= 500 && laid[1].top + laid[1].height <= 1000)
  check('OCR 布局：宽高缺失返回空', layoutOcrLines([{ text: 'x', bbox: [0, 0, 1, 1] }], 0, 100, 500, 500).length === 0)
}

if (failures) {
  console.error(`\n${failures} 项失败`)
  process.exit(1)
}
console.log('\n全部通过')
