/**
 * 每轮用量折叠行格式化检查（Node，无浏览器/后端）。
 */
import {
  extractUsage,
  formatDuration,
  formatTokens,
  summarizeCalls,
  summarizeUsageLine,
} from '../src/utils/usageSummary.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('用量折叠行检查')

const run = {
  id: 7,
  status: 'ok',
  latency_ms: 12345,
  token_usage: {
    llm_calls: 3,
    prompt_tokens: 12400,
    completion_tokens: 1500,
    cache_hit_tokens: 10000,
    cache_miss_tokens: 2400,
    model: 'deepseek-v4.1-flash',
    calls: [
      { in: 4000, out: 500, read: 3200, t_ms: 3000 },
      { in: 8400, out: 1000, read: 6800, t_ms: 9000 },
    ],
  },
}
const u = extractUsage(run)
check('输入/输出/调用数提取', u.input === 12400 && u.output === 1500 && u.llmCalls === 3)
check('缓存命中率 = 10000/(10000+2400)', u.hitRate === 81)
check('耗时提取', u.latencyMs === 12345)

const line = summarizeUsageLine(run).line
check('一行包含用时/调用/入出/命中率', line.includes('用时 12.3s') && line.includes('3 次调用') && line.includes('入 12.4k') && line.includes('出 1.50k') && line.includes('缓存命中 81%'), line)

check('耗时格式：毫秒', formatDuration(850) === '850ms')
check('耗时格式：分钟', formatDuration(90000) === '1m 30s')
check('耗时缺省', formatDuration(0) === '—')
check('token 格式：千/万/百万', formatTokens(950) === '950' && formatTokens(1800) === '1.80k' && formatTokens(12400) === '12.4k' && formatTokens(2000000) === '2.0M')

const noCache = extractUsage({ latency_ms: 500, token_usage: { prompt_tokens: 100, completion_tokens: 20 } })
check('无缓存字段按 0% 计', noCache.hitRate === 0 && noCache.cacheMiss === 100)
const empty = summarizeUsageLine(null)
check('空 run 不崩', empty.input === 0 && empty.line.includes('用时 —'))

const calls = summarizeCalls(run)
check('逐次调用明细', calls.length === 2 && calls[0].cacheRate === 80 && calls[0].index === 1)
check('调用缺 t_ms 记 0', calls[1].index === 2 && calls[1].latencyMs === 9000)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')
