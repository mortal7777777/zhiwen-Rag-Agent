<template>
  <div class="inspector-stack">
    <div class="ictx-actions">
      <el-button
        size="small"
        text
        :loading="loading"
        :disabled="loading"
        @click="emit('refresh')"
      >
        刷新
      </el-button>
      <el-button
        size="small"
        type="primary"
        plain
        :loading="compacting"
        :disabled="!stats || compacting || running"
        :title="compactTitle"
        @click="emit('compact')"
      >
        立即压缩
      </el-button>
    </div>

    <AsyncErrorBar
      v-if="error"
      :message="error"
      :loading="loading"
      @retry="emit('refresh')"
    />

    <template v-if="stats">
      <section class="ictx-section ictx-auto-section">
        <div class="ictx-row ictx-auto-row">
          <span class="ictx-label">上下文窗口</span>
          <el-select
            :model-value="contextWindowValue"
            class="ictx-auto-select"
            size="small"
            :loading="contextWindowSaving"
            :disabled="compacting || contextWindowSaving"
            aria-label="上下文窗口快捷设置"
            @change="onContextWindowChange"
          >
            <el-option
              v-for="winOpt in contextWindowOptions"
              :key="winOpt.value"
              :label="winOpt.label"
              :value="winOpt.value"
            />
          </el-select>
        </div>
        <div class="ictx-hint">
          Auto 按模板类别预算（受模型窗口 − 预留钳制）；固定档位直接作为历史预算。
          当前生效
          <span v-if="stats.token_budget">{{ fmt(stats.token_budget) }} tokens</span>
          <template v-if="stats.context_window">
            · 模型窗口 {{ fmt(stats.context_window) }}
          </template>
        </div>
        <div class="ictx-row ictx-auto-row">
          <span class="ictx-label">Auto-compact at</span>
          <el-select
            :model-value="autoCompactPct"
            class="ictx-auto-select"
            size="small"
            :loading="autoCompactSaving"
            :disabled="compacting || autoCompactSaving"
            aria-label="Auto-compact at 自动压缩阈值"
            @change="onAutoCompactChange"
          >
            <el-option
              v-for="pctOpt in autoCompactOptions"
              :key="pctOpt"
              :label="`${pctOpt}%`"
              :value="pctOpt"
            />
          </el-select>
        </div>
        <div class="ictx-hint">
          历史 token 预算达到该比例时自动压缩（工具循环中途与每轮开始前都会检查）
          并保留阈值约 80% 的近期消息<span
            v-if="stats.history_high_water_tokens"
          >（当前水位 {{ fmt(stats.history_high_water_tokens) }} tokens）</span>。
        </div>
      </section>

      <section v-if="view.hasData" class="ictx-section">
        <div class="ictx-title">
          构成估算
          <span class="ictx-est">估算</span>
          <span v-if="stats.compaction_would_trigger" class="ictx-warn">超过压缩水位</span>
        </div>
        <div class="ictx-stack">
          <i
            v-for="cat in categories.filter((c) => c.tokens > 0)"
            :key="cat.key"
            :class="['ictx-seg', cat.key]"
            :style="{ width: pct(cat.tokens) }"
            :title="`${cat.label}：${fmt(cat.tokens)}`"
          />
        </div>
        <div class="ictx-legend">
          <div v-for="cat in categories" :key="cat.key" class="ictx-legend-item">
            <div class="ictx-legend-row">
              <span :class="['ictx-dot', cat.key]"></span>
              <span class="ictx-legend-label" :title="cat.hint">{{ cat.label }}</span>
              <span class="ictx-legend-val">{{ fmt(cat.tokens) }} · {{ pct(cat.tokens) }}</span>
            </div>
            <div v-if="cat.sub" class="ictx-legend-sub">{{ cat.sub }}</div>
            <div v-if="cat.roles && cat.roles.length" class="ictx-kinds">
              <div v-for="role in cat.roles" :key="role.key" class="ictx-kind-row">
                <span class="ictx-kind-label">{{ role.label }}</span>
                <span class="ictx-kind-val">
                  {{ role.messages }} 条 · {{ fmt(role.tokens) }}
                </span>
              </div>
            </div>
            <div v-if="cat.kinds && cat.kinds.length" class="ictx-kinds">
              <div v-for="kind in cat.kinds" :key="kind.key" class="ictx-kind-row">
                <span class="ictx-kind-label">{{ kind.label }}</span>
                <span class="ictx-kind-val">
                  {{ fmt(kind.tokens) }}<template v-if="kind.messages > 1"> · {{ kind.messages }} 条</template>
                </span>
              </div>
            </div>
          </div>
        </div>
        <div class="ictx-budget">
          估算合计 {{ fmt(total) }}
          <template v-if="stats.context_window">
            · 占模型窗口 {{ windowPct }}%（{{ fmt(stats.context_window) }}）
          </template>
        </div>
        <div class="ictx-hint">
          按字符估算：system/tools/技能/文档清单取最近一次运行遥测，非精确分词
        </div>
      </section>

      <section class="ictx-section">
        <div class="ictx-row">
          <span class="ictx-label">历史消息</span>
          <span class="ictx-value">
            {{ effectiveMessages }} / {{ stats.history_max_messages ?? '—' }}
          </span>
        </div>
        <div class="ictx-bar">
          <i :style="{ width: barPct(effectiveMessages, highWater) }" />
        </div>
        <div class="ictx-row">
          <span class="ictx-label">发送 token</span>
          <span class="ictx-value">
            {{ fmt(sentTokens) }} / {{ fmt(stats.token_budget) }}
            <span v-if="trimmedLabel" class="ictx-sub">（{{ trimmedLabel }}）</span>
          </span>
        </div>
        <div class="ictx-bar">
          <i :style="{ width: barPct(sentTokens, stats.token_budget) }" />
        </div>
        <div class="ictx-row" v-if="stats.history_high_water_tokens">
          <span class="ictx-label">压缩水位</span>
          <span class="ictx-value">
            {{ fmt(stats.history_high_water_tokens) }} token ·
            {{ stats.history_high_water_messages ?? highWater }} 条
          </span>
        </div>
        <div class="ictx-row" v-if="stats.budget_source">
          <span class="ictx-label">预算来源</span>
          <span class="ictx-value">{{ stats.budget_source }}</span>
        </div>
        <div class="ictx-row" v-if="stats.context_window">
          <span class="ictx-label">模型窗口</span>
          <span class="ictx-value">
            {{ fmt(stats.context_window) }}
            <span v-if="stats.context_ceiling" class="ictx-sub">
              （历史可用上限 {{ fmt(stats.context_ceiling) }}）
            </span>
          </span>
        </div>
      </section>

      <section class="ictx-section">
        <div class="ictx-row">
          <span class="ictx-label">滚动摘要</span>
          <span class="ictx-value">
            <template v-if="stats.summary_chars">
              {{ stats.summary_chars }} 字
              <template v-if="stats.summary_covered_messages">
                · 覆盖 {{ stats.summary_covered_messages }} 条
              </template>
            </template>
            <template v-else>未生成</template>
          </span>
        </div>
        <div class="ictx-row">
          <span class="ictx-label">缓存命中率</span>
          <span class="ictx-value">
            {{ hitRateText }}
            <span v-if="stats.recent_runs" class="ictx-sub">
              （近 {{ stats.recent_runs }} 次运行）
            </span>
          </span>
        </div>
        <div v-if="stats.recent_cache_hit_tokens != null" class="ictx-row">
          <span class="ictx-label">缓存明细</span>
          <span class="ictx-value">
            命中 {{ fmt(stats.recent_cache_hit_tokens) }} · 未命中
            {{ fmt(stats.recent_cache_miss_tokens) }}
          </span>
        </div>
        <div v-if="stats.last_run" class="ictx-row">
          <span class="ictx-label">最近运行</span>
          <span class="ictx-value" :title="lastRunTitle">
            <template v-if="stats.last_run.model">{{ stats.last_run.model }} · </template>
            {{ stats.last_run.llm_calls }} 次调用 · 输入 {{ fmt(stats.last_run.prompt_tokens) }}
            / 输出 {{ fmt(stats.last_run.completion_tokens) }}
            <template v-if="stats.last_run.cache_hit_rate != null">
              · 缓存 {{ Math.round(stats.last_run.cache_hit_rate * 100) }}%
            </template>
          </span>
        </div>
      </section>
    </template>
    <div v-else-if="loading" class="ictx-skeleton">
      <el-skeleton :rows="4" animated />
    </div>
    <div v-else class="inspector-empty">暂无统计数据</div>
  </div>
