<template>
  <div class="image-viewer" :style="{ background: palette.bg }">
    <el-empty v-if="error" :description="error" />
    <img
      v-else
      ref="imgEl"
      :src="srcUrl"
      :alt="alt || '图片预览'"
      @load="onLoad"
      @error="onError"
    />
  </div>
</template>

<script setup>
// 图片查看器（桌面端本地图片预览）：接入 DocumentViewer 统一壳，
// 提供与其他查看器相同的接口（目录为空、无位置记忆/引用定位）。
import { computed, onMounted, ref } from 'vue'
import { readerPalette, useReaderPrefs } from '../../composables/useReaderPrefs'

defineProps({
  relativePath: { type: String, default: '' },
  srcUrl: { type: String, required: true },
  alt: { type: String, default: '' },
})

const emit = defineEmits(['ready', 'error'])

const prefs = useReaderPrefs()
const palette = computed(() => readerPalette(prefs.theme))
const error = ref('')
const imgEl = ref(null)
let readySent = false

function emitReady() {
  if (readySent) return
  readySent = true
  emit('ready')
}

function onLoad() {
  error.value = ''
  emitReady()
}

function onError() {
  error.value = '图片加载失败'
  emit('error', error.value)
}

// 命中缓存/同步完成时 load 事件可能在挂载前已经结束，补一次检查
onMounted(() => {
  const el = imgEl.value
  if (el?.complete && el.naturalWidth > 0) emitReady()
})

function getToc() {
  return []
}

function applyLocator() {
  return false
}

function applyPosition() {
  /* 图片没有阅读位置记忆 */
}

function prev() {}

function next() {}

defineExpose({ getToc, applyLocator, applyPosition, prev, next })
</script>

<style scoped>
.image-viewer {
  height: 100%;
  min-height: 0;
  overflow: auto;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 20px;
  box-sizing: border-box;
}

.image-viewer img {
  display: block;
  max-width: 100%;
  height: auto;
  border-radius: var(--radius-sm);
  background: #fff;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.18);
}
</style>
