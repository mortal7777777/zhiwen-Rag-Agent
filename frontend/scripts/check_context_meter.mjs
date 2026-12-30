/**
 * 上下文占用迷你环纯逻辑检查（Node，无浏览器/后端）。
 */
import {
  CONTEXT_DANGER_PCT,
  CONTEXT_WARN_PCT,
  contextMeter,
  contextMeterTooltipLines,
  formatCacheRate,
  formatMeterTokens,
} from '../src/utils/contextMeter.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('上下文占用迷你环检查')

const base = {
  sent_estimate_tokens: 4000,
  token_budget: 16000,
  effective_history_messages: 12,
  history_max_messages: 20,
  summary_chars: 0,
  summary_covered_messages: 0,
  recent_runs: 0,
  recent_cache_hit_rate: null,
}
const ok = contextMeter(base)
check(
  '低占用：25% 且无警示（默认 Auto-compact at 90%）',
  ok.percent === 25 &&
    ok.level === 'ok' &&
    ok.warningText === '' &&
    ok.autoCompactAtPct === 90,
)
check(
  '默认阈值：warn 80% / danger 90%',
  CONTEXT_WARN_PCT === 0.8 && CONTEXT_DANGER_PCT === 0.9,
)
check(
  '文本展示：发送/预算',
  formatMeterTokens(ok.sent) === '4.0k' && formatMeterTokens(ok.budget) === '16.0k',
)

const warn = contextMeter({ ...base, sent_estimate_tokens: 12800 })
check(
  '默认 80% 进入 warn',
  warn.percent === 80 && warn.level === 'warn' && warn.warningText.includes('压缩'),
)
const danger = contextMeter({ ...base, sent_estimate_tokens: 15000 })
check(
  '默认 90% 进入 danger',
  danger.percent === 94 && danger.level === 'danger' && danger.warningText.includes('立即'),
)
const over = contextMeter({ ...base, sent_estimate_tokens: 40000 })
check(
  '超预算百分比封顶 100%，level 仍为 danger',
  over.percent === 100 && over.level === 'danger',
)
check('无预算（0）不报错', contextMeter({ ...base, token_budget: 0 }).percent === 0)
check('空统计返回 null', contextMeter(null) === null)

// 阈值可调：60% 时 warn 50% / danger 60%，颜色与阈值联动
const auto60 = { ...base, auto_compact_at_pct: 60 }
check(
  'Auto-compact at 60%：50% 进入 warn',
  contextMeter({ ...auto60, sent_estimate_tokens: 8000 }).level === 'warn',
)
check(
  'Auto-compact at 60%：60% 进入 danger 且提示含阈值',
  contextMeter({ ...auto60, sent_estimate_tokens: 9600 }).level === 'danger' &&
    contextMeter({ ...auto60, sent_estimate_tokens: 9600 }).warningText.includes('60%'),
)
check(
  'Auto-compact at 60%：44% 仍为 ok',
  contextMeter({ ...auto60, sent_estimate_tokens: 7000 }).level === 'ok',
)

const legacy = contextMeter({ estimated_tokens: 800, token_budget: 1000, message_count: 3 })
check(
  '旧字段回退（estimated_tokens / message_count）',
  legacy.sent === 800 && legacy.effectiveMessages === 3 && legacy.level === 'warn',
)

check('缓存命中率格式', formatCacheRate(0.842) === '84%' && formatCacheRate(null) === '—')
check('命中率边界钳制', formatCacheRate(1.5) === '100%' && formatCacheRate(-1) === '0%')

const rich = {
  ...base,
  sent_estimate_tokens: 9000,
  summary_chars: 320,
  summary_covered_messages: 8,
  recent_runs: 3,
  recent_cache_hit_rate: 0.9,
}
const lines = contextMeterTooltipLines(rich)
check(
  '悬浮提示简洁：占用一行 + 阈值一行',
  lines.length === 2 &&
    lines[0] === '已用 56% · 9.0k / 16.0k tokens' &&
    lines[1] === 'Auto-compact at 90%',
  lines.join(' | '),
)
const customLines = contextMeterTooltipLines({ ...rich, auto_compact_at_pct: 60 })
check(
  '悬浮提示随阈值变化',
  customLines.some((l) => l.includes('Auto-compact at 60%')),
)
check('空统计明细为空', contextMeterTooltipLines(null).length === 0)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')
