<template>
  <Teleport to="body">
    <div
      v-if="contextMenuState.open"
      ref="menuEl"
      class="app-context-menu"
      role="menu"
      :aria-label="contextMenuState.title || '上下文菜单'"
      :style="posStyle"
      @contextmenu.prevent
      @pointerdown.stop
      @click.stop
    >
      <div v-if="contextMenuState.title" class="app-context-title">
        {{ contextMenuState.title }}
      </div>
      <template v-for="(item, index) in contextMenuState.items" :key="index">
        <div v-if="item.divider" class="app-context-divider" role="separator"></div>
        <div v-else-if="item.heading" class="app-context-heading">{{ item.heading }}</div>
        <button
          v-else
          type="button"
          role="menuitem"
          :class="['app-context-item', { danger: item.danger, disabled: item.disabled, active: item.active }]"
          :disabled="item.disabled"
          @click="onSelect(item)"
        >
          <span class="app-context-label">{{ item.label }}</span>
          <span v-if="item.hint" class="app-context-hint">{{ item.hint }}</span>
        </button>
      </template>
    </div>
  </Teleport>
</template>

<script setup>
/**
 * 全局右键菜单渲染器：位置夹取到视口内；点击外部 / Esc / 滚动 / 失焦关闭。
 * 状态与入口见 utils/contextMenu.js（任何列表/文件引用可直接调用 openContextMenu）。
 */
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { closeContextMenu, contextMenuState } from '../utils/contextMenu.js'

const menuEl = ref(null)
const posStyle = ref({ left: '0px', top: '0px' })

async function placeMenu() {
  posStyle.value = { left: `${contextMenuState.x}px`, top: `${contextMenuState.y}px`, visibility: 'hidden' }
  await nextTick()
  const el = menuEl.value
  if (!el) return
  const width = el.offsetWidth || 220
  const height = el.offsetHeight || 0
  const pad = 8
  const maxX = Math.max(pad, window.innerWidth - width - pad)
  const maxY = Math.max(pad, window.innerHeight - height - pad)
  const left = Math.min(Math.max(pad, contextMenuState.x), maxX)
  const top = Math.min(Math.max(pad, contextMenuState.y), maxY)
  posStyle.value = { left: `${left}px`, top: `${top}px` }
}

watch(
  () => contextMenuState.seq,
  () => {
    if (contextMenuState.open) placeMenu()
  },
)

function onSelect(item) {
  if (item.disabled) return
  const action = item.action
  closeContextMenu()
  try {
    action?.()
  } catch {
    // 动作错误由调用方自行提示
  }
}

function onGlobalPointerDown(event) {
  if (!contextMenuState.open) return
  if (menuEl.value && menuEl.value.contains(event.target)) return
  closeContextMenu()
}

function onGlobalKeyDown(event) {
  if (!contextMenuState.open) return
  if (event.key === 'Escape') {
    event.preventDefault()
    closeContextMenu()
  }
}

function onWindowDismiss() {
  if (contextMenuState.open) closeContextMenu()
}

function onGlobalScroll(event) {
  if (!contextMenuState.open) return
  const target = event?.target
  if (target && menuEl.value && menuEl.value !== target && menuEl.value.contains(target)) {
    return
  }
  closeContextMenu()
}

onMounted(() => {
  window.addEventListener('pointerdown', onGlobalPointerDown, true)
  window.addEventListener('keydown', onGlobalKeyDown, true)
  window.addEventListener('resize', onWindowDismiss)
  window.addEventListener('blur', onWindowDismiss)
  window.addEventListener('scroll', onGlobalScroll, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onGlobalPointerDown, true)
  window.removeEventListener('keydown', onGlobalKeyDown, true)
  window.removeEventListener('resize', onWindowDismiss)
  window.removeEventListener('blur', onWindowDismiss)
  window.removeEventListener('scroll', onGlobalScroll, true)
})
</script>
