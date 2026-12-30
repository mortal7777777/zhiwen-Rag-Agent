/**
 * 引用角标悬浮预览纯逻辑检查：node scripts/check_citation_preview.mjs
 */
import assert from 'node:assert/strict'
import {
  buildCitationPreview,
  findCitationSource,
  locateCitationSource,
} from '../src/utils/citationPreview.js'

let failures = 0
function test(name, fn) {
  try {
    fn()
    console.log(`  ok ${name}`)
  } catch (error) {
    failures += 1
    console.error(`  FAIL ${name}: ${error.message}`)
  }
}

console.log('引用悬浮预览检查')

test('按来源 index 定位，不依赖数组下标', () => {
  const sources = [
    { index: 3, source: 'b.pdf' },
    { index: 1, source: 'a.pdf' },
  ]
  const hit = locateCitationSource(sources, 1)
  assert.equal(hit.position, 1)
  assert.equal(hit.source.source, 'a.pdf')
  assert.equal(findCitationSource(sources, 3).source, 'b.pdf')
  assert.equal(findCitationSource(sources, 2), null)
})

test('旧数据无 index 时按第 n 条兜底', () => {
  const sources = [{ source: 'a.pdf' }, { source: 'b.pdf' }]
  assert.equal(findCitationSource(sources, 2).source, 'b.pdf')
  assert.equal(findCitationSource(sources, 9), null)
})

test('知识库来源预览：标题 / 页码范围 / highlight 片段 / 截断', () => {
  const preview = buildCitationPreview(
    {
      index: 2,
      source: '深度学习.pdf',
      pages: [12, 14],
      highlight: ['第一段命中', '第二段命中'],
    },
    2,
  )
  assert.equal(preview.kind, 'knowledge')
  assert.equal(preview.kindLabel, '知识库')
  assert.equal(preview.title, '深度学习.pdf')
  assert.equal(preview.pageText, '第 12–14 页')
  assert.equal(preview.snippet, '第一段命中 … 第二段命中')
  const long = buildCitationPreview({ source: 'x.md', content: '字'.repeat(300) })
  assert.equal(long.snippet.length, 181)
  assert.ok(long.snippet.endsWith('…'))
})

test('单页与 web 来源', () => {
  assert.equal(buildCitationPreview({ source: 'a.md', page: 7 }).pageText, '第 7 页')
  const web = buildCitationPreview({
    index: 9,
    type: 'web',
    title: 'Example',
    url: 'https://example.com/a',
    content: 'hello   world',
  })
  assert.equal(web.kind, 'web')
  assert.equal(web.kindLabel, '联网')
  assert.equal(web.pageText, '')
  assert.equal(web.url, 'https://example.com/a')
  assert.equal(web.snippet, 'hello world')
})

test('空来源返回 null', () => {
  assert.equal(buildCitationPreview(null), null)
  assert.equal(locateCitationSource([], 1), null)
  assert.equal(locateCitationSource([{ index: 1 }], 0), null)
})

if (failures) {
  console.error(`失败 ${failures} 项`)
  process.exit(1)
}
console.log('全部通过')
