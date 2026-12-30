/** 会话运行态灯：纯逻辑（Node 可测）。 */

export const LAST_SEEN_KEY = 'rag_session_last_seen'

const HANDOFF_MAP = {
  queued: { state: 'queued', key: 'queued', label: '排队中' },
  running: { state: 'running', key: 'running', label: '生成中' },
  waiting_approval: {
    state: 'waiting',
    kind: 'approval',
    key: 'waiting-approval',
    label: '等待审批',
  },
  done: { state: 'completed', key: 'completed', label: '已完成' },
  failed: { state: 'failed', key: 'failed', label: '运行失败' },
}

const WAITING_LABELS = {
  approval: { state: 'waiting', kind: 'approval', key: 'waiting-approval', label: '等待审批' },
  plan: { state: 'waiting', kind: 'plan', key: 'waiting-plan', label: '等待确认计划' },
  question: { state: 'waiting', kind: 'question', key: 'waiting-question', label: '等待回答' },
}

function ts(value) {
  const n = Date.parse(value || '')
  return Number.isFinite(n) ? n : 0
}

/** 后端 `{statuses: {"12": {...}}}` → `{12: {...}}`（数字键）。 */
export function parseStatuses(payload) {
  const out = {}
  const statuses = payload?.statuses || {}
  for (const [rawId, entry] of Object.entries(statuses)) {
    const id = Number(rawId)
    if (!Number.isFinite(id) || !entry || !entry.state) continue
    out[id] = entry
  }
  return out
}

/**
 * 合并轮询结果：服务端已不再返回的 running/waiting 视为过期清掉；
 * completed/failed 保留（服务端会留 24h）；updated_at 更旧的条目忽略。
 */
export function mergeStatuses(prev, next) {
  const out = { ...(prev || {}) }
  for (const [rawId, entry] of Object.entries(out)) {
    if (!next[rawId] && (entry.state === 'running' || entry.state === 'waiting')) {
      delete out[rawId]
    }
  }
  for (const [rawId, entry] of Object.entries(next || {})) {
    const old = out[rawId]
    if (old && ts(entry.updated_at) && ts(old.updated_at) > ts(entry.updated_at)) continue
    out[rawId] = entry
  }
  return out
}

export function isUnread(entry, lastSeen) {
  if (!entry) return false
  if (entry.state !== 'completed' && entry.state !== 'failed') return false
  const at = ts(entry.completed_at || entry.updated_at)
  return at > (Number(lastSeen) || 0)
}

/**
 * 解析某会话应显示的灯。
 * opts: { active, loading, activeWaitingKind, lastSeen, handoffStatus }
 */
export function dotFor(status, opts = {}) {
  const {
    active,
    loading,
    activeWaitingKind,
    lastSeen,
    handoffStatus,
    handoffUpdatedAt,
  } = opts
  if (active) {
    if (activeWaitingKind && WAITING_LABELS[activeWaitingKind]) {
      return WAITING_LABELS[activeWaitingKind]
    }
    if (loading) return { state: 'running', key: 'running', label: '生成中' }
  }
  if (status) {
    if (status.state === 'running') {
      return { state: 'running', key: 'running', label: '生成中' }
    }
    if (status.state === 'waiting') {
      const kind = status.waiting?.kind
      if (kind && WAITING_LABELS[kind]) return WAITING_LABELS[kind]
      return { state: 'waiting', kind: 'approval', key: 'waiting-approval', label: '等待确认' }
    }
    if (status.state === 'completed' && isUnread(status, lastSeen)) {
      return { state: 'completed', key: 'completed', label: '已完成（未读）' }
    }
    if (status.state === 'failed' && isUnread(status, lastSeen)) {
      return { state: 'failed', key: 'failed', label: '运行失败' }
    }
  }
  if (handoffStatus && HANDOFF_MAP[handoffStatus]) {
    const mapped = HANDOFF_MAP[handoffStatus]
    if (mapped.state === 'completed' || mapped.state === 'failed') {
      // 交接子会话没有运行时条目：用会话 updated_at 判断是否完成未读
      return ts(handoffUpdatedAt) > (Number(lastSeen) || 0) ? mapped : null
    }
    return mapped
  }
  return null
}

/**
 * 当前处于「等待输入」的会话数（审批 / 计划确认 / 提问）。
 * 供桌面端托盘提示（「N 个会话等待输入」）使用：与侧栏状态灯同一口径
 * （轮询状态 + 当前会话即时挂起 + 交接子会话等待审批）。
 */
export function countWaitingSessions(sessions, statuses, opts = {}) {
  const map = statuses && typeof statuses === 'object' ? statuses : {}
  const ids = new Set()
  for (const session of sessions || []) {
    if (!session || session.id == null) continue
    const active = session.id === opts.activeId
    const dot = dotFor(map[session.id], {
      active,
      loading: active ? !!opts.activeRunning : false,
      activeWaitingKind: active ? opts.activeWaitingKind || '' : '',
      lastSeen: (opts.lastSeen || {})[session.id],
      handoffStatus: session.handoff_status || '',
      handoffUpdatedAt: session.updated_at,
    })
    if (dot && dot.state === 'waiting') ids.add(String(session.id))
  }
  if (opts.activeId != null && opts.activeWaitingKind) ids.add(String(opts.activeId))
  return ids.size
}

export function readLastSeen(storage = globalThis.localStorage) {
  try {
    const raw = storage?.getItem?.(LAST_SEEN_KEY)
    const parsed = raw ? JSON.parse(raw) : {}
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

export function writeLastSeen(map, storage = globalThis.localStorage) {
  try {
    const cutoff = Date.now() - 30 * 24 * 3600 * 1000
    const trimmed = {}
    for (const [id, at] of Object.entries(map || {})) {
      if (Number(at) > cutoff) trimmed[id] = Number(at)
    }
    storage?.setItem?.(LAST_SEEN_KEY, JSON.stringify(trimmed))
    return trimmed
  } catch {
    return map || {}
  }
}
