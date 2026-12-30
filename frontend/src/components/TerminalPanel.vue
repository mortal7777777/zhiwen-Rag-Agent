<template>
  <aside
    v-if="terminalState.open"
    class="terminal-panel"
    aria-label="本地终端"
  >
    <header class="terminal-head">
      <div class="terminal-tabs" role="tablist" aria-label="终端标签页">
        <div
          v-for="tab in terminalState.tabs"
          :key="tab.id"
          :class="[
            'terminal-tab',
            {
              active: tab.id === terminalState.activeTabId,
              running: !!tab.runningId,
              unread: !!tab.unread,
            },
          ]"
          role="tab"
          :aria-selected="tab.id === terminalState.activeTabId ? 'true' : 'false'"
          :tabindex="tab.id === terminalState.activeTabId ? 0 : -1"
          :title="tabTooltip(tab)"
          @click="onSelectTab(tab.id)"
          @keydown.enter.prevent="onSelectTab(tab.id)"
          @keydown.space.prevent="onSelectTab(tab.id)"
          @auxclick.middle.prevent="onCloseTab(tab)"
        >
          <span
            v-if="tab.runningId"
            class="terminal-tab-running"
            aria-hidden="true"
          ></span>
          <span class="terminal-tab-title">{{ tab.title }}</span>
          <span
            v-if="tab.unread"
            class="terminal-tab-unread"
            aria-label="有新的终端输出"
          ></span>
          <button
            type="button"
            class="terminal-tab-close"
            :aria-label="`关闭标签页 ${tab.title}`"
            :title="`关闭标签页 ${tab.title}`"
            @click.stop="onCloseTab(tab)"
          >
            <el-icon :size="11"><Close /></el-icon>
          </button>
        </div>
        <button
          type="button"
          class="terminal-tab-add"
          aria-label="新建终端标签页"
          title="新建终端标签页"
          @click="onNewTab"
        >
          <el-icon :size="13"><Plus /></el-icon>
        </button>
      </div>
      <div class="terminal-head-actions">
        <button
          v-if="activeTab?.runningId"
          type="button"
          class="terminal-mini-btn danger"
          @click="onKill"
        >
          停止
        </button>
        <button
          type="button"
          class="terminal-mini-btn"
          :disabled="!activeBlocks.length"
          @click="clearBlocks()"
        >
          清空
        </button>
        <button
          type="button"
          class="terminal-mini-btn terminal-close-btn"
          aria-label="收起终端"
          title="收起终端（后台命令会继续运行）"
          @click="closePanel"
        >
          <el-icon :size="13"><Close /></el-icon>
        </button>
      </div>
    </header>

    <div class="terminal-context">
      <span
        v-if="terminalState.context.conversationTitle"
        class="terminal-session-title"
        :title="`当前会话：${terminalState.context.conversationTitle}`"
      >
        会话：{{ terminalState.context.conversationTitle }}
      </span>
      <span class="terminal-cwd" :title="currentCwd">{{ currentCwd || '默认工作区' }}</span>
      <span v-if="terminalState.shell" class="terminal-shell">{{ terminalState.shell }}</span>
      <span
        v-if="terminalState.infoError"
        class="terminal-info-warn"
        :title="terminalState.infoError"
      >
        {{ terminalState.infoError }}
      </span>
      <span v-if="activeTab?.runningId" class="terminal-running">
        <span class="terminal-running-dot" aria-hidden="true"></span>运行中
      </span>
    </div>

    <div ref="outputEl" class="terminal-output" role="log" aria-live="off">
      <div v-if="!activeBlocks.length" class="terminal-empty">
        输入命令回车执行；助手回复中的 shell 代码块可点击「在终端执行」。支持
        <code>cd</code> 保持目录，输出实时显示。点上方「+」可开多个标签页并行运行命令。
      </div>
      <div
        v-for="block in activeBlocks"
        :key="block.id"
        :class="['terminal-block', block.status]"
      >
        <div class="terminal-block-head">
          <span class="terminal-prompt">$</span>
          <code class="terminal-cmd">{{ block.command }}</code>
          <span class="terminal-block-meta">
            <span v-if="block.cwd" class="terminal-block-cwd" :title="block.cwd">
              {{ block.cwd }}
            </span>
            <span :class="['terminal-status', block.status]">{{ formatBlockStatus(block) }}</span>
            <span v-if="formatBlockDuration(block)" class="terminal-dur">
              {{ formatBlockDuration(block) }}
            </span>
          </span>
        </div>
        <pre v-if="block.output" class="terminal-out">{{ block.output }}</pre>
        <div v-if="block.error && block.status !== 'cancelled'" class="terminal-error">
          {{ block.error }}
        </div>
        <div v-if="block.status === 'failed'" class="terminal-failed-row">
          <span v-if="block.analysisNote" class="terminal-analysis-note">
            {{ block.analysisNote }}
          </span>
          <button
            type="button"
            class="terminal-mini-btn"
            :disabled="block.analysisBusy"
            @click="onAnalyze(block)"
          >
            {{ analyzeButtonText(block) }}
          </button>
        </div>
      </div>
    </div>

    <form class="terminal-input-row" @submit.prevent="submit">
      <span class="terminal-input-prompt">$</span>
      <input
        ref="inputEl"
        :value="inputText"
        class="terminal-input"
        type="text"
        spellcheck="false"
        autocomplete="off"
        :disabled="!!activeTab?.runningId || !!terminalState.infoError"
        :placeholder="inputPlaceholder"
        aria-label="终端命令输入"
        @input="onInputInput"
        @keydown="onInputKeydown"
      />
      <button
        type="button"
        class="terminal-run-btn"
        :disabled="
          !!activeTab?.runningId || !!terminalState.infoError || !inputText.trim()
        "
        @click="submit"
      >
        运行
      </button>
    </form>
  </aside>
