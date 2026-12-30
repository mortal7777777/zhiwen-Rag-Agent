<template>
  <div class="async-error-bar" role="alert">
    <el-icon class="async-error-icon" :size="14"><WarningFilled /></el-icon>
    <span class="async-error-text">{{ message || '加载失败' }}</span>
    <el-button size="small" :loading="loading" @click="emit('retry')">重试</el-button>
  </div>
</template>

<script setup>
/**
 * 持久错误条：数据页 / 面板刷新失败时留在页面上（不只弹一次 toast），带重试入口。
 * 用法：<AsyncErrorBar v-if="error" :message="error" :loading="loading" @retry="reload" />
 */
import { WarningFilled } from '@element-plus/icons-vue'

defineProps({
  message: { type: String, default: '' },
  loading: { type: Boolean, default: false },
})
const emit = defineEmits(['retry'])
</script>

<style scoped>
.async-error-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  margin-bottom: 10px;
  border: 1px solid var(--danger-border);
  border-radius: var(--radius-sm);
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: var(--font-xs);
}

.async-error-icon {
  flex-shrink: 0;
}

.async-error-text {
  flex: 1 1 auto;
  min-width: 0;
  overflow-wrap: anywhere;
}
</style>
