/**
 * 桌面端本地终端的全局状态（右侧可停靠面板 + 多标签页 + 正文代码块的「在终端执行」共用）。
 *
 * 会话归属（2026-12-21）：
 * - 标签页按会话分桶（state.sessions[convKey] = { tabs, activeTabId }），切换会话只切换
 *   当前可见桶，不停止其他会话的进程；新会话首条消息创建会话后把 new 桶迁移到真实会话。
 * - 每条命令在启动后登记到后端 session_processes（启动/批量输出/终态），退出确认与崩溃
 *   恢复对账、D 块通知都以后端登记表为唯一事实来源；后端不可用时本地终端仍可运行。
 * - 主进程通过 window.zhiwenShell.terminalRun / onTerminalEvent 流式回传输出与退出事件；
 * - 每个标签页维护独立的 blocks / cwd / 运行中命令 / 草稿标题，不同标签页可并行执行命令；
 *   同一标签页一次只跑一条（UI 禁发并允许停止）；
 * - 关闭面板或切换标签页不停止后台命令，面板外的运行态通过标签页状态点/未读点提示；
 * - 助手代码块触发的命令（origin=assistant）在当前标签忙碌时会自动新开标签页，
 *   失败后自动交给对话页发送分析消息；手动命令失败只提供「让 AI 分析」按钮；
 *   被用户取消的命令不触发分析。
 */
import { computed, reactive } from 'vue'
import {
  appendSessionProcessOutput,
  finishSessionProcess,
  reconcileSessionProcesses,
  registerSessionProcess,
} from '../api/processes.js'
import {
  buildTerminalFailurePrompt,
  formatTerminalDuration,
  isTerminalFailure,
} from '../utils/terminalPrompt.js'

const STORAGE_OPEN = 'rag_terminal_open'
const STORAGE_HISTORY = 'rag_terminal_history'
const MAX_BLOCKS = 60
const MAX_UI_OUTPUT_CHARS = 1_500_000
const MAX_HISTORY = 60
const REPORT_FLUSH_MS = 800
const REPORT_FLUSH_BYTES = 8 * 1024
const MAX_REPORT_BUFFER_CHARS = 512 * 1024

