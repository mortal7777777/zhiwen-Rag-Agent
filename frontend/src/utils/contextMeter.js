/**
 * 上下文占用迷你环纯逻辑：复用 /agent/context 返回的 contextStats，
 * 计算占用百分比、警示等级（随 Auto-compact at 阈值联动）与悬浮简洁文案。
 * Node 自检：check_context_meter.mjs。
 */

export const CONTEXT_WARN_PCT = 0.8
export const CONTEXT_DANGER_PCT = 0.9
export const DEFAULT_AUTO_COMPACT_AT_PCT = 90

export function contextMeter(stats) {
  if (!stats || typeof stats !== 'object') return null
  const sentRaw = stats.sent_estimate_tokens ?? stats.estimated_tokens ?? 0
  const sent = Number(sentRaw) || 0
  const budget = Number(stats.token_budget) || 0
  const ratio = budget > 0 ? sent / budget : 0
  const percent = Math.max(0, Math.min(100, Math.round(ratio * 100)))
  const rawAuto = Number(stats.auto_compact_at_pct)
  const autoCompactAtPct =
    Number.isFinite(rawAuto) && rawAuto > 0
      ? Math.round(rawAuto)
      : DEFAULT_AUTO_COMPACT_AT_PCT
  // 达到阈值 → danger；阈值前 10 个百分点 → warn（默认 80% / 90%）
  const dangerAt = Math.min(1, autoCompactAtPct / 100)
  const warnAt = Math.min(CONTEXT_WARN_PCT, Math.max(0.05, dangerAt - 0.1))
  const level = ratio >= dangerAt ? 'danger' : ratio >= warnAt ? 'warn' : 'ok'
  const effectiveMessages = Number(
    stats.effective_history_messages ?? stats.message_count ?? 0,
  ) || 0
  const maxMessages = Number(stats.history_max_messages) || 0
  const summaryChars = Number(stats.summary_chars) || 0
  const summaryCovered = Number(stats.summary_covered_messages) || 0
  const recentRuns = Number(stats.recent_runs) || 0
  const cacheRate =
    stats.recent_cache_hit_rate == null ? null : Number(stats.recent_cache_hit_rate)
  return {
    sent,
    budget,
    ratio,
    percent,
    level,
    autoCompactAtPct,
    autoCompactTokens: Number(stats.history_high_water_tokens) || 0,
    effectiveMessages,
    maxMessages,
    summaryChars,
    summaryCovered,
    recentRuns,
    cacheRate: Number.isFinite(cacheRate) ? cacheRate : null,
    warningText:
      level === 'danger'
        ? `已达自动压缩阈值（${autoCompactAtPct}%），建议立即压缩`
        : level === 'warn'
          ? `上下文占用较高，接近 ${autoCompactAtPct}% 自动压缩阈值`
          : '',
  }
}

export function formatMeterTokens(n) {
  if (n == null || !Number.isFinite(Number(n))) return '-'
  const value = Number(n)
  if (value >= 1000000) return `${(value / 1000000).toFixed(1)}M`
  if (value >= 1000) return `${(value / 1000).toFixed(1)}k`
  return String(value)
}

/** 缓存命中率展示：0.842 → "84%"。 */
export function formatCacheRate(rate) {
  if (rate == null || !Number.isFinite(Number(rate))) return '—'
  return `${Math.round(Math.max(0, Math.min(1, Number(rate))) * 100)}%`
}

/** 悬浮简洁提示（迷你环 hover / 无插槽场景共用）：占用一行 + 阈值一行。 */
export function contextMeterTooltipLines(stats) {
  const meter = contextMeter(stats)
  if (!meter) return []
  const lines = [
    `已用 ${meter.percent}% · ${formatMeterTokens(meter.sent)} / ${formatMeterTokens(meter.budget)} tokens`,
  ]
  if (meter.autoCompactAtPct) {
    lines.push(`Auto-compact at ${meter.autoCompactAtPct}%`)
  }
  return lines
}
