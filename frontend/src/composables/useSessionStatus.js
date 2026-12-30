/** 会话运行态：5s 轮询批量状态接口 + 本地即时状态与已读时间。 */

import { ref } from 'vue'

import { getAgentStatuses } from '../api/agent.js'
import {
  LAST_SEEN_KEY,
  dotFor,
  mergeStatuses,
  parseStatuses,
  readLastSeen,
  writeLastSeen,
} from '../utils/sessionStatus.js'

const POLL_MS = 5000

export function useSessionStatus() {
  const statuses = ref({})
  const lastSeen = ref(readLastSeen())
  let timer = null
  let idGetter = () => []

  async function refresh(ids) {
    const list = (ids || idGetter() || []).filter((id) => Number.isFinite(Number(id)))
    if (!list.length) return
    try {
      const payload = await getAgentStatuses(list)
      statuses.value = mergeStatuses(statuses.value, parseStatuses(payload))
    } catch {
      // 状态灯失败静默：下次轮询重试，不打扰主流程
    }
  }

  function pollNow(ids) {
    return refresh(ids)
  }

  function tick() {
    if (typeof document !== 'undefined' && document.hidden) return
    refresh()
  }

  function start(getIds) {
    if (typeof getIds === 'function') idGetter = getIds
    if (timer == null) timer = setInterval(tick, POLL_MS)
    tick()
  }

  function stop() {
    if (timer != null) {
      clearInterval(timer)
      timer = null
    }
  }

  function markSeen(id) {
    if (id == null) return
    lastSeen.value = writeLastSeen({ ...lastSeen.value, [id]: Date.now() })
  }

  function forget(id) {
    if (id == null) return
    const nextStatuses = { ...statuses.value }
    delete nextStatuses[id]
    statuses.value = nextStatuses
    const nextSeen = { ...lastSeen.value }
    delete nextSeen[id]
    lastSeen.value = writeLastSeen(nextSeen)
  }

  /** 本地即时状态（发送/挂起/悬浮卡提交），等下次轮询被服务端校准。 */
  function markLocal(id, state, extra = {}) {
    if (id == null) return
    statuses.value = {
      ...statuses.value,
      [id]: {
        ...(statuses.value[id] || {}),
        ...extra,
        state,
        updated_at: new Date().toISOString(),
      },
    }
  }

  function dot(id, opts = {}) {
    return dotFor(statuses.value[id], {
      ...opts,
      lastSeen: lastSeen.value[id],
    })
  }

  return {
    statuses,
    lastSeen,
    LAST_SEEN_KEY,
    refresh,
    pollNow,
    start,
    stop,
    markSeen,
    forget,
    markLocal,
    dot,
  }
}
