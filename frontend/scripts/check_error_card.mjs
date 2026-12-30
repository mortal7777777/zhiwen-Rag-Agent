/**
 * 错误卡片分类检查（Node，无浏览器/后端）：六类错误 + 动作映射 + 历史正文提取。
 */
import {
  ERROR_ACTION_LABELS,
  ERROR_CATEGORY_META,
  classifyError,
  classifyErrorCategory,
  extractFailureDetail,
} from '../src/utils/errorCard.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('错误卡片检查')

check(
  '类别全集',
  Object.keys(ERROR_CATEGORY_META).join(',') ===
    'rate_limit,quota,network,config,context,other',
)
check('429 状态码 → 限流', classifyErrorCategory({ status: 429 }) === 'rate_limit')
check('rate limit 文案 → 限流', classifyErrorCategory('Rate limit reached') === 'rate_limit')
check('402 预算 → 额度', classifyErrorCategory({ status: 402, code: 'cost_budget_exceeded' }) === 'quota')
check('insufficient_quota → 额度', classifyErrorCategory('Error: insufficient_quota') === 'quota')
check('余额不足 → 额度', classifyErrorCategory('账户余额不足') === 'quota')
check('fetch failed → 网络', classifyErrorCategory('TypeError: fetch failed') === 'network')
check('WinError 代理 → 网络', classifyErrorCategory('WinError 10060 代理连接失败') === 'network')
check('timeout → 网络', classifyErrorCategory('Request timed out') === 'network')
check('401 → 配置', classifyErrorCategory({ status: 401, message: 'Unauthorized' }) === 'config')
check('invalid api key → 配置', classifyErrorCategory('Invalid API key provided') === 'config')
check('model not found → 配置', classifyErrorCategory('model_not_found: gpt-x') === 'config')
check('context length → 上下文', classifyErrorCategory('maximum context length exceeded') === 'context')
check('上下文超限（中文）→ 上下文', classifyErrorCategory('上下文超出模型上限') === 'context')
check('空正文降级 → 其他', classifyErrorCategory({ code: 'empty_answer', message: '本轮未产出正文' }) === 'other')
check('未知错误 → 其他', classifyErrorCategory('boom') === 'other')

const rate = classifyError({ message: '429 too many requests' })
check('限流卡片动作含重试+切换供应商', rate.actions.some((a) => a.id === 'retry') && rate.actions.some((a) => a.id === 'switch_provider'))
check('动作标签齐全', rate.actions.every((a) => a.label === ERROR_ACTION_LABELS[a.id]))
const quota = classifyError({ status: 402, message: 'cost_budget_exceeded' })
check(
  '额度卡片：打开设置跳到维护页',
  quota.actions.find((a) => a.id === 'open_settings')?.target === 'maintenance',
)
const net = classifyError('ECONNREFUSED 127.0.0.1:8000')
check(
  '网络卡片含检查网络与查看日志',
  net.actions.some((a) => a.id === 'check_network') && net.actions.some((a) => a.id === 'view_logs'),
)
const cfg = classifyError({ status: 401, message: 'invalid api key' })
check(
  '配置卡片：打开设置跳到模型页',
  cfg.actions.find((a) => a.id === 'open_settings')?.target === 'models',
)
check('详情保留原文', cfg.detail === 'invalid api key')

check('历史正文提取详情', extractFailureDetail('请求失败：HTTP 500') === 'HTTP 500')
check('非失败正文原样返回', extractFailureDetail('正常回答') === '正常回答')

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')
