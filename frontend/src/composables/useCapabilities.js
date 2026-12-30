/**
 * 扩展能力状态（单例）：App / 路由守卫 / 扩展设置页 / ChatView 共用。
 * 未加载或后端旧版本无接口时默认启用（兼容旧服务），拿到快照后按后端为准。
 */
import { reactive } from 'vue'
import { getCapabilities, setCapabilityEnabled } from '../api/capabilities'

const state = reactive({
  loaded: false,
  loading: false,
  error: '',
  core: null,
  extensions: [],
})

let pending = null

function applySnapshot(data) {
  if (!data || typeof data !== 'object') return
  state.core = data.core && typeof data.core === 'object' ? data.core : state.core
  state.extensions = Array.isArray(data.extensions) ? data.extensions : []
  state.loaded = true
  state.error = ''
}

export function loadCapabilities({ force = false, probe = false } = {}) {
  if (!force && state.loaded) return Promise.resolve(state)
  if (!force && pending) return pending
  state.loading = true
  const req = getCapabilities(probe)
    .then((data) => {
      applySnapshot(data)
      return state
    })
    .catch((err) => {
      state.loaded = true
      state.error = err?.response?.data?.detail || err?.message || '能力状态读取失败'
      return state
    })
    .finally(() => {
      state.loading = false
      if (pending === req) pending = null
    })
  pending = req
  return req
}

/** 路由守卫用：未加载时请求一次（失败也放行，由旧行为兜底）。 */
export function ensureCapabilities() {
  return state.loaded ? Promise.resolve(state) : loadCapabilities()
}

export function refreshCapabilities(probe = true) {
  return loadCapabilities({ force: true, probe })
}

export function capabilityState() {
  return state
}

export function capabilityEnabled(capabilityId) {
  if (!state.loaded) return true
  const item = state.extensions.find((ext) => ext.id === capabilityId)
  return item ? !!item.enabled : true
}

export function capabilityInstalled(capabilityId) {
  const item = state.extensions.find((ext) => ext.id === capabilityId)
  return item ? item.installed !== false : true
}

export function extensionInfo(capabilityId) {
  return state.extensions.find((ext) => ext.id === capabilityId) || null
}

export async function toggleCapability(capabilityId, enabled) {
  const res = await setCapabilityEnabled(capabilityId, enabled)
  if (res && res.capabilities) applySnapshot(res.capabilities)
  else await refreshCapabilities(true)
  return res
}