</template>

<script setup>
/** 上下文页签：分项构成（系统/工具/技能/文档清单/注入按类/历史按角色）+ 窗口预算 + 缓存。 */
import { computed } from 'vue'
import AsyncErrorBar from '../../AsyncErrorBar.vue'
import { buildContextBreakdownView } from '../../../composables/useInspectorModel'

const props = defineProps({
  stats: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  error: { type: String, default: '' },
  compacting: { type: Boolean, default: false },
  autoCompactSaving: { type: Boolean, default: false },
  contextWindowSaving: { type: Boolean, default: false },
  running: { type: Boolean, default: false },
})
const emit = defineEmits(['refresh', 'compact', 'auto-compact', 'context-window'])

const CONTEXT_WINDOW_PRESETS = [
  { label: 'Auto', value: 0 },
  { label: '300K', value: 300000 },
  { label: '400K', value: 400000 },
  { label: '500K', value: 500000 },
  { label: '1M', value: 1000000 },
]
const contextWindowValue = computed(() => {
  const raw = Number(props.stats?.context_budget_override)
  return Number.isFinite(raw) && raw > 0 ? Math.round(raw) : 0
})
const contextWindowOptions = computed(() => {
  const cur = contextWindowValue.value
  if (CONTEXT_WINDOW_PRESETS.some((opt) => opt.value === cur)) {
    return CONTEXT_WINDOW_PRESETS
  }
  return [...CONTEXT_WINDOW_PRESETS, { label: fmt(cur), value: cur }]
})
function onContextWindowChange(value) {
  const tokens = Number(value)
  if (Number.isFinite(tokens) && tokens >= 0) emit('context-window', tokens)
}

