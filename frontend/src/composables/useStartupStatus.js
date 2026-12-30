/**
 * 启动状态轮询（2026-12-17 启动优化）：
 * 桌面端在核心 livez 就绪后立刻打开主窗口，OpenSearch / 知识库在后台继续启动。
 * 这里轮询 /api/readyz（令牌豁免），在全局顶部展示「知识库索引服务启动中」横幅；
 * 就绪后隐藏，并让已打开的知识库页自动刷新一次状态。
 */
import { computed, reactive } from 'vue'

const POLL_MS = 2000
const SLOW_POLL_MS = 5000
const MAX_STARTING_MS = 120000
// 后端 /api/readyz 最慢一档是 OpenSearch 探活超时（2s）+ 队列余量；
// 4s 会把它误判成"无法连接后端服务"（2026-12-22 启动期实测），放宽到 8s。
const PROBE_TIMEOUT_MS = 8000

const state = reactive({
  phase: 'idle', // idle | checking | starting | ready | degraded | offline
  ready: null,
  detail: '',
  dismissed: false,
  consecutiveErrors: 0,
})

let timer = null
let startedAt = 0
let inFlight = false

function describeFailures(checks) {
  if (!checks || typeof checks !== 'object') return ''
  return Object.entries(checks)
    .filter(([, item]) => item && item.ok === false)
    .map(([key, item]) => {
      const label = key === 'opensearch' ? 'OpenSearch' : key === 'mysql' ? '数据库' : key
      return `${label}：${item.error || item.status || '未就绪'}`
    })
    .join('；')
}

async function probeOnce() {
  const controller = new AbortController()
  const abortTimer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS)
  try {
    const res = await fetch('/api/readyz', {
      signal: controller.signal,
      cache: 'no-store',
    })
    let data = null
    try {
      data = await res.json()
    } catch {
      data = null
    }
    if (res.ok && data && data.status === 'ok') {
      state.phase = 'ready'
      state.ready = true
      state.detail = ''
      state.consecutiveErrors = 0
      return true
    }
    if (res.status === 503 && data && typeof data === 'object') {
      state.ready = false
      state.consecutiveErrors = 0
      const elapsed = Date.now() - startedAt
      const failed = describeFailures(data.checks)
      if (elapsed > MAX_STARTING_MS) {
        state.phase = 'degraded'
        state.detail = `知识库依赖服务尚未就绪：${failed || '请检查 OpenSearch 与数据库'}`
      } else {
        state.phase = 'starting'
        state.detail = failed
          ? `正在等待依赖服务就绪（${failed}），界面可先使用对话功能…`
          : '正在启动知识库索引服务（OpenSearch 首次启动约 30–90 秒），界面可先使用对话功能…'
      }
      return false
    }
    // 非 503 异常响应（如代理 500 / 网关错误）：按无法连接后端处理
    state.consecutiveErrors += 1
    if (state.consecutiveErrors >= 2) {
      state.phase = 'offline'
      state.ready = false
      state.detail = '无法连接后端服务，正在自动重试…'
    }
    return false
  } catch {
    state.consecutiveErrors += 1
    if (state.consecutiveErrors >= 3) {
      state.phase = 'offline'
      state.ready = false
      state.detail = '无法连接后端服务，正在自动重试…'
    }
    return false
  } finally {
    clearTimeout(abortTimer)
  }
}

async function tick() {
  if (inFlight) return
  inFlight = true
  let done
  try {
    done = await probeOnce()
  } finally {
    inFlight = false
  }
  if (done) {
    stopStartupStatusPolling()
    return
  }
  const delay = state.phase === 'offline' || state.phase === 'degraded' ? SLOW_POLL_MS : POLL_MS
  if (timer !== null) clearTimeout(timer)
  timer = setTimeout(() => {
    timer = null
    tick()
  }, delay)
}

export function startStartupStatusPolling() {
  if (timer !== null || state.phase === 'ready') return
  startedAt = Date.now()
  state.phase = 'checking'
  state.ready = null
  state.consecutiveErrors = 0
  state.detail = ''
  tick()
}

export function stopStartupStatusPolling() {
  if (timer !== null) {
    clearTimeout(timer)
    timer = null
  }
}

export function dismissStartupBanner() {
  state.dismissed = true
}

export const startupStatusState = state

export const startupBanner = computed(() => {
  const phase = state.phase
  const visible =
    !state.dismissed &&
    (phase === 'starting' || phase === 'degraded' || phase === 'offline')
  if (!visible) {
    return { visible: false, busy: false, tone: 'info', text: '' }
  }
  return {
    visible: true,
    busy: phase === 'starting',
    tone: phase === 'offline' ? 'danger' : phase === 'degraded' ? 'warning' : 'info',
    text: state.detail || '正在等待后端服务就绪…',
  }
})
