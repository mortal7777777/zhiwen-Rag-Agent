<template>
  <el-dialog
    :model-value="modelValue"
    width="580px"
    top="12vh"
    append-to-body
    :show-close="false"
    class="cmd-palette-dialog"
    @update:model-value="emit('update:modelValue', $event)"
    @opened="focusInput"
    @closed="onClosed"
  >
    <div class="cmd-palette">
      <div class="cmd-palette-input">
        <el-icon :size="16" class="cmd-palette-icon"><Search /></el-icon>
        <input
          ref="inputRef"
          v-model="query"
          type="text"
          class="cmd-palette-field"
          placeholder="搜索会话、命令、设置页签或操作…（↑↓ 选择，Enter 确认，Esc 关闭）"
          spellcheck="false"
          autocomplete="off"
          role="combobox"
          aria-expanded="true"
          aria-label="快速切换"
          @keydown="onKeydown"
        />
        <kbd class="cmd-palette-esc">Esc</kbd>
      </div>
      <div class="cmd-palette-list" role="listbox" aria-label="快速切换结果">
        <div v-if="searchLoading && !flat.length" class="cmd-palette-hint">正在搜索会话与消息…</div>
        <div v-else-if="!flat.length" class="cmd-palette-hint">没有匹配的结果</div>
        <template v-for="section in sections" :key="section.id">
          <div class="cmd-palette-section">{{ section.title }}</div>
          <button
            v-for="item in section.items"
            :key="item.id"
            type="button"
            role="option"
            :aria-selected="item.id === activeItemId ? 'true' : 'false'"
            :class="['cmd-palette-item', { active: item.id === activeItemId }]"
            :data-kind="item.kind"
            @mousemove="setHover(item)"
            @click="choose(item)"
          >
            <span class="cmd-item-main">
              <span class="cmd-item-label">{{ item.label }}</span>
              <span class="cmd-item-desc">{{ item.desc }}</span>
            </span>
            <span v-if="item.hint || item.kind === 'session'" class="cmd-item-hint">
              {{ item.hint || '打开会话' }}
            </span>
          </button>
        </template>
        <div v-if="searchLoading && flat.length" class="cmd-palette-hint cmd-palette-loading">
          正在搜索更多会话…
        </div>
      </div>
      <div class="cmd-palette-foot">
        <span><kbd>↑</kbd><kbd>↓</kbd> 选择</span>
        <span><kbd>Enter</kbd> 确认</span>
        <span><kbd>Esc</kbd> 关闭</span>
      </div>
    </div>
  </el-dialog>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { Search } from '@element-plus/icons-vue'
import { searchConversations } from '../../api/sessions'
import {
  buildPaletteSections,
  flattenPaletteSections,
  movePaletteIndex,
} from '../../utils/commandPalette.js'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  sessions: { type: Array, default: () => [] },
  providers: { type: Array, default: () => [] },
  permissionMode: { type: String, default: 'ask' },
})
const emit = defineEmits(['update:modelValue', 'select'])

const query = ref('')
const searchResults = ref([])
const searchLoading = ref(false)
const activeIndex = ref(0)
const inputRef = ref(null)
let searchTimer = null
let searchSeq = 0

const isDesktop = typeof window !== 'undefined' && !!window.zhiwenShell

const sections = computed(() =>
  buildPaletteSections({
    query: query.value,
    sessions: props.sessions,
    searchResults: searchResults.value,
    providers: props.providers,
    permissionMode: props.permissionMode,
    isDesktop,
  }),
)
const flat = computed(() => flattenPaletteSections(sections.value))
const activeItemId = computed(() => flat.value[activeIndex.value]?.id || '')

function resetState() {
  query.value = ''
  searchResults.value = []
  searchLoading.value = false
  activeIndex.value = 0
  searchSeq += 1
  if (searchTimer) {
    clearTimeout(searchTimer)
    searchTimer = null
  }
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      resetState()
      nextTick(() => focusInput())
    }
  },
)

