<template>
  <div class="error-card" :class="`tone-${info.tone || 'danger'}`" role="alert">
    <div class="error-card-head">
      <el-icon :size="15" class="error-card-icon"><WarningFilled /></el-icon>
      <span class="error-card-title">{{ info.title }}</span>
      <span class="error-card-tag">{{ categoryLabel }}</span>
    </div>
    <div class="error-card-reason">{{ info.reason }}</div>
    <details v-if="info.detail" class="error-card-detail">
      <summary>原始错误信息</summary>
      <pre>{{ info.detail }}</pre>
    </details>
    <div class="error-card-actions">
      <el-button
        v-for="action in info.actions"
        :key="action.id"
        size="small"
        :type="action.id === 'retry' ? 'primary' : 'default'"
        :plain="action.id !== 'retry'"
        @click="emit('action', action)"
      >
        {{ action.label }}
      </el-button>
    </div>
  </div>
</template>

<script setup>
/**
 * 对话失败卡片（2026-12-18）：替代原始「请求失败：…」文本。
 * 纯展示：分类与动作列表由 utils/errorCard.js 的 classifyError 计算，
 * 点击动作发 `action({id,label,target?})`，实际处理留在 ChatView。
 */
import { computed } from 'vue'
import { WarningFilled } from '@element-plus/icons-vue'

const props = defineProps({
  info: { type: Object, required: true },
})
const emit = defineEmits(['action'])

const CATEGORY_LABELS = {
  rate_limit: '限流',
  quota: '额度',
  network: '网络',
  config: '配置',
  context: '上下文',
  other: '其他',
}
const categoryLabel = computed(() => CATEGORY_LABELS[props.info?.category] || '失败')
</script>

<style scoped>
.error-card {
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--danger-border);
  background: var(--danger-bg);
  color: var(--text-1);
}

.error-card.tone-warning {
  border-color: var(--warning-border, var(--warning));
  background: var(--warning-bg);
}

.error-card-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: var(--font-sm);
  font-weight: 600;
}

.error-card-icon {
  color: var(--danger-text);
  flex-shrink: 0;
}

.error-card.tone-warning .error-card-icon {
  color: var(--warning-text);
}

.error-card-title {
  color: var(--text-1);
}

.error-card-tag {
  margin-left: auto;
  padding: 1px 8px;
  border-radius: var(--radius-pill);
  background: var(--bg-card-2);
  border: 1px solid var(--border);
  color: var(--text-3);
  font-size: var(--font-2xs);
  font-weight: 400;
}

.error-card-reason {
  margin-top: 6px;
  font-size: var(--font-xs);
  line-height: 1.55;
  color: var(--text-2);
}

.error-card-detail {
  margin-top: 6px;
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.error-card-detail summary {
  cursor: pointer;
  user-select: none;
}

.error-card-detail pre {
  margin: 6px 0 0;
  padding: 8px 10px;
  max-height: 160px;
  overflow: auto;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-card-2);
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
  white-space: pre-wrap;
  word-break: break-word;
}

.error-card-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}
</style>
