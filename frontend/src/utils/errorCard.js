/**
 * 对话失败卡片：把错误文本/状态码/错误码分类成「原因 + 一键动作」（纯函数，Node 可测）。
 *
 * 类别：rate_limit（429 限流）、quota（额度/预算不足）、network（网络/代理）、
 * config（配置错误：key/base_url/model）、context（上下文超限）、other（其他）。
 * 动作 id：retry（重新生成）、switch_provider、check_network、open_settings、view_logs。
 */

export const ERROR_CATEGORY_META = {
  rate_limit: {
    key: 'rate_limit',
    title: '请求被限流（429）',
    tone: 'warning',
    reason: '供应商限流或并发过高，稍后重试即可；持续出现可切换供应商或降低并发。',
  },
  quota: {
    key: 'quota',
    title: '额度或预算不足',
    tone: 'danger',
    reason: '账户余额/额度不足、账单需要续费，或已触发本月成本预算拦截。',
  },
  network: {
    key: 'network',
    title: '网络或代理异常',
    tone: 'danger',
    reason: '无法连接模型服务：请检查网络、系统代理或供应商地址（base_url）是否可达。',
  },
  config: {
    key: 'config',
    title: '模型配置错误',
    tone: 'danger',
    reason: 'API Key 无效/缺失，或 base_url、模型名配置有误；请到设置检查当前供应商。',
  },
  context: {
    key: 'context',
    title: '上下文超出模型上限',
    tone: 'warning',
    reason: '本轮消息加上历史/附件超过模型上下文窗口：先压缩会话或精简附件后重试。',
  },
  other: {
    key: 'other',
    title: '生成失败',
    tone: 'danger',
    reason: '请求未能完成，可重试；若反复出现请查看日志或切换供应商。',
  },
}

export const ERROR_ACTION_LABELS = {
  retry: '重试',
  switch_provider: '切换供应商',
  check_network: '检查网络/代理',
  open_settings: '打开设置',
  view_logs: '查看日志',
}

const CATEGORY_ACTIONS = {
  rate_limit: ['retry', 'switch_provider'],
  quota: ['switch_provider', 'open_settings'],
  network: ['retry', 'check_network', 'view_logs'],
  config: ['open_settings', 'switch_provider', 'view_logs'],
  context: ['retry', 'open_settings'],
  other: ['retry', 'view_logs'],
}

/** 打开设置时默认跳转的页签（quota → 维护/成本预算；context → 记忆/上下文）。 */
const CATEGORY_SETTINGS_TAB = {
  quota: 'maintenance',
  context: 'memory',
  config: 'models',
  rate_limit: 'models',
  other: 'maintenance',
}

function normText(value) {
  if (value == null) return ''
  if (typeof value === 'object') {
    if (value.message) return normText(value.message)
    try {
      return JSON.stringify(value)
    } catch {
      return ''
    }
  }
  return String(value)
}

/** 从历史消息正文（「请求失败：…」）里提取原始错误详情。 */
export function extractFailureDetail(content) {
  const text = String(content || '').trim()
  const match = text.match(/^(?:请求失败|恢复失败|续跑失败)[：:]\s*([\s\S]*)$/)
  return (match ? match[1] : text).trim()
}

/** 识别错误类别（返回 category key）。 */
export function classifyErrorCategory(input) {
  const err = typeof input === 'object' && input !== null ? input : { message: input }
  const message = normText(err.message || err.detail || '')
  const code = String(err.code || err.kind || '').toLowerCase()
  const status = Number(err.status || err.status_code || 0) || 0
  const text = `${message} ${code}`.toLowerCase()

  if (
    status === 429 ||
    /rate[_ -]?limit|too many requests|429|限流|请求过于频繁/.test(text)
  ) {
    // 413/请求过大 不是限流
    if (!/request too large|payload too large/.test(text)) return 'rate_limit'
  }
  if (
    status === 402 ||
    /insufficient_quota|insufficient balance|quota|billing|余额|额度|欠费|cost_budget|预算/.test(
      text,
    )
  ) {
    return 'quota'
  }
  if (
    /context[_ -]?length|context window|maximum context|max_tokens|token limit|too many tokens|reduce the length|prompt is too long|上下文.{0,6}(超|上限|过长)|超出.{0,6}上下文/.test(
      text,
    )
  ) {
    return 'context'
  }
  if (
    status === 401 ||
    status === 403 ||
    /api[_ -]?key|invalid_api_key|unauthorized|authentication|invalid.{0,10}model|model[_ -]?not[_ -]?found|base_url|base url|no provider|未配置供应商|缺少.{0,6}key|401|403|认证失败/.test(
      text,
    )
  ) {
    return 'config'
  }
  if (
    err.status === 0 ||
    /network|fetch failed|failed to fetch|proxy|timeout|timed out|econn|enotfound|eai_again|winerror|socket|连接|代理|证书|certificate|ssl|dns|不可达|unreachable/.test(
      text,
    )
  ) {
    return 'network'
  }
  return 'other'
}

/**
 * 把错误输入（字符串 / Error / {message, code, status}）分类成可渲染卡片数据。
 * 返回 { category, title, tone, reason, detail, actions: [{id, label, target?}] }
 */
export function classifyError(input) {
  const err = typeof input === 'object' && input !== null ? input : { message: input }
  const category = classifyErrorCategory(err)
  const meta = ERROR_CATEGORY_META[category] || ERROR_CATEGORY_META.other
  const detail = normText(err.message || err.detail || '').trim()
  const actions = (CATEGORY_ACTIONS[category] || CATEGORY_ACTIONS.other).map((id) => ({
    id,
    label: ERROR_ACTION_LABELS[id] || id,
    ...(id === 'open_settings'
      ? { target: CATEGORY_SETTINGS_TAB[category] || 'models' }
      : {}),
  }))
  return {
    category: meta.key,
    title: meta.title,
    tone: meta.tone,
    reason: meta.reason,
    detail,
    actions,
  }
}