</template>

<script setup>
/**
 * 对话页右侧停靠的桌面端本地终端（多标签页）：
 * - 每个标签页独立命令队列/输出/工作目录，标签间可并行；
 * - 手动输入命令 / 助手代码块「在终端执行」共用同一执行桥；
 * - 输出流式展示，可停止/清空/收起面板（收起后后台命令继续运行）；
 * - 关闭运行中的标签页会先确认；失败命令提供「让 AI 分析」，助手代码块命令失败会自动发送。
 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { Close, Plus } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import {
  clearBlocks,
  closePanel,
  closeTerminalTab,
  createTerminalTab,
  ensureTerminalInfo,
  formatBlockDuration,
  formatBlockStatus,
  killRunningCommand,
  rememberHistory,
  requestTerminalAnalysis,
  runCommand,
  selectTerminalTab,
  terminalState,
} from '../composables/useTerminal'

const inputEl = ref(null)
const outputEl = ref(null)
let historyIndex = -1
let historyDraft = ''

const activeTab = computed(
  () =>
    terminalState.tabs.find((tab) => tab.id === terminalState.activeTabId) ||
    terminalState.tabs[0] ||
    null,
)
const activeBlocks = computed(() => activeTab.value?.blocks || [])
const inputText = computed(() => activeTab.value?.inputDraft || '')
const currentCwd = computed(
  () =>
    activeTab.value?.cwd ||
    terminalState.context.workspace ||
    terminalState.defaultCwd ||
    '',
)
const inputPlaceholder = computed(() => {
  if (terminalState.infoError) return terminalState.infoError
  if (activeTab.value?.runningId) return '命令运行中… 可点击上方「停止」或新建标签页'
  return '输入命令，Enter 运行（↑↓ 历史）'
})

function scrollOutputToBottom() {
  const el = outputEl.value
  if (el) el.scrollTop = el.scrollHeight
}

function focusInput() {
  nextTick(() => inputEl.value?.focus())
}

function tabTooltip(tab) {
  const parts = [tab.title]
  if (tab.runningId) parts.push('运行中')
  if (tab.cwd) parts.push(tab.cwd)
  return parts.join(' · ')
}

function onInputInput(event) {
  if (activeTab.value) activeTab.value.inputDraft = event.target.value
}

watch(
  () => terminalState.open,
  (open) => {
    if (!open) return
    void ensureTerminalInfo()
    nextTick(() => {
      scrollOutputToBottom()
      inputEl.value?.focus()
    })
  },
  { immediate: true },
)

watch(
  () => activeTab.value?.id,
  () => {
    historyIndex = -1
    historyDraft = ''
    if (!terminalState.open) return
    nextTick(() => {
      scrollOutputToBottom()
      inputEl.value?.focus()
    })
  },
)

watch(
  () =>
    activeBlocks.value.reduce(
      (sum, block) => sum + (block.output?.length || 0),
      0,
    ),
  () => {
    if (terminalState.open) nextTick(scrollOutputToBottom)
  },
)

watch(
  () => activeBlocks.value.length,
  () => {
    if (terminalState.open) nextTick(scrollOutputToBottom)
  },
)

watch(
  () => activeTab.value?.runningId,
  (id) => {
    if (!id && terminalState.open) focusInput()
  },
)

onMounted(() => {
  if (terminalState.open) void ensureTerminalInfo()
})

function onInputKeydown(event) {
  if (event.key === 'ArrowUp') {
    if (!terminalState.history.length || !activeTab.value) return
    event.preventDefault()
    if (historyIndex === -1) {
      historyDraft = inputText.value
      historyIndex = terminalState.history.length - 1
    } else if (historyIndex > 0) {
      historyIndex -= 1
    }
    activeTab.value.inputDraft = terminalState.history[historyIndex] || ''
  } else if (event.key === 'ArrowDown') {
    if (historyIndex === -1 || !activeTab.value) return
    event.preventDefault()
    if (historyIndex < terminalState.history.length - 1) {
      historyIndex += 1
      activeTab.value.inputDraft = terminalState.history[historyIndex] || ''
    } else {
      historyIndex = -1
      activeTab.value.inputDraft = historyDraft || ''
    }
  }
}

async function submit() {
  if (activeTab.value?.runningId) return
  const command = inputText.value.trim()
  if (!command) return
  rememberHistory(command)
  if (activeTab.value) activeTab.value.inputDraft = ''
  historyIndex = -1
  const res = await runCommand({ command, origin: 'manual' })
  if (!res.ok) ElMessage.error(res.error || '命令执行失败')
  else nextTick(scrollOutputToBottom)
}

async function onKill() {
  const res = await killRunningCommand()
  if (res && res.ok === false && res.error) ElMessage.error(res.error)
}

function onSelectTab(tabId) {
  selectTerminalTab(tabId)
  focusInput()
}

function onNewTab() {
  createTerminalTab()
  focusInput()
}

async function onCloseTab(tab) {
  if (!tab) return
  if (tab.runningId) {
    try {
      await ElMessageBox.confirm(
        `「${tab.title}」中有命令正在运行，关闭标签页会停止该命令。`,
        '关闭终端标签页',
        {
          type: 'warning',
          confirmButtonText: '停止并关闭',
          cancelButtonText: '取消',
        },
      )
    } catch {
      return
    }
    closeTerminalTab(tab.id, { killRunning: true })
    return
  }
  closeTerminalTab(tab.id)
}

function analyzeButtonText(block) {
  if (block.analysisBusy) return '发送中…'
  return block.analysisStatus === 'auto-sent' || block.analysisStatus === 'manual-sent'
    ? '再次让 AI 分析'
    : '让 AI 分析'
}

function onAnalyze(block) {
  void requestTerminalAnalysis(block, { auto: false })
}
</script>

<style scoped>
/* 右侧停靠终端面板（宽度由 ResizeHandle 写 --terminal-width 并持久化） */
.terminal-panel {
  flex: 0 0 auto;
  width: var(--terminal-width, 420px);
  min-width: 0;
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-left: 1px solid var(--border);
  background: var(--bg-panel);
  color: var(--text-1);
  overflow: hidden;
}

