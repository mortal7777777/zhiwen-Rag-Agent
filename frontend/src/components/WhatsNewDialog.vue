<template>
  <el-dialog
    :model-value="modelValue"
    class="whats-new-dialog"
    width="min(640px, calc(100vw - 24px))"
    align-center
    :show-close="false"
    @update:model-value="onVisibleChange"
  >
    <div v-if="entry" class="whats-new-card">
      <header class="whats-new-head">
        <div>
          <div class="whats-new-eyebrow">What's New · 更新内容</div>
          <h2 class="whats-new-title">v{{ entry.version }} 已更新</h2>
        </div>
        <button
          type="button"
          class="whats-new-close"
          aria-label="关闭更新说明"
          @click="dismiss"
        >
          ×
        </button>
      </header>
      <div class="whats-new-body">
        <MarkdownContent :content="entry.body" />
      </div>
      <footer class="whats-new-foot">
        <a
          class="whats-new-link"
          :href="CHANGELOG_URL"
          target="_blank"
          rel="noopener noreferrer"
        >
          在 GitHub 查看完整更新日志
        </a>
        <el-button type="primary" size="small" @click="dismiss">知道了</el-button>
      </footer>
    </div>
  </el-dialog>
</template>

<script setup>
/**
 * 更新后首次启动的 What's New 弹窗（C1）。
 * 内容由 App.vue 从打包的 CHANGELOG.md 解析后传入（MarkdownContent 渲染）。
 */
import MarkdownContent from './MarkdownContent.vue'
import { CHANGELOG_URL } from '../utils/whatsNew.js'

defineProps({
  modelValue: { type: Boolean, default: false },
  entry: { type: Object, default: null },
})
const emit = defineEmits(['update:modelValue', 'dismiss'])

function dismiss() {
  emit('update:modelValue', false)
  emit('dismiss')
}

function onVisibleChange(visible) {
  emit('update:modelValue', visible)
  if (!visible) emit('dismiss')
}
</script>

<style scoped>
.whats-new-card {
  display: flex;
  flex-direction: column;
  max-height: min(70vh, 560px);
}

.whats-new-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.whats-new-eyebrow {
  font-size: var(--font-2xs);
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--primary-text);
  text-transform: uppercase;
}

.whats-new-title {
  margin: 4px 0 0;
  font-size: var(--font-xl);
  color: var(--text-1);
}

.whats-new-close {
  flex-shrink: 0;
  width: 26px;
  height: 26px;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-3);
  font-size: 18px;
  line-height: 1;
  cursor: pointer;
}

.whats-new-close:hover {
  background: var(--bg-hover);
  color: var(--text-1);
}

.whats-new-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-card);
  font-size: var(--font-sm);
  color: var(--text-1);
}

.whats-new-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 14px;
}

.whats-new-link {
  font-size: var(--font-xs);
  color: var(--primary-text);
  text-decoration: none;
}

.whats-new-link:hover {
  text-decoration: underline;
}
</style>
