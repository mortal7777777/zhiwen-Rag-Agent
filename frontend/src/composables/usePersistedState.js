/**
 * localStorage 持久化的轻量 ref：页面刷新后恢复输入/筛选状态。
 *
 * 只适合小体量 JSON（草稿、筛选条件、开关）；读写失败（隐私模式/配额满）
 * 一律静默忽略，退回内存态，不影响页面使用。
 */
import { ref, watch } from 'vue'

export function readStoredJson(key, fallback) {
  try {
    const raw = localStorage.getItem(key)
    if (raw == null) return fallback
    return JSON.parse(raw)
  } catch {
    return fallback
  }
}

export function writeStoredJson(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // ignore
  }
}

/** 存储值与 fallback 形状不一致（旧版本/手工改坏）时退回 fallback */
function sameShape(value, fallback) {
  if (Array.isArray(fallback)) return Array.isArray(value)
  if (fallback === null) return true
  return typeof value === typeof fallback
}

export function usePersistedRef(key, fallback) {
  const loaded = readStoredJson(key, fallback)
  const state = ref(sameShape(loaded, fallback) ? loaded : fallback)
  watch(
    state,
    (value) => writeStoredJson(key, value),
    { deep: true },
  )
  return state
}