function readStorage(key) {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function writeStorage(key, value) {
  try {
    localStorage.setItem(key, value)
  } catch {
    // 隐私模式/配额满忽略
  }
}

function readOpen() {
  return readStorage(STORAGE_OPEN) === '1'
}

function readHistory() {
  try {
    const raw = readStorage(STORAGE_HISTORY)
    const list = JSON.parse(raw || '[]')
    if (!Array.isArray(list)) return []
    return list.filter((item) => typeof item === 'string').slice(-MAX_HISTORY)
  } catch {
    return []
  }
}

function convKey(conversationId) {
  return conversationId == null || conversationId === '' ? 'new' : String(conversationId)
}

const state = reactive({
  open: readOpen(),
  sessions: {},
  defaultCwd: '',
  shell: '',
  instanceId: '',
  infoLoaded: false,
  infoError: '',
  history: readHistory(),
  context: {
    conversationId: null,
    conversationTitle: '',
    workspace: '',
  },
  get tabs() {
    return bucketFor(convKey(this.context.conversationId)).tabs
  },
  get activeTabId() {
    return bucketFor(convKey(this.context.conversationId)).activeTabId
  },
  set activeTabId(value) {
    bucketFor(convKey(this.context.conversationId)).activeTabId = value
  },
})

function bucketFor(key) {
  const k = key || 'new'
  if (!state.sessions[k]) {
    state.sessions[k] = { tabs: [], activeTabId: '' }
  }
  return state.sessions[k]
}

function currentKey() {
  return convKey(state.context.conversationId)
}

let bridgeListenerAttached = false
let quitPrepareAttached = false
let unsubscribeBridge = null
let analysisHandler = null
let infoPromise = null
let reconciledInstance = ''
let tabSeq = 0

// 每条命令的后端上报状态（不放进 reactive，避免大缓冲拖慢渲染）
const reportEntries = new Map()

function shellBridge() {
  return typeof window !== 'undefined' ? window.zhiwenShell : null
}

/** 桌面客户端是否具备本地终端桥（旧版 preload / 浏览器返回 false）。 */
export function terminalSupported() {
  const bridge = shellBridge()
  return !!(
    bridge &&
    typeof bridge.terminalRun === 'function' &&
    typeof bridge.onTerminalEvent === 'function'
  )
}

function ensureBridge() {
  if (bridgeListenerAttached) return
  const bridge = shellBridge()
  if (!bridge || typeof bridge.onTerminalEvent !== 'function') return
  bridgeListenerAttached = true
  unsubscribeBridge = bridge.onTerminalEvent(handleEvent)
  if (typeof unsubscribeBridge !== 'function') unsubscribeBridge = null
  if (typeof bridge.onQuitPrepare === 'function' && !quitPrepareAttached) {
    quitPrepareAttached = true
    bridge.onQuitPrepare((payload) => {
      void prepareForQuit(payload)
    })
  }
}

function nextId() {
  let raw = ''
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      raw = crypto.randomUUID()
    }
  } catch {
    raw = ''
  }
  if (!raw) raw = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`
  return `t_${raw.replace(/[^a-zA-Z0-9_-]/g, '')}`
}

function initialCwd() {
  return state.context.workspace || state.defaultCwd || ''
}

function shortCommandTitle(command) {
  const line = String(command || '')
    .split(/\r?\n/)
    .map((part) => part.trim())
    .find(Boolean)
  if (!line) return ''
  const compact = line.replace(/\s+/g, ' ')
  return compact.length > 18 ? `${compact.slice(0, 17)}…` : compact
}

/** 在指定会话桶里创建一个标签页（返回响应式代理）。 */
function createTab({ cwd = '', select = false, bucketKey = currentKey() } = {}) {
  const key = bucketKey || currentKey()
  const bucket = bucketFor(key)
  tabSeq += 1
  bucket.tabs.push({
    id: `tab_${nextId()}`,
    title: `终端 ${tabSeq}`,
    cwd: String(cwd || initialCwd() || '').trim(),
    blocks: [],
    runningId: '',
    inputDraft: '',
    unread: false,
    autoTitle: true,
  })
  const tab = bucket.tabs[bucket.tabs.length - 1]
  if (select || !bucket.activeTabId) bucket.activeTabId = tab.id
  return tab
}

// 初始一个标签页（不自动打开面板；面板开合状态沿用上次）
createTab({ bucketKey: 'new', select: true })

function getActiveTab(bucketKey = currentKey()) {
  const bucket = bucketFor(bucketKey)
  return (
    bucket.tabs.find((tab) => tab.id === bucket.activeTabId) ||
    bucket.tabs[0] ||
    null
  )
}

function findTab(tabId, bucketKey = currentKey()) {
  const bucket = bucketFor(bucketKey)
  return bucket.tabs.find((tab) => tab.id === tabId) || null
}

function findBlock(id) {
  for (const [key, bucket] of Object.entries(state.sessions)) {
    for (const tab of bucket.tabs) {
      const block = tab.blocks.find((item) => item.id === id)
      if (block) return { tab, block, key, bucket }
    }
  }
  return null
}

function appendOutput(block, text) {
  if (!text) return
  let next = String(block.output || '') + text
  if (next.length > MAX_UI_OUTPUT_CHARS) {
    const omitted = next.length - MAX_UI_OUTPUT_CHARS
    next = `…（前面已省略 ${omitted} 字符）\n` + next.slice(-MAX_UI_OUTPUT_CHARS)
  }
  block.output = next
}

// ---------------- 后端 session_processes 上报 ----------------

function appendReportBuffer(entry, text) {
  if (!entry || !text) return
  entry.buffer += text
  if (entry.buffer.length > MAX_REPORT_BUFFER_CHARS) {
    entry.buffer = entry.buffer.slice(entry.buffer.length - MAX_REPORT_BUFFER_CHARS)
  }
}

function createReportEntry(block, tab) {
  const existing = reportEntries.get(block.id)
  if (existing) return existing
  const entry = {
    block,
    tab,
    buffer: '',
    timer: null,
    ready: Promise.resolve(false),
    readyResolved: false,
    registered: false,
    seq: 0,
    queue: Promise.resolve(),
    finished: false,
  }
  reportEntries.set(block.id, entry)
  return entry
}

async function registerBlock(entry, { pid = null, cwd = '' } = {}) {
  const { block } = entry
  if (block.conversationId == null) return false
  await ensureTerminalInfo()
  if (!state.instanceId) return false
  try {
    const payload = {
      id: block.id,
      conv_id: Number(block.conversationId),
      kind: 'terminal',
      origin: block.origin === 'assistant' ? 'assistant' : 'manual',
      command: block.command,
      cwd: cwd || block.cwd || '',
      pid: pid != null ? Number(pid) : block.pid != null ? Number(block.pid) : null,
      tab_id: entry.tab?.id || '',
      owner_instance: state.instanceId,
    }
    await registerSessionProcess(payload)
    return true
  } catch {
    return false
  }
}

function beginBlockReporting(block, tab, { pid = null, cwd = '' } = {}) {
  const entry = createReportEntry(block, tab)
  if (entry.readyResolved && !entry.registered && !entry.finished) {
    // 迁移到真实会话后重试登记（此前因无会话 id 未登记）
    entry.readyResolved = false
    entry.buffer = entry.buffer || ''
  }
  if (entry.finished) return entry
  entry.ready = registerBlock(entry, { pid, cwd }).then((ok) => {
    entry.registered = !!ok
    entry.readyResolved = true
    if (!ok) entry.buffer = ''
    else if (entry.buffer) flushEntryOutput(entry)
    return !!ok
  })
  return entry
}

function flushEntryOutput(entry) {
  if (!entry) return Promise.resolve()
  if (entry.timer) {
    clearTimeout(entry.timer)
    entry.timer = null
  }
  const chunk = entry.buffer
  entry.buffer = ''
  if (!chunk) return entry.queue
  entry.queue = entry.queue.then(async () => {
    if (!entry.readyResolved) await entry.ready
    if (!entry.registered) return
    try {
      await appendSessionProcessOutput(entry.block.id, chunk, entry.seq++)
    } catch {
      // 上报失败不打断本地终端
    }
  })
  return entry.queue
}

function scheduleFlush(entry) {
  if (!entry || entry.finished) return
  if (entry.timer) return
  entry.timer = setTimeout(() => {
    entry.timer = null
    flushEntryOutput(entry)
  }, REPORT_FLUSH_MS)
}

function queueReportChunk(entry, text) {
  if (!entry || !text) return
  appendReportBuffer(entry, text)
  if (!entry.readyResolved) return
  if (!entry.registered) {
    entry.buffer = ''
    return
  }
  if (entry.buffer.length >= REPORT_FLUSH_BYTES) flushEntryOutput(entry)
  else scheduleFlush(entry)
}

function blockFinishPayload(block) {
  if (block.status === 'interrupted') {
    return {
      status: 'interrupted',
      reason: 'app_quit',
      error: block.error || '应用退出，命令被中断',
      duration_ms: Math.max(0, Number(block.durationMs) || 0),
    }
  }
  if (block.status === 'cancelled') {
    return {
      status: 'killed',
      exit_code: block.exitCode,
      reason: 'user_kill',
      error: block.error || '',
      duration_ms: Math.max(0, Number(block.durationMs) || 0),
    }
  }
  if (block.status === 'failed') {
    const exit = block.exitCode
    let reason = null
    if (exit != null && Number(exit) !== 0) reason = 'nonzero_exit'
    else if (block.error) reason = 'spawn_error'
    return {
      status: 'failed',
      exit_code: exit,
      reason,
      error: block.error || '',
      duration_ms: Math.max(0, Number(block.durationMs) || 0),
    }
  }
  return {
    status: 'exited',
    exit_code: block.exitCode,
    reason: null,
    duration_ms: Math.max(0, Number(block.durationMs) || 0),
  }
}

function finishEntryReport(entry, payload) {
  if (!entry) return Promise.resolve()
  if (entry.timer) {
    clearTimeout(entry.timer)
    entry.timer = null
  }
  const chunk = entry.buffer
  entry.buffer = ''
  entry.finished = true
  entry.queue = entry.queue.then(async () => {
    if (!entry.readyResolved) await entry.ready
    if (!entry.registered) return
    if (chunk) {
      try {
        await appendSessionProcessOutput(entry.block.id, chunk, entry.seq++)
      } catch {
        // 忽略
      }
    }
    try {
      await finishSessionProcess(entry.block.id, payload)
    } catch {
      // 忽略
    }
  })
  entry.queue.finally(() => {
    if (reportEntries.get(entry.block.id) === entry) reportEntries.delete(entry.block.id)
  })
  return entry.queue
}

function withTimeout(promise, ms) {
  return new Promise((resolve) => {
    let done = false
    const finish = (value) => {
      if (done) return
      done = true
      clearTimeout(timer)
      resolve(value)
    }
    const timer = setTimeout(() => finish(null), Math.max(50, ms))
    Promise.resolve(promise)
      .then((value) => finish(value))
      .catch(() => finish(null))
  })
}

/** 退出确认选「退出并终止」：先把本地运行中块标记 interrupted/app_quit 并同步后端，再回执。 */
async function prepareForQuit({ deadlineMs = 800 } = {}) {
  const bridge = shellBridge()
  const runningBlocks = []
  for (const bucket of Object.values(state.sessions)) {
    for (const tab of bucket.tabs) {
      for (const block of tab.blocks) {
        if (block.status === 'running') runningBlocks.push({ tab, block })
      }
    }
  }
  const ops = runningBlocks.map(({ tab, block }) => {
    block.status = 'interrupted'
    block.cancelled = false
    block.error = '应用退出，命令被中断'
    block.durationMs = Math.max(0, Date.now() - Number(block.startedAt || Date.now()))
    if (tab.runningId === block.id) tab.runningId = ''
    const entry = reportEntries.get(block.id)
    if (!entry) {
      if (block.conversationId != null) {
        return finishSessionProcess(block.id, {
          status: 'interrupted',
          reason: 'app_quit',
          error: block.error,
          duration_ms: block.durationMs,
        }).catch(() => {})
      }
      return Promise.resolve()
    }
    return finishEntryReport(entry, blockFinishPayload(block))
  })
  if (ops.length) {
    await withTimeout(Promise.allSettled(ops), Math.max(150, deadlineMs - 120))
  }
  try {
    bridge?.quitReady?.({ ok: true })
  } catch {
    // 忽略
  }
}

// ---------------- 事件分派 ----------------

function handleEvent(event) {
  if (!event || typeof event !== 'object') return
  const id = String(event.id || '')
  const found = findBlock(id)
  if (!found) {
    // 渲染层刷新后丢了块，但主进程仍在跑：退出事件仍同步后端终态
    if (event.type === 'exit' && id) {
      const cancelled = !!event.cancelled
      const exitCode = event.exitCode == null ? null : Number(event.exitCode)
      const failed = !!event.error || exitCode == null || exitCode !== 0
      const payload = cancelled
        ? { status: 'killed', exit_code: exitCode, reason: 'user_kill', error: event.error || '' }
        : failed
          ? { status: 'failed', exit_code: exitCode, reason: exitCode ? 'nonzero_exit' : 'spawn_error', error: event.error || '' }
          : { status: 'exited', exit_code: exitCode }
      if (event.durationMs != null) payload.duration_ms = Number(event.durationMs)
      finishSessionProcess(id, payload).catch(() => {})
    }
    return
  }
  const { tab, block, key, bucket } = found
  const isCurrent =
    key === currentKey() && tab.id === bucket.activeTabId && state.open
  if (event.type === 'data') {
    const text = event.text || ''
    appendOutput(block, text)
    const entry = reportEntries.get(block.id)
    if (entry) queueReportChunk(entry, text)
    if (!isCurrent) tab.unread = true
    return
  }
  if (event.type !== 'exit') return
  if (block.status !== 'running') return
  const exitCode = event.exitCode == null ? null : Number(event.exitCode)
  const error = String(event.error || '')
  const failed = !!error || exitCode == null || exitCode !== 0
  block.exitCode = exitCode
  block.error = error
  block.cancelled = !!event.cancelled
  block.durationMs = Number.isFinite(Number(event.durationMs))
    ? Number(event.durationMs)
    : Math.max(0, Date.now() - block.startedAt)
  if (event.cwd) {
    block.cwd = String(event.cwd)
    tab.cwd = String(event.cwd)
  }
  if (block.cancelled) block.status = 'cancelled'
  else if (failed) block.status = 'failed'
  else block.status = 'done'
  if (tab.runningId === id) tab.runningId = ''
  if (!isCurrent) tab.unread = true
  const entry = reportEntries.get(block.id)
  if (entry) {
    const payload = blockFinishPayload(block)
    if (entry.finished) {
      // 退出前已被 quit prepare 标记 interrupted：不覆盖 first-terminal-wins 的后端状态
    } else {
      void finishEntryReport(entry, payload)
    }
  }
  if (isTerminalFailure(block) && block.origin === 'assistant' && block.autoAnalyze) {
    void requestTerminalAnalysis(block, { auto: true })
  }
}

/** 确保桌面桥事件监听已挂载（ChatView / MarkdownContent / TerminalPanel 均可调用）。 */
export function initTerminal() {
  ensureBridge()
}

export function ensureTerminalInfo() {
  if (!terminalSupported()) return Promise.resolve(null)
  ensureBridge()
  if (state.infoLoaded && !state.infoError) return Promise.resolve(state)
  if (infoPromise) return infoPromise
  const bridge = shellBridge()
  infoPromise = Promise.resolve()
    .then(() => bridge.terminalInfo?.())
    .then((info) => {
      state.infoLoaded = true
      if (!info) return state
      if (info.error) state.infoError = String(info.error)
      else state.infoError = ''
      if (info.shell) state.shell = String(info.shell)
      if (info.defaultCwd) state.defaultCwd = String(info.defaultCwd)
      if (info.instanceId) state.instanceId = String(info.instanceId)
      for (const bucket of Object.values(state.sessions)) {
        for (const tab of bucket.tabs) {
          if (!tab.cwd) tab.cwd = state.context.workspace || state.defaultCwd || ''
        }
      }
      // 启动对账：非当前实例/已不在主进程存活列表的 terminal running 行标 interrupted/unexpected_exit
      const instanceId = state.instanceId
      if (instanceId && reconciledInstance !== instanceId) {
        reconciledInstance = instanceId
        const aliveIds = Array.isArray(info.activeIds) ? info.activeIds.map(String) : []
        reconcileSessionProcesses({ instance_id: instanceId, alive_ids: aliveIds }).catch(() => {})
      }
      return state
    })
    .catch((error) => {
      state.infoLoaded = true
      state.infoError = error?.message || '终端不可用'
      return state
    })
    .finally(() => {
      infoPromise = null
    })
  return infoPromise
}

export function openPanel() {
  ensureBridge()
  state.open = true
  const active = getActiveTab()
  if (active) active.unread = false
  writeStorage(STORAGE_OPEN, '1')
  void ensureTerminalInfo()
}

export function closePanel() {
  state.open = false
  writeStorage(STORAGE_OPEN, '0')
}

export function togglePanel() {
  if (state.open) closePanel()
  else openPanel()
}

export function selectTerminalTab(tabId) {
  const bucket = bucketFor(currentKey())
  const tab = findTab(tabId)
  if (!tab) return false
  bucket.activeTabId = tab.id
  tab.unread = false
  return true
}

/** 新建标签页并设为当前（默认打开面板并聚焦输入）。 */
export function createTerminalTab({ cwd = '', select = true } = {}) {
  const tab = createTab({ cwd, select, bucketKey: currentKey() })
  if (select) {
    state.activeTabId = tab.id
    tab.unread = false
    openPanel()
  }
  return tab
}

/** 关闭标签页：最后一个标签关闭后自动补一个空标签并收起面板。 */
export function closeTerminalTab(tabId, { killRunning = false } = {}) {
  const bucket = bucketFor(currentKey())
  const index = bucket.tabs.findIndex((tab) => tab.id === tabId)
  if (index < 0) return { ok: false, error: '标签页不存在' }
  const tab = bucket.tabs[index]
  if (tab.runningId && !killRunning) {
    return { ok: false, error: '标签页有命令正在运行，请先停止或确认关闭' }
  }
  if (tab.runningId) {
    const bridge = shellBridge()
    try {
      bridge?.terminalKill?.({ id: tab.runningId })
    } catch {
      // 忽略
    }
    const entry = reportEntries.get(tab.runningId)
    if (entry) {
      entry.block.status = 'cancelled'
      entry.block.durationMs = Math.max(
        0,
        Date.now() - Number(entry.block.startedAt || Date.now()),
      )
      finishEntryReport(entry, blockFinishPayload(entry.block))
    }
  }
  bucket.tabs.splice(index, 1)
  if (!bucket.tabs.length) {
    const fresh = createTab({ select: true, bucketKey: currentKey() })
    bucket.activeTabId = fresh.id
    closePanel()
    return { ok: true, closedPanel: true }
  }
  if (bucket.activeTabId === tabId) {
    const next = bucket.tabs[Math.min(index, bucket.tabs.length - 1)]
    bucket.activeTabId = next.id
    next.unread = false
  }
  return { ok: true }
}

export function setTerminalContext({
  conversationId = null,
  workspace = '',
  title = '',
} = {}) {
  const prevId = state.context.conversationId ?? null
  const prevKey = convKey(prevId)
  const prevWorkspace = state.context.workspace
  const nextId = conversationId ?? null
  const nextKey = convKey(nextId)
  const nextWorkspace = String(workspace || '').trim()
  const nextTitle = String(title || '').trim()
  state.context.conversationId = nextId
  state.context.workspace = nextWorkspace
  state.context.conversationTitle = nextTitle

  // 新会话首条消息创建会话：把 new 桶迁移到真实会话，避免命令/历史留在“新对话”桶
  if (prevKey === 'new' && nextKey !== 'new') {
    const fresh = state.sessions.new
    const hasContent =
      fresh &&
      fresh.tabs.some(
        (tab) => tab.blocks.length > 0 || tab.runningId || tab.inputDraft,
      )
    if (hasContent) {
      const existing = state.sessions[nextKey]
      const existingEmpty =
        !existing ||
        existing.tabs.every(
          (tab) => tab.blocks.length === 0 && !tab.runningId && !tab.inputDraft,
        )
      // 只迁移到刚创建的空会话桶；切到已有旧会话时不动 new 桶（其他会话后台继续）
      if (existingEmpty) {
        state.sessions[nextKey] = fresh
        delete state.sessions.new
        const migrated = bucketFor(nextKey)
        for (const tab of migrated.tabs) {
          for (const block of tab.blocks) {
            if (block.conversationId == null) {
              block.conversationId = nextId
              if (block.status === 'running') {
                const entry = reportEntries.get(block.id)
                if (entry && !entry.registered && !entry.finished) {
                  beginBlockReporting(block, tab, { pid: block.pid })
                }
              }
            }
          }
        }
      }
    }
  }

  const bucket = bucketFor(nextKey)
  if (!bucket.tabs.length) {
    createTab({
      cwd: nextWorkspace || state.defaultCwd || '',
      select: true,
      bucketKey: nextKey,
    })
  }
  if (bucket.activeTabId && !bucket.tabs.some((tab) => tab.id === bucket.activeTabId)) {
    bucket.activeTabId = bucket.tabs[0]?.id || ''
  }
  const tab = getActiveTab(nextKey)
  if (tab && !tab.runningId && prevWorkspace !== nextWorkspace) {
    tab.cwd = nextWorkspace || state.defaultCwd || tab.cwd || ''
  }
  if (tab && !tab.cwd) tab.cwd = nextWorkspace || state.defaultCwd || ''
}

export function setTerminalAnalysisHandler(handler) {
  analysisHandler = typeof handler === 'function' ? handler : null
}

export function formatBlockStatus(block) {
  if (!block) return ''
  if (block.status === 'running') return '运行中'
  if (block.status === 'cancelled') return '已取消'
  if (block.status === 'interrupted') return '已中断'
  if (block.status === 'done') return `exit ${block.exitCode ?? 0}`
  if (block.exitCode != null) return `exit ${block.exitCode}`
  return '启动失败'
}

export function formatBlockDuration(block) {
  if (!block || block.status === 'running') return ''
  return formatTerminalDuration(block.durationMs)
}

export function rememberHistory(command) {
  const text = String(command || '').trim()
  if (!text) return
  const history = state.history
  if (history[history.length - 1] !== text) history.push(text)
  while (history.length > MAX_HISTORY) history.shift()
  writeStorage(STORAGE_HISTORY, JSON.stringify(history))
}

export function clearBlocks(tabId = '') {
  const bucket = bucketFor(currentKey())
  const tab = tabId ? findTab(tabId) : getActiveTab()
  if (!tab) return
  if (tab.runningId) {
    tab.blocks = tab.blocks.filter(
      (block) => block.id === tab.runningId || block.status === 'running',
    )
  } else {
    tab.blocks = []
  }
  // 清掉的终态块对应上报状态已结束（无需额外清理）
  void bucket
}

/** 执行一条命令（当前会话当前标签页一次只允许一条运行中命令；助手来源忙碌时自动新开标签页）。 */
export async function runCommand({
  command,
  cwd = '',
  origin = 'manual',
  autoAnalyze = false,
  tabId = '',
} = {}) {
  const text = String(command || '').trim()
  if (!text) return { ok: false, error: '命令为空' }
  if (!terminalSupported()) {
    return { ok: false, error: '当前不是桌面客户端或版本不支持本地终端' }
  }
  ensureBridge()
  let tab = tabId ? findTab(tabId) : getActiveTab()
  if (!tab) tab = createTab({ select: true })
  if (tab.runningId) {
    if (origin === 'assistant') {
      tab = createTab({ cwd: cwd || tab.cwd || initialCwd(), select: true })
    } else {
      return {
        ok: false,
        error: '当前终端标签页正在运行命令，请等待完成、先停止或新建标签页',
      }
    }
  }
  const bridge = shellBridge()
  const targetCwd =
    String(cwd || '').trim() ||
    tab.cwd ||
    state.context.workspace ||
    state.defaultCwd ||
    ''
  const block = {
    id: nextId(),
    command: text,
    cwd: targetCwd,
    origin: origin === 'assistant' ? 'assistant' : 'manual',
    conversationId: state.context.conversationId ?? null,
    conversationTitle: state.context.conversationTitle || '',
    tabId: tab.id,
    pid: null,
    autoAnalyze: !!autoAnalyze && origin === 'assistant',
    status: 'running',
    exitCode: null,
    error: '',
    output: '',
    durationMs: 0,
    startedAt: Date.now(),
    cancelled: false,
    analysisStatus: '',
    analysisNote: '',
    analysisBusy: false,
  }
  const wasEmpty = tab.blocks.length === 0
  tab.blocks.push(block)
  const liveBlock = tab.blocks[tab.blocks.length - 1]
  while (tab.blocks.length > MAX_BLOCKS) {
    const index = tab.blocks.findIndex(
      (item) => item.status !== 'running' && item.id !== tab.runningId,
    )
    if (index < 0) break
    tab.blocks.splice(index, 1)
  }
  if (wasEmpty && tab.autoTitle) {
    const title = shortCommandTitle(text)
    if (title) tab.title = title
  }
  tab.runningId = liveBlock.id
  state.activeTabId = tab.id
  tab.unread = false
  openPanel()
  createReportEntry(liveBlock, tab)
  try {
    const result = await bridge.terminalRun({
      id: liveBlock.id,
      command: text,
      cwd: targetCwd,
      conversationId: liveBlock.conversationId,
      conversationTitle: liveBlock.conversationTitle || state.context.conversationTitle || '',
      tabId: tab.id,
      origin: liveBlock.origin,
    })
    if (!result || result.ok === false) {
      if (liveBlock.status === 'running') {
        const message = String(result?.error || '启动终端失败')
        liveBlock.status = 'failed'
        liveBlock.error = message
        liveBlock.durationMs = Math.max(0, Date.now() - liveBlock.startedAt)
        if (tab.runningId === liveBlock.id) tab.runningId = ''
        if (liveBlock.autoAnalyze) void requestTerminalAnalysis(liveBlock, { auto: true })
      }
      reportEntries.delete(liveBlock.id)
      return { ok: false, error: result?.error || '启动终端失败', block: liveBlock }
    }
    if (result.cwd && liveBlock.status === 'running') {
      liveBlock.cwd = String(result.cwd)
      tab.cwd = String(result.cwd)
    }
    if (result.pid != null) liveBlock.pid = result.pid
    if (liveBlock.status === 'running') {
      beginBlockReporting(liveBlock, tab, { pid: result.pid, cwd: liveBlock.cwd })
    }
    return { ok: true, block: liveBlock, tabId: tab.id }
  } catch (error) {
    if (liveBlock.status === 'running') {
      const message = error?.message || '启动终端失败'
      liveBlock.status = 'failed'
      liveBlock.error = message
      liveBlock.durationMs = Math.max(0, Date.now() - liveBlock.startedAt)
      if (tab.runningId === liveBlock.id) tab.runningId = ''
      if (liveBlock.autoAnalyze) void requestTerminalAnalysis(liveBlock, { auto: true })
    }
    reportEntries.delete(liveBlock.id)
    return { ok: false, error: error?.message || '启动终端失败', block: liveBlock }
  }
}

/** 助手回复代码块里的「在终端执行」：运行并在失败时自动发回对话分析。 */
export function runAssistantCommand(command, { cwd = '' } = {}) {
  return runCommand({ command, cwd, origin: 'assistant', autoAnalyze: true })
}

export function killRunningCommand(tabId = '') {
  const tab = tabId ? findTab(tabId) : getActiveTab()
  const id = tab?.runningId
  if (!id) return { ok: false, error: '没有运行中的命令' }
  const bridge = shellBridge()
  if (!bridge || typeof bridge.terminalKill !== 'function') {
    return { ok: false, error: '桌面终端桥不可用' }
  }
  try {
    const result = bridge.terminalKill({ id })
    if (result && typeof result.then === 'function') {
      return result
    }
    return result || { ok: true }
  } catch (error) {
    return { ok: false, error: error?.message || '停止失败' }
  }
}

/** 某个会话（含 new）当前运行中的终端命令数。 */
export function terminalRunningCountFor(conversationId) {
  const key = convKey(conversationId)
  const bucket = state.sessions[key]
  if (!bucket) return 0
  let count = 0
  for (const tab of bucket.tabs) {
    if (tab.runningId) count += 1
  }
  return count
}

/** 杀掉某个会话的本地运行中终端命令（删除会话/停止并关闭前调用）。 */
export function stopConversationCommands(conversationId) {
  const key = convKey(conversationId)
  const bucket = state.sessions[key]
  if (!bucket) return 0
  const bridge = shellBridge()
  let killed = 0
  for (const tab of bucket.tabs) {
    if (!tab.runningId) continue
    const id = tab.runningId
    try {
      bridge?.terminalKill?.({ id })
    } catch {
      // 忽略
    }
    killed += 1
    const found = findBlock(id)
    if (found) {
      const { block } = found
      block.cancelled = true
      block.status = 'cancelled'
      block.durationMs = Math.max(0, Date.now() - Number(block.startedAt || Date.now()))
      if (tab.runningId === id) tab.runningId = ''
      const entry = reportEntries.get(id)
      if (entry) finishEntryReport(entry, blockFinishPayload(block))
    }
  }
  return killed
}

/** 会话删除后移除其终端桶（历史块不再保留）。 */
export function dropTerminalSession(conversationId) {
  const key = convKey(conversationId)
  stopConversationCommands(conversationId)
  if (state.sessions[key]) delete state.sessions[key]
}

/** 让 AI 分析失败命令：auto=true 时由退出事件触发，手动点击时 auto=false。 */
export async function requestTerminalAnalysis(block, { auto = false } = {}) {
  if (!isTerminalFailure(block)) return false
  if (block.analysisBusy) return false
  if (!analysisHandler) {
    block.analysisNote = '请回到对话页后再让 AI 分析'
    return false
  }
  if (auto && block.analysisStatus === 'auto-sent') return false
  block.analysisBusy = true
  let ok
  try {
    ok = await analysisHandler(block, { auto })
  } catch {
    ok = false
  } finally {
    block.analysisBusy = false
  }
  if (ok) {
    block.analysisStatus = auto ? 'auto-sent' : 'manual-sent'
    block.analysisNote = auto ? '已自动发送到对话分析' : '已发送到对话分析'
    return true
  }
  if (!auto) block.analysisNote = '发送失败，请稍后重试'
  return false
}

export function terminalFailurePrompt(block) {
  return buildTerminalFailurePrompt(block)
}

/** 全局（所有会话）运行中的终端命令数（头部终端按钮角标 / 托盘提示用）。 */
export const terminalRunningCount = computed(() => {
  let count = 0
  for (const bucket of Object.values(state.sessions)) {
    for (const tab of bucket.tabs) {
      if (tab.runningId) count += 1
    }
  }
  return count
})

export const terminalState = state
