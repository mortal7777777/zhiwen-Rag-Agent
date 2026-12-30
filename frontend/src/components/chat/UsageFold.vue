<template>
  <details class="usage-fold">
    <summary class="usage-fold-summary" :title="summary.title">
      <el-icon :size="12" class="usage-fold-icon"><DataLine /></el-icon>
      <span class="usage-fold-line">{{ summary.line }}</span>
      <span class="usage-fold-more">明细</span>
    </summary>
    <div class="usage-fold-body">
      <div class="usage-grid">
        <div class="usage-cell">
          <span class="usage-cell-label">用时</span>
          <span class="usage-cell-value">{{ formatDuration(usage.latencyMs) }}</span>
        </div>
        <div class="usage-cell">
          <span class="usage-cell-label">模型调用</span>
          <span class="usage-cell-value">{{ usage.llmCalls || '—' }} 次</span>
        </div>
        <div class="usage-cell">
          <span class="usage-cell-label">输入 tokens</span>
          <span class="usage-cell-value">{{ formatTokens(usage.input) }}</span>
        </div>
        <div class="usage-cell">
          <span class="usage-cell-label">输出 tokens</span>
          <span class="usage-cell-value">{{ formatTokens(usage.output) }}</span>
        </div>
        <div class="usage-cell">
          <span class="usage-cell-label">缓存命中</span>
          <span class="usage-cell-value">
            <template v-if="usage.hitRate != null">{{ usage.hitRate }}%（{{ formatTokens(usage.cacheHit) }}）</template>
            <template v-else>—</template>
          </span>
        </div>
        <div v-if="usage.model" class="usage-cell">
          <span class="usage-cell-label">模型</span>
          <span class="usage-cell-value usage-model" :title="usage.model">{{ usage.model }}</span>
        </div>
      </div>
      <div v-if="calls.length" class="usage-calls">
        <div class="usage-calls-head">逐次调用</div>
        <div v-for="call in calls" :key="call.index" class="usage-call-row">
          <span class="usage-call-no">#{{ call.index }}</span>
          <span>入 {{ formatTokens(call.input) }}</span>
          <span>出 {{ formatTokens(call.output) }}</span>
          <span v-if="call.cacheRate != null">缓存 {{ call.cacheRate }}%</span>
          <span v-if="call.latencyMs">耗时 {{ formatDuration(call.latencyMs) }}</span>
        </div>
      </div>
    </div>
  </details>
</template>

<script setup>
/**
 * 每轮用量折叠行（2026-12-18）：助手回答尾部一行摘要，可展开看明细/逐次调用。
 * 数据源：历史消息 run 字段（agent_runs.token_usage）或本轮 done 事件 run。
 */
import { computed } from 'vue'
import { DataLine } from '@element-plus/icons-vue'
import {
  extractUsage,
  formatDuration,
  formatTokens,
  summarizeCalls,
  summarizeUsageLine,
} from '../../utils/usageSummary.js'

const props = defineProps({
  run: { type: Object, required: true },
})

const usage = computed(() => extractUsage(props.run))
const summary = computed(() => {
  const s = summarizeUsageLine(props.run)
  return {
    line: s.line,
    title: [
      s.line,
      `缓存命中 ${formatTokens(s.cacheHit)} / 未命中 ${formatTokens(s.cacheMiss)}`,
      s.model ? `模型 ${s.model}` : '',
    ]
      .filter(Boolean)
      .join('\n'),
  }
})
const calls = computed(() => summarizeCalls(props.run))
</script>

<style scoped>
.usage-fold {
  margin-top: 6px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-card-2);
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.usage-fold-summary {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  cursor: pointer;
  list-style: none;
  user-select: none;
}

.usage-fold-summary::-webkit-details-marker {
  display: none;
}

.usage-fold-summary:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: -2px;
  border-radius: var(--radius-sm);
}

.usage-fold-icon {
  flex-shrink: 0;
  color: var(--primary-text);
}

.usage-fold-line {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  color: var(--text-2);
}

.usage-fold-more {
  flex-shrink: 0;
  color: var(--text-3);
}

.usage-fold[open] .usage-fold-more {
  color: var(--primary-text);
}

.usage-fold-body {
  padding: 6px 10px 10px;
  border-top: 1px dashed var(--border);
}

.usage-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
  gap: 8px;
}

.usage-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.usage-cell-label {
  color: var(--text-3);
}

.usage-cell-value {
  color: var(--text-1);
  font-family: var(--font-mono);
  font-size: var(--font-xs);
}

.usage-model {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.usage-calls {
  margin-top: 8px;
  padding-top: 6px;
  border-top: 1px dashed var(--border);
}

.usage-calls-head {
  color: var(--text-3);
  margin-bottom: 4px;
}

.usage-call-row {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  padding: 2px 0;
  font-family: var(--font-mono);
  color: var(--text-2);
}

.usage-call-no {
  color: var(--text-3);
}
</style>
