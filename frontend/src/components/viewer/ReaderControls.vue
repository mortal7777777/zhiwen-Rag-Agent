<template>
  <div class="reader-controls" role="group" aria-label="阅读设置">
    <div class="rc-themes" role="group" aria-label="纸张主题">
      <button
        v-for="t in READER_THEMES"
        :key="t.value"
        type="button"
        :class="['rc-btn', { active: prefs.theme === t.value }]"
        :aria-pressed="prefs.theme === t.value"
        @click="prefs.theme = t.value"
      >
        {{ t.label }}
      </button>
    </div>
    <span class="rc-sep" />
    <template v-if="mode === 'pdf'">
      <el-tooltip content="缩小" placement="top" :show-after="600">
        <button type="button" class="rc-btn rc-icon" :disabled="!canZoomOut" @click="$emit('zoom-out')">
          A−
        </button>
      </el-tooltip>
      <span class="rc-font">{{ zoomLabel }}</span>
      <el-tooltip content="放大" placement="top" :show-after="600">
        <button type="button" class="rc-btn rc-icon" :disabled="!canZoomIn" @click="$emit('zoom-in')">
          A+
        </button>
      </el-tooltip>
    </template>
    <template v-else-if="mode === 'docx'">
      <el-tooltip content="缩小页面" placement="top" :show-after="600">
        <button type="button" class="rc-btn rc-icon" :disabled="docxIndex <= 0" @click="bumpDocxZoom(-1)">
          A−
        </button>
      </el-tooltip>
      <span class="rc-font">{{ Math.round(prefs.docxZoom * 100) }}</span>
      <el-tooltip content="放大页面" placement="top" :show-after="600">
        <button
          type="button"
          class="rc-btn rc-icon"
          :disabled="docxIndex >= DOCX_ZOOMS.length - 1"
          @click="bumpDocxZoom(1)"
        >
          A+
        </button>
      </el-tooltip>
    </template>
    <template v-else>
      <el-tooltip content="缩小字号" placement="top" :show-after="600">
        <button type="button" class="rc-btn rc-icon" :disabled="prefs.fontSize <= 14" @click="bumpFont(-1)">
          A−
        </button>
      </el-tooltip>
      <span class="rc-font">{{ prefs.fontSize }}</span>
      <el-tooltip content="放大字号" placement="top" :show-after="600">
        <button type="button" class="rc-btn rc-icon" :disabled="prefs.fontSize >= 24" @click="bumpFont(1)">
          A+
        </button>
      </el-tooltip>
      <div class="rc-typo" title="行距（拖动调整，实时生效）">
        <span class="rc-typo-label">行距</span>
        <el-slider
          v-model="prefs.lineHeight"
          class="rc-slider"
          size="small"
          :min="LINE_HEIGHT_RANGE.min"
          :max="LINE_HEIGHT_RANGE.max"
          :step="LINE_HEIGHT_RANGE.step"
          :show-tooltip="false"
        />
        <span class="rc-typo-value">{{ Number(prefs.lineHeight).toFixed(1) }}</span>
      </div>
      <div class="rc-typo" title="版心宽度（px，拖动调整，实时生效）">
        <span class="rc-typo-label">版心</span>
        <el-slider
          v-model="prefs.maxWidth"
          class="rc-slider"
          size="small"
          :min="MAX_WIDTH_RANGE.min"
          :max="MAX_WIDTH_RANGE.max"
          :step="MAX_WIDTH_RANGE.step"
          :show-tooltip="false"
        />
        <span class="rc-typo-value">{{ prefs.maxWidth }}</span>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import {
  DOCX_ZOOMS,
  LINE_HEIGHT_RANGE,
  MAX_WIDTH_RANGE,
  READER_THEMES,
  useReaderPrefs,
} from '../../composables/useReaderPrefs'

defineProps({
  // text | epub | docx | pdf：四种查看器共用同一套控件，缩放语义随模式变化
  mode: { type: String, default: 'text' },
  // PDF 缩放由 PdfViewer 持有：显示文本与上下限通过 props/emit 传入传出
  zoomLabel: { type: String, default: '—' },
  canZoomIn: { type: Boolean, default: false },
  canZoomOut: { type: Boolean, default: false },
})

defineEmits(['zoom-in', 'zoom-out'])

const prefs = useReaderPrefs()

function bumpFont(delta) {
  prefs.fontSize = Math.min(24, Math.max(14, Number(prefs.fontSize) + delta))
}

// DOCX：A−/A+ 在固定缩放档位之间切换（0.6 → 1.5）
const docxIndex = computed(() => {
  const steps = DOCX_ZOOMS.map((o) => o.value)
  let best = 0
  for (let i = 0; i < steps.length; i += 1) {
    if (Math.abs(steps[i] - Number(prefs.docxZoom)) < Math.abs(steps[best] - Number(prefs.docxZoom))) {
      best = i
    }
  }
  return best
})

function bumpDocxZoom(delta) {
  const next = Math.min(DOCX_ZOOMS.length - 1, Math.max(0, docxIndex.value + delta))
  prefs.docxZoom = DOCX_ZOOMS[next].value
}
</script>

<style scoped>
.reader-controls {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  min-width: 0;
}

.rc-themes {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  border-radius: var(--radius-sm);
  background: var(--bg-hover);
}

.rc-btn {
  border: none;
  background: transparent;
  color: var(--text-3);
  font: inherit;
  font-size: var(--font-xs);
  line-height: 1.4;
  padding: 2px 7px;
  border-radius: calc(var(--radius-sm) - 2px);
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease-out), color var(--dur-fast) var(--ease-out);
}

.rc-btn:hover:not(:disabled) {
  color: var(--primary-text);
  background: var(--bg-card-2);
}

.rc-btn.active {
  color: var(--primary-text);
  background: var(--bg-card);
  box-shadow: var(--shadow-soft);
}

.rc-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.rc-icon {
  font-family: var(--font-mono);
  min-width: 28px;
}

.rc-font {
  min-width: 24px;
  text-align: center;
  font-size: var(--font-2xs);
  color: var(--text-3);
  font-family: var(--font-mono);
}

.rc-sep {
  width: 1px;
  height: 14px;
  margin: 0 2px;
  background: var(--border);
}

/* 行距 / 版心：拖动条 + 实时数值（可重排格式专用，PDF/DOCX 固定版式不适用）。
   flex:none 防止窄窗格里被压成 0 宽——空间不足时整组换行。 */
.rc-typo {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  min-width: 0;
  flex: none;
}

.rc-typo-label {
  flex: none;
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.rc-slider {
  flex: none;
  width: 88px;
  margin: 0 2px;
}

.rc-typo-value {
  flex: none;
  min-width: 30px;
  text-align: center;
  font-size: var(--font-2xs);
  font-family: var(--font-mono);
  color: var(--text-3);
}
</style>
