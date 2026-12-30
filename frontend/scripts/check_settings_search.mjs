/**
 * 设置页搜索纯逻辑检查（Node，无浏览器/后端）。
 */
import {
  findSettingsMatches,
  normalizeSettingsText,
  truncateSnippet,
} from '../src/utils/settingsSearch.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('设置页搜索检查')

check('文本归一化', normalizeSettingsText('  Hello   World ') === 'hello world')

const sections = [
  { id: 'knowledge:1', pane: 'knowledge', paneLabel: '知识库', label: '文档解析', text: 'OCR Worker 启动方式 按需启动 常驻', subtab: 'docs' },
  { id: 'models:2', pane: 'models', paneLabel: '模型', label: 'GPU 模型生命周期', text: '空闲释放本地 BGE reranker', subtab: 'advanced' },
  { id: 'approval:1', pane: 'approval', paneLabel: '审批', label: '人工确认', text: '命令白名单 敏感操作确认' },
  { id: 'search:1', pane: 'search', paneLabel: '检索', label: '联网搜索', text: '温度 与 检索阈值' },
]
const byLabel = findSettingsMatches(sections, 'OCR')
check('命中正文文本', byLabel.length === 1 && byLabel[0].id === 'knowledge:1')
check('保留子页签 subtab', byLabel[0].subtab === 'docs')
const labelHit = findSettingsMatches(sections, '人工确认')
check('标签命中优先', labelHit[0].id === 'approval:1')
const multi = findSettingsMatches(sections, '温度')
check('正文命中多区块排序', multi.length === 1 && multi[0].pane === 'search')
check('大小写与空白不敏感', findSettingsMatches(sections, '  ocr  ').length === 1)
check('空查询无结果', findSettingsMatches(sections, '   ').length === 0)
check('无命中返回空', findSettingsMatches(sections, '不存在的设置').length === 0)
const many = Array.from({ length: 5 }, (_, i) => ({
  id: `m:${i}`,
  pane: 'x',
  paneLabel: 'X',
  label: `项目 ${i}`,
  text: 'contains x',
}))
check('限制返回条数', findSettingsMatches(many, 'x', { limit: 1 }).length === 1)
check('保留 subtab 字段', findSettingsMatches(sections, 'GPU')[0].subtab === 'advanced')
check('无 subtab 时为空串', findSettingsMatches(sections, '人工确认')[0].subtab === '')
check('结果不含 el 字段', !('el' in findSettingsMatches(sections, 'OCR')[0]))
check('结果不含 advanced 字段（已移除显示级别）', !('advanced' in findSettingsMatches(sections, 'OCR')[0]))

check('摘要命中片段', truncateSnippet('abcdefghij klmnopqrst', 'klmno', 4).includes('klmno'))
check('摘要无命中取开头并省略', truncateSnippet('a'.repeat(80), 'zzz', 10).startsWith('a'.repeat(20)))
check('空文本摘要为空', truncateSnippet('', 'x') === '')

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')