.terminal-head {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  min-height: 38px;
  padding: 4px 6px 4px 8px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-card-2);
}

.terminal-tabs {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 2px;
  overflow-x: auto;
  scrollbar-width: none;
}

.terminal-tabs::-webkit-scrollbar {
  display: none;
}

.terminal-tab {
  flex: 0 1 auto;
  min-width: 54px;
  max-width: 156px;
  height: 28px;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 0 4px 0 9px;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-2);
  font-size: var(--font-2xs);
  cursor: pointer;
  user-select: none;
  transition: background var(--dur-fast) var(--ease-out),
    color var(--dur-fast) var(--ease-out),
    border-color var(--dur-fast) var(--ease-out);
}

.terminal-tab:hover {
  background: var(--bg-hover);
  color: var(--text-1);
}

.terminal-tab.active {
  border-color: var(--border);
  background: var(--bg-panel);
  color: var(--text-1);
  font-weight: 600;
  box-shadow: var(--shadow-soft);
}

.terminal-tab-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.terminal-tab-running {
  flex: 0 0 auto;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--primary);
  animation: terminal-pulse 1.2s ease-in-out infinite;
}

@keyframes terminal-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}

.terminal-tab-unread {
  flex: 0 0 auto;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--warning-text);
}

.terminal-tab-close {
  flex: 0 0 auto;
  width: 16px;
  height: 16px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  border-radius: var(--radius-xs);
  background: transparent;
  color: var(--text-3);
  cursor: pointer;
  opacity: 0.65;
}

.terminal-tab-close:hover {
  background: var(--bg-active);
  color: var(--danger-text);
  opacity: 1;
}

.terminal-tab.active .terminal-tab-close,
.terminal-tab:hover .terminal-tab-close {
  opacity: 1;
}

.terminal-tab-add {
  flex: 0 0 auto;
  width: 24px;
  height: 24px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  margin-left: 2px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-2);
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease-out),
    color var(--dur-fast) var(--ease-out),
    border-color var(--dur-fast) var(--ease-out);
}