const autoCompactPct = computed(() => {
  const raw = Number(props.stats?.auto_compact_at_pct)
  return Number.isFinite(raw) && raw > 0 ? Math.round(raw) : 90
})
const autoCompactOptions = computed(() => {
  const base = [50, 60, 70, 80, 90, 95]
  const cur = autoCompactPct.value
  return base.includes(cur) ? base : [...base, cur].sort((a, b) => a - b)
})
function onAutoCompactChange(value) {
  const pct = Number(value)
  if (Number.isFinite(pct)) emit('auto-compact', pct)
}

const view = computed(() => buildContextBreakdownView(props.stats))
const categories = computed(() => view.value.categories)
const total = computed(() => view.value.total)

const effectiveMessages = computed(
  () => props.stats?.effective_history_messages ?? props.stats?.message_count ?? 0,
)
const sentTokens = computed(
  () => props.stats?.sent_estimate_tokens ?? props.stats?.estimated_tokens ?? 0,
)
const highWater = computed(
  () => props.stats?.history_high_water_messages ?? props.stats?.history_max_messages ?? 1,
)
const windowPct = computed(() => {
  const modelWindow = Number(props.stats?.context_window || 0)
  if (!modelWindow) return 0
  return Math.min(100, Math.round((total.value / modelWindow) * 100))
})
const trimmedLabel = computed(() => {
  const msgs = Number(props.stats?.trimmed_messages || 0)
  const tokens = Number(props.stats?.trimmed_tokens || 0)
  const parts = []
  if (msgs > 0) parts.push(`已裁 ${msgs} 条`)
  if (tokens > 0) parts.push(`已裁 ${fmt(tokens)} token`)
  return parts.join(' / ')
})
const hitRateText = computed(() => {
  const rate = props.stats?.recent_cache_hit_rate
  return rate != null ? `${Math.round(rate * 100)}%` : '—'
})
const compactTitle = computed(() => {
  if (props.running) return '会话正在运行，完成或停止后再压缩'
  if (props.loading) return '统计加载中'
  if (!props.stats) return '暂无统计数据'
  return '把较早的消息并入滚动摘要（需要一次模型调用，会改写发送窗口）'
})
const lastRunTitle = computed(() => {
  const run = props.stats?.last_run
  if (!run) return ''
  const parts = []
  if (run.status) parts.push(`状态 ${run.status}`)
  if (run.created_at) parts.push(`时间 ${String(run.created_at).replace('T', ' ').slice(0, 19)}`)
  if (run.aux_llm_calls) parts.push(`辅助调用 ${run.aux_llm_calls} 次`)
  return parts.join(' · ')
})

function pct(tokens) {
  if (!total.value || !tokens) return '0%'
  return `${Math.max(1, Math.round((tokens / total.value) * 100))}%`
}

function barPct(cur, cap) {
  if (!cap) return '0%'
  return `${Math.min(100, Math.round((cur / cap) * 100))}%`
}

function fmt(n) {
  if (n == null) return '—'
  if (n >= 1000000) return `${(n / 1000000).toFixed(1)}M`
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`
  return String(n)
}
</script>

<style scoped>
.ictx-skeleton {
  padding: 4px 0;
}

.ictx-auto-row {
  min-height: 28px;
}

.ictx-auto-section {
  gap: 4px;
}

.ictx-auto-select {
  width: 82px;
}

.ictx-auto-select :deep(.el-select__wrapper) {
  min-height: 26px;
  padding: 2px 8px;
  font-size: var(--font-xs);
}
</style>