watch(query, (value) => {
  activeIndex.value = 0
  const text = String(value || '').trim()
  if (searchTimer) clearTimeout(searchTimer)
  if (!text) {
    searchSeq += 1
    searchResults.value = []
    searchLoading.value = false
    return
  }
  searchLoading.value = true
  searchTimer = setTimeout(async () => {
    searchTimer = null
    const seq = ++searchSeq
    try {
      const items = await searchConversations(text)
      if (seq !== searchSeq) return
      searchResults.value = Array.isArray(items) ? items : []
    } catch {
      if (seq === searchSeq) searchResults.value = []
    } finally {
      if (seq === searchSeq) searchLoading.value = false
    }
  }, 180)
})

watch(
  () => flat.value.length,
  (length) => {
    if (length <= 0) activeIndex.value = 0
    else if (activeIndex.value >= length) activeIndex.value = 0
  },
)

function focusInput() {
  inputRef.value?.focus?.()
}

function onClosed() {
  resetState()
}

function setHover(item) {
  const index = flat.value.findIndex((entry) => entry.id === item.id)
  if (index >= 0 && index !== activeIndex.value) activeIndex.value = index
}

function choose(item) {
  if (!item) return
  emit('select', item)
  emit('update:modelValue', false)
}

function close() {
  emit('update:modelValue', false)
}

function onKeydown(event) {
  if (event.isComposing) return
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    activeIndex.value = movePaletteIndex(flat.value.length, activeIndex.value, 1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    activeIndex.value = movePaletteIndex(flat.value.length, activeIndex.value, -1)
  } else if (event.key === 'Enter') {
    event.preventDefault()
    choose(flat.value[activeIndex.value])
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    close()
  } else if (event.key === 'Tab') {
    event.preventDefault()
  }
}

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer)
})
</script>

<style>
.cmd-palette-dialog .el-dialog__body {
  padding: 0;
}
.cmd-palette-dialog .el-dialog__header {
  display: none;
}
</style>

<style scoped>
.cmd-palette {
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.cmd-palette-input {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
}

.cmd-palette-icon {
  flex: none;
  color: var(--text-3);
}

.cmd-palette-field {
  flex: 1 1 auto;
  min-width: 0;
  border: none;
  outline: none;
  background: transparent;
  color: var(--text-1);
  font: inherit;
  font-size: var(--font-md);
}

.cmd-palette-field::placeholder {
  color: var(--text-3);
}

.cmd-palette-esc,
.cmd-palette-foot kbd {
  display: inline-block;
  padding: 1px 6px;
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  background: var(--bg-card);
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
  line-height: 1.5;
}

.cmd-palette-list {
  max-height: min(52vh, 420px);
  overflow-y: auto;
  padding: 6px 8px 8px;
}

.cmd-palette-hint {
  padding: 14px 10px;
  color: var(--text-3);
  font-size: var(--font-sm);
  text-align: center;
}

.cmd-palette-loading {
  padding: 8px 10px;
  font-size: var(--font-2xs);
}

.cmd-palette-section {
  padding: 8px 8px 4px;
  color: var(--text-3);
  font-size: var(--font-2xs);
  font-weight: 600;
  letter-spacing: 0.04em;
}

.cmd-palette-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 7px 10px;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.cmd-palette-item.active,
.cmd-palette-item:hover {
  background: var(--bg-active);
}

.cmd-item-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.cmd-item-label {
  color: var(--text-1);
  font-size: var(--font-sm);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cmd-palette-item.active .cmd-item-label {
  color: var(--primary-text);
}

.cmd-item-desc {
  color: var(--text-3);
  font-size: var(--font-2xs);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cmd-item-hint {
  flex: none;
  color: var(--text-3);
  font-size: var(--font-2xs);
  white-space: nowrap;
}

.cmd-palette-foot {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 8px 14px;
  border-top: 1px solid var(--border);
  color: var(--text-3);
  font-size: var(--font-2xs);
}

.cmd-palette-foot span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
</style>
