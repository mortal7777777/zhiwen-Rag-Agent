<template>
  <el-drawer
    v-model="visible"
    size="80%"
    direction="rtl"
    append-to-body
    :destroy-on-close="false"
    class="dfp-drawer"
    modal-class="dfp-mask"
  >
    <template #header>
      <div class="dfp-head">
        <div class="dfp-head-text">
          <span class="dfp-title" :title="currentPath">{{ currentName || '文件预览' }}</span>
          <span v-if="currentPath" class="dfp-path" :title="currentPath">{{ currentPath }}</span>
        </div>
        <el-button
          v-if="currentPath"
          size="small"
          plain
          @click="revealFile(currentPath, state.baseDir)"
        >
          在文件夹中显示
        </el-button>
      </div>
    </template>

    <div v-if="state.loading" v-loading="true" class="dfp-state dfp-loading">
      正在读取文件…
    </div>

    <div v-else-if="state.error" class="dfp-state">
      <el-empty :description="state.error" />
      <el-button v-if="currentPath" type="primary" plain @click="revealFile(currentPath, state.baseDir)">
        在文件夹中显示
      </el-button>
    </div>

    <div v-else-if="state.file" v-loading="true" class="dfp-state dfp-loading">
      正在打开阅读器…
    </div>
  </el-drawer>
</template>

<script setup>
// 桌面本地文件预览：只负责读取与错误提示。成功拿到文件后交给全局
// DocumentViewer.openLocal —— 复用目录、位置记忆、收起/展开、全屏、
// 划选提问等与知识库预览完全一致的阅读器能力，不再直接拼装各查看器。
import { computed, inject, watch } from 'vue'
import { useDesktopFiles } from '../composables/useDesktopFiles'

const { state, revealFile, setPreviewVisible } = useDesktopFiles()
const docViewerApi = inject('docViewerApi', null)

const visible = computed({
  get: () => state.visible,
  set: (value) => setPreviewVisible(value),
})
const currentPath = computed(() => state.file?.path || state.path || '')
const currentName = computed(() => state.file?.name || state.name || '')

watch(
  () => state.file,
  (file) => {
    if (!file) return
    const baseDir = state.baseDir
    if (docViewerApi?.openLocal) {
      docViewerApi.openLocal(file, baseDir)
      // 关闭加载抽屉，由全局阅读器展示（含收起后的悬浮入口/位置记忆）
      setPreviewVisible(false)
      return
    }
    state.error = '当前环境不支持应用内预览'
  },
  { immediate: true },
)
</script>

<style scoped>
.dfp-drawer :deep(.el-drawer__header) {
  margin-bottom: 0;
  padding: 14px 20px;
  border-bottom: 1px solid var(--border-strong);
}

.dfp-head {
  display: flex;
  align-items: center;
  gap: 16px;
  width: 100%;
  min-width: 0;
}

.dfp-head-text {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

.dfp-title {
  overflow: hidden;
  color: var(--text-1);
  font-size: var(--font-lg);
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dfp-path {
  overflow: hidden;
  margin-top: 2px;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dfp-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  min-height: 240px;
  color: var(--text-2);
}

.dfp-loading {
  min-height: 320px;
}
</style>