.terminal-tab-add:hover {
  border-color: var(--border);
  background: var(--bg-hover);
  color: var(--primary-text);
}

.terminal-context {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 4px 12px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-panel);
  color: var(--text-3);
  font-size: var(--font-2xs);
}

.terminal-session-title {
  flex: 0 1 auto;
  max-width: 42%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-2);
}

.terminal-cwd {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  color: var(--text-3);
}

.terminal-shell {
  flex-shrink: 0;
  padding: 1px 6px;
  border-radius: var(--radius-xs);
  background: var(--bg-active);
  color: var(--primary-text);
  font-size: var(--font-2xs);
  line-height: 1.5;
}

.terminal-info-warn {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--danger-text);
  font-size: var(--font-2xs);
}

.terminal-running {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
  color: var(--primary-text);
  font-size: var(--font-2xs);
}

.terminal-running-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--primary);
}

.terminal-head-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.terminal-mini-btn {
  border: 1px solid var(--border);
  background: transparent;
  color: var(--text-2);
  font: inherit;
  font-size: var(--font-2xs);
  line-height: 1.4;
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease-out),
    color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out);
}

.terminal-mini-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--primary-text);
  border-color: var(--primary);
}

.terminal-mini-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.terminal-mini-btn.danger {
  color: var(--danger-text);
  border-color: var(--danger-border);
  background: var(--danger-bg);
}

.terminal-close-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 3px 5px;
}

.terminal-output {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
  padding: 8px 12px 10px;
  background: var(--bg-card-2);
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  line-height: 1.55;
  scroll-behavior: auto;
}

.terminal-empty {
  color: var(--text-3);
  font-family: var(--font-sans);
  font-size: var(--font-xs);
  padding: 2px 0;
}

.terminal-empty code {
  padding: 0 4px;
  border-radius: var(--radius-xs);
  background: var(--bg-hover);
  font-family: var(--font-mono);
}

.terminal-block {
  margin-bottom: 10px;
}

.terminal-block:last-child {
  margin-bottom: 0;
}

.terminal-block-head {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  flex-wrap: wrap;
}

.terminal-prompt,
.terminal-input-prompt {
  color: var(--primary-text);
  font-weight: 600;
  flex-shrink: 0;
}

.terminal-cmd {
  color: var(--text-1);
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  font-weight: 600;
  white-space: pre-wrap;
  word-break: break-word;
  min-width: 0;
}

.terminal-block-meta {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  max-width: 100%;
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.terminal-block-cwd {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
}

.terminal-status {
  flex-shrink: 0;
  font-weight: 600;
}

.terminal-status.running {
  color: var(--primary-text);
}

.terminal-status.done {
  color: var(--success-text);
}

.terminal-status.failed {
  color: var(--danger-text);
}

.terminal-status.cancelled {
  color: var(--text-3);
}

.terminal-dur {
  flex-shrink: 0;
}

.terminal-out {
  margin: 4px 0 0;
  padding: 0;
  background: transparent;
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}

.terminal-error {
  margin-top: 4px;
  padding: 4px 8px;
  border: 1px solid var(--danger-border);
  border-radius: var(--radius-sm);
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: var(--font-2xs);
  white-space: pre-wrap;
  word-break: break-word;
}

.terminal-failed-row {
  margin-top: 6px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-family: var(--font-sans);
}

.terminal-analysis-note {
  color: var(--text-3);
  font-size: var(--font-2xs);
}

.terminal-input-row {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 12px;
  border-top: 1px solid var(--border);
  background: var(--bg-card-2);
}

.terminal-input {
  flex: 1 1 auto;
  min-width: 0;
  border: none;
  outline: none;
  background: transparent;
  color: var(--text-1);
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  line-height: 1.5;
}

.terminal-input::placeholder {
  color: var(--text-3);
}

.terminal-input:disabled {
  opacity: 0.7;
}

.terminal-run-btn {
  flex-shrink: 0;
  border: 1px solid var(--primary);
  background: var(--primary-soft);
  color: var(--primary-text);
  font: inherit;
  font-size: var(--font-2xs);
  line-height: 1.4;
  padding: 3px 10px;
  border-radius: var(--radius-sm);
  cursor: pointer;
}

.terminal-run-btn:hover:not(:disabled) {
  background: var(--primary);
  color: var(--text-on-brand);
}

.terminal-run-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.terminal-panel :focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 1px;
}

@media (max-width: 1024px) {
  .terminal-panel {
    position: fixed;
    top: calc(var(--titlebar-h, 0px) + 12px);
    right: 12px;
    bottom: 12px;
    width: min(440px, calc(100vw - 24px));
    height: auto;
    z-index: var(--z-overlay);
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    box-shadow: var(--shadow-modal);
  }
}
</style>
