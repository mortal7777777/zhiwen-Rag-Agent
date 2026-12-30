<template>
  <div v-if="meter" class="ctx-meter" :class="[`is-${meter.level}`, { compacting }]">
    <el-tooltip placement="top" :show-after="120" :hide-after="100">
      <template #content>
        <div class="ctx-meter-tip">
          <div class="ctx-tip-main">上下文占用</div>
          <div v-for="line in tipLines" :key="line" class="ctx-tip-row">{{ line }}</div>
          <div class="ctx-tip-foot">点击在会话面板查看详情</div>
        </div>
      </template>
      <button
        type="button"
        class="ctx-ring-btn"
        :class="`is-${meter.level}`"
        :aria-label="ariaLabel"
        @click="emit('open')"
      >
        <svg class="ctx-ring" viewBox="0 0 24 24" aria-hidden="true">
          <circle class="ctx-ring-track" cx="12" cy="12" r="9" />
          <circle
            class="ctx-ring-value"
            cx="12"
            cy="12"
            r="9"
            :stroke-dasharray="ringCircumference"
            :stroke-dashoffset="ringOffset"
          />
        </svg>
        <span class="ctx-ring-pct" aria-hidden="true">{{ meter.percent }}%</span>
      </button>
    </el-tooltip>
  </div>
</template>

<script setup>
/**
 * 迷你上下文占用环（Claude 桌面端式）：嵌在输入区右下角。
 * 颜色随占用等级变化（正常主色 / 接近阈值警告 / 达阈值危险）；
 * hover 简洁显示占用；点击在右侧「会话面板 → 上下文」展开详情。
 */
import { computed } from 'vue'
import {
  contextMeter,
  contextMeterTooltipLines,
  formatMeterTokens,
} from '../../utils/contextMeter.js'

const ringRadius = 9
const ringCircumference = 2 * Math.PI * ringRadius

const props = defineProps({
  /** /agent/context 返回的统计对象 */
  stats: { type: Object, default: null },
  /** 压缩中：给环一点忙碌反馈 */
  compacting: { type: Boolean, default: false },
})

const emit = defineEmits(['open'])

const meter = computed(() => contextMeter(props.stats))
const tipLines = computed(() => contextMeterTooltipLines(props.stats))
const ringOffset = computed(() => {
  const pct = Math.max(0, Math.min(100, meter.value?.percent ?? 0))
  return ringCircumference * (1 - pct / 100)
})
const ariaLabel = computed(() => {
  const m = meter.value
  if (!m) return '上下文占用'
  return (
    `上下文占用 ${m.percent}%：发送 token ${formatMeterTokens(m.sent)} / ` +
    `${formatMeterTokens(m.budget)}，Auto-compact at ${m.autoCompactAtPct}%。` +
    `点击在会话面板查看详情`
  )
})
</script>

<style scoped>
.ctx-meter {
  flex: none;
  display: inline-flex;
  align-items: center;
}

.ctx-ring-btn {
  min-width: 28px;
  height: 28px;
  padding: 0 4px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--primary-text);
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease-out),
    color var(--dur-base) var(--ease-out);
}

.ctx-ring-btn:hover {
  background: var(--bg-hover);
}

.ctx-ring-btn:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.ctx-ring-btn.is-warn {
  color: var(--warning-text);
}

.ctx-ring-btn.is-danger {
  color: var(--danger-text);
}

.ctx-ring {
  width: 21px;
  height: 21px;
  transform: rotate(-90deg);
  overflow: visible;
}

.ctx-ring-track,
.ctx-ring-value {
  fill: none;
  stroke-width: 2.6;
}

.ctx-ring-track {
  stroke: var(--border-strong);
}

.ctx-ring-value {
  stroke: currentColor;
  stroke-linecap: round;
  transition: stroke-dashoffset var(--dur-base) var(--ease-out),
    stroke var(--dur-base) var(--ease-out);
}

.ctx-ring-pct {
  font-size: var(--font-2xs);
  line-height: 1;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
}

.ctx-ring-btn.is-warn .ctx-ring-pct {
  color: var(--warning-text);
}

.ctx-ring-btn.is-danger .ctx-ring-pct {
  color: var(--danger-text);
  font-weight: 600;
}

.ctx-meter.compacting .ctx-ring-btn {
  animation: ctx-ring-pulse 1s ease-in-out infinite;
}

@keyframes ctx-ring-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.45;
  }
}

.ctx-meter-tip {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 154px;
  font-size: var(--font-xs);
  line-height: 1.5;
}

.ctx-tip-main {
  font-weight: 600;
  margin-bottom: 1px;
}

/* 文字颜色继承 popper 的 --tooltip-fg（各主题的反相前景色），
   不能再用 --text-2/--text-3：在深色底上会变成看不清的暗灰。 */
.ctx-tip-row {
  color: inherit;
  opacity: 0.86;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.ctx-tip-foot {
  margin-top: 2px;
  color: inherit;
  opacity: 0.68;
  font-size: var(--font-2xs);
}
</style>
