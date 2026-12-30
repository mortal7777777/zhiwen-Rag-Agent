/**
 * 每轮用量/耗时摘要（纯函数，Node 可测）：数据来自 agent_runs.token_usage
 * （或 done 事件附带的 run 摘要）。
 *
 * token_usage 字段口径（与后端 tracing.py 一致）：
 * - llm_calls / prompt_tokens / completion_tokens / cache_hit_tokens / cache_miss_tokens
 * - calls: [{in, out, read, t_ms}] 逐次 LLM 调用遥测
 * - model: 本轮实际使用的模型名
 */

function num(value) {
  const n = Number(value)
  return Number.isFinite(n) && n > 0 ? n : 0
}

export function extractUsage(run) {
  const usage = run?.token_usage && typeof run.token_usage === 'object'
    ? run.token_usage
    : {}
  const input = num(usage.prompt_tokens || usage.input_tokens)
  const output = num(usage.completion_tokens || usage.output_tokens)
  let hit = num(usage.cache_hit_tokens || usage.prompt_cache_hit_tokens)
  let miss = num(usage.cache_miss_tokens || usage.prompt_cache_miss_tokens)
  if (!hit && !miss && input) miss = input
  const cacheTotal = hit + miss
  const hitRate = cacheTotal > 0 ? Math.round((hit / cacheTotal) * 100) : null
  const calls = Array.isArray(usage.calls) ? usage.calls : []
  const llmCalls = num(usage.llm_calls) || calls.length
  const latencyMs = num(run?.latency_ms ?? usage.latency_ms)
  return {
    latencyMs,
    llmCalls,
    input,
    output,
    cacheHit: hit,
    cacheMiss: miss,
    hitRate,
    model: String(usage.model || ''),
    calls,
    status: String(run?.status || 'ok'),
  }
}

export function formatDuration(ms) {
  const n = num(ms)
  if (!n) return '—'
  if (n < 1000) return `${Math.round(n)}ms`
  if (n < 60000) return `${(n / 1000).toFixed(1)}s`
  const minutes = Math.floor(n / 60000)
  const seconds = Math.round((n % 60000) / 1000)
  return `${minutes}m ${seconds}s`
}

export function formatTokens(value) {
  const n = num(value)
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 10000) return `${(n / 1000).toFixed(1)}k`
  if (n >= 1000) return `${(n / 1000).toFixed(2)}k`
  return String(n)
}

/** 折叠行一行文案：用时 · 调用次数 · 入/出 tokens · 缓存命中率。 */
export function summarizeUsageLine(run) {
  const u = extractUsage(run)
  const callsText = u.llmCalls ? `${u.llmCalls} 次调用` : '调用次数未知'
  const cacheText = u.hitRate == null ? '缓存 —' : `缓存命中 ${u.hitRate}%`
  const line = [
    `用时 ${formatDuration(u.latencyMs)}`,
    callsText,
    `入 ${formatTokens(u.input)} / 出 ${formatTokens(u.output)} tokens`,
    cacheText,
  ].join(' · ')
  return { ...u, line, callsText, cacheText }
}

/** 展开后的明细行（逐次调用）。 */
export function summarizeCalls(run) {
  const u = extractUsage(run)
  return u.calls.map((call, index) => {
    const input = num(call.in ?? call.input)
    const output = num(call.out ?? call.output)
    const read = num(call.read ?? call.cache_read)
    return {
      index: index + 1,
      input,
      output,
      cacheRead: read,
      cacheRate: input > 0 ? Math.round((read / input) * 100) : null,
      latencyMs: num(call.t_ms ?? call.latency_ms),
    }
  })
}
