<template>
  <div
    v-if="scrollable"
    class="scroll-rail"
    :class="{ dragging }"
    role="scrollbar"
    aria-orientation="vertical"
    :aria-valuenow="Math.round(ratio * 100)"
    :title="title"
    @pointerdown.prevent="onDown"
    @wheel.prevent.stop="onWheel"
    @dblclick.stop
  >
    <div class="scroll-rail-thumb" :style="thumbStyle" />
  </div>
</template>

<script setup>
/**
 * 阅读器悬浮滚动导轨（四个查看器共用）：
 * - 拇指位置/长度跟随内容进度（ratio = 滚动位置 0~1，thumbRatio = 可视占比）；
 * - 点击/拖动导轨定位（seek），滚轮可滚（wheel 交给宿主容器滚动）；
 * - 宿主隐藏原生竖向滚动条，避免出现两条轨道。
 */
import { computed, ref } from 'vue'

const props = defineProps({
  ratio: { type: Number, default: 0 },
  thumbRatio: { type: Number, default: 0.12 },
  minThumb: { type: Number, default: 0.06 },
  title: { type: String, default: '拖动定位（滚轮可滚动）' },
})

const emit = defineEmits(['seek', 'wheel'])

const dragging = ref(false)
// 内容不足一屏（或只有一章）时不需要导轨
const scrollable = computed(() => (Number(props.thumbRatio) || 0) < 0.999)
const size = computed(() =>
  Math.min(1, Math.max(props.minThumb, Number(props.thumbRatio) || 0)),
)
const thumbStyle = computed(() => {
  const span = 1 - size.value
  const top = Math.min(1, Math.max(0, props.ratio)) * span
  return { height: `${size.value * 100}%`, top: `${top * 100}%` }
})

function ratioAt(clientY, rail) {
  const rect = rail.getBoundingClientRect()
  if (!rect.height) return 0
  const fraction = Math.min(1, Math.max(0, (clientY - rect.top) / rect.height))
  const span = 1 - size.value
  // 让拇指中心跟随指针，而不是指尖对齐拇指顶边
  return span > 0
    ? Math.min(1, Math.max(0, (fraction - size.value / 2) / span))
    : 0
}

function onDown(event) {
  const rail = event.currentTarget
  emit('seek', ratioAt(event.clientY, rail))
  dragging.value = true
  document.body.classList.add('is-scroll-railing')
  const onMove = (e) => {
    emit('seek', ratioAt(e.clientY, rail))
  }
  const onUp = () => {
    dragging.value = false
    document.body.classList.remove('is-scroll-railing')
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
  }
  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
}

function onWheel(event) {
  emit('wheel', event.deltaY)
}
</script>

<style scoped>
.scroll-rail {
  position: absolute;
  top: 10px;
  right: 2px;
  bottom: 12px;
  width: 12px;
  z-index: 4;
  cursor: pointer;
  touch-action: none;
}

/* 轨道：hover / 拖动才显形，平时只留拇指 */
.scroll-rail::before {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  left: 50%;
  width: 6px;
  margin-left: -3px;
  border-radius: 3px;
  background: transparent;
  transition: background var(--dur-fast) var(--ease-out);
}

.scroll-rail:hover::before,
.scroll-rail.dragging::before {
  background: var(--bg-hover);
}

.scroll-rail-thumb {
  position: absolute;
  left: 50%;
  width: 6px;
  min-height: 18px;
  margin-left: -3px;
  border-radius: 3px;
  background: var(--border-strong);
  transition: background var(--dur-fast) var(--ease-out),
    width var(--dur-fast) var(--ease-out), margin var(--dur-fast) var(--ease-out);
}

.scroll-rail:hover .scroll-rail-thumb,
.scroll-rail.dragging .scroll-rail-thumb {
  width: 8px;
  margin-left: -4px;
  background: var(--text-3);
}

body.is-scroll-railing,
body.is-scroll-railing * {
  cursor: ns-resize !important;
  user-select: none !important;
}
</style>
