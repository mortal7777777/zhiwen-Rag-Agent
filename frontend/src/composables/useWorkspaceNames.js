/**
 * 工作区正式名称（跨组件单例）：
 * - 默认 = 路径最后一段文件夹名；
 * - 用户在会话列表 / 会话面板 / 工作区选择框中修改后持久化到后端 app_meta；
 * - 所有显示与工作区选项共用 workspaceNameFor(path)。
 */
import { reactive } from 'vue'
import { listWorkspaces, setWorkspaceName, trustWorkspace, untrustWorkspace } from '../api'

export const workspaceNamesState = reactive({
  loaded: false,
  loading: false,
  // 旧后端无 strict_mode 字段时按严格档处理
  strictMode: true,
  items: [],
  names: {},
})

function workspaceEntry(path) {
  const key = normalizeKey(path)
  if (!key) return null
  return workspaceNamesState.items.find((item) => normalizeKey(item.path) === key) || null
}

/** 工作区是否已信任（空路径 = 默认工作区不绑定目录，视为可用；日常档无需信任）。 */
export function isWorkspaceTrusted(path) {
  const raw = String(path || '').trim()
  if (!raw || !workspaceNamesState.strictMode) return true
  const entry = workspaceEntry(raw)
  return !!(entry && entry.trusted)
}

/** 工作区是否默认工作区（后端兜底标记；未加载/未知返回 false）。 */
export function isDefaultWorkspace(path) {
  const entry = workspaceEntry(path)
  return !!(entry && entry.is_default)
}

export function workspaceTrustedState(path) {
  const raw = String(path || '').trim()
  if (!raw) return { known: true, trusted: true, isDefault: true }
  if (!workspaceNamesState.strictMode) {
    return { known: true, trusted: true, isDefault: false }
  }
  const entry = workspaceEntry(raw)
  if (!entry) return { known: workspaceNamesState.loaded, trusted: false, isDefault: false }
  return { known: true, trusted: !!entry.trusted, isDefault: !!entry.is_default }
}

function normalizeKey(path) {
  return String(path || '')
    .trim()
    .replace(/\\/g, '/')
    .replace(/\/+$/, '')
    .toLowerCase()
}

export function workspaceDefaultName(path) {
  const raw = String(path || '').trim()
  if (!raw) return '默认工作区'
  const trimmed = raw.replace(/[\\/]+$/, '')
  const index = Math.max(trimmed.lastIndexOf('\\'), trimmed.lastIndexOf('/'))
  const base = index >= 0 ? trimmed.slice(index + 1) : trimmed
  return base || raw
}

/** 工作区显示名：自定义正式名称优先，否则回退文件夹名；空路径 = 默认工作区。 */
export function workspaceNameFor(path) {
  const raw = String(path || '').trim()
  if (!raw) return '默认工作区'
  const key = normalizeKey(raw)
  return workspaceNamesState.names[key] || workspaceDefaultName(raw)
}

function applyItems(items) {
  const nextItems = []
  const nextNames = {}
  for (const item of Array.isArray(items) ? items : []) {
    const path = String(item?.path || '').trim()
    if (!path) continue
    const name = String(item?.name || '').trim() || workspaceDefaultName(path)
    const hasTrustField = !!(item && Object.prototype.hasOwnProperty.call(item, 'trusted'))
    nextItems.push({
      path,
      name,
      default_name: String(item?.default_name || '').trim() || workspaceDefaultName(path),
      custom: !!item?.custom,
      conversation_count: Number(item?.conversation_count) || 0,
      // 旧后端无 trusted 字段时按受信处理，避免升级前后的界面突然全变“未信任”
      trusted: hasTrustField ? !!item?.trusted : true,
      is_default: !!item?.is_default,
    })
    nextNames[normalizeKey(path)] = name
  }
  workspaceNamesState.items = nextItems
  workspaceNamesState.names = nextNames
  workspaceNamesState.loaded = true
}

let inflightLoad = null

/** 从后端加载已知工作区与正式名称（失败保持本地默认名，不打断对话）。 */
export async function loadWorkspaceNames(options = {}) {
  const force = !!options?.force
  if (inflightLoad) {
    if (!force) return inflightLoad
    await inflightLoad.catch(() => {})
  }
  workspaceNamesState.loading = true
  inflightLoad = (async () => {
    try {
      const data = await listWorkspaces()
      if (typeof data?.strict_mode === 'boolean') {
        workspaceNamesState.strictMode = data.strict_mode
      }
      applyItems(data?.items || [])
    } catch {
      // 旧后端 / 离线：保留当前名称表
    } finally {
      workspaceNamesState.loading = false
    }
    return workspaceNamesState.items
  })()
  try {
    return await inflightLoad
  } finally {
    inflightLoad = null
  }
}

/** 保存工作区正式名称（空名恢复默认文件夹名），成功后刷新名称表。 */
export async function renameWorkspace(path, name) {
  const raw = String(path || '').trim()
  if (!raw) throw new Error('缺少工作区路径')
  const result = await setWorkspaceName(raw, String(name || ''))
  const resolved = String(result?.name || '').trim() || workspaceDefaultName(raw)
  workspaceNamesState.names = {
    ...workspaceNamesState.names,
    [normalizeKey(raw)]: resolved,
  }
  await loadWorkspaceNames({ force: true })
  return result
}

/** 信任工作区并刷新列表（信任后工作区接口/撤销改动/Git 信息才可用）。 */
export async function trustWorkspaceAndRefresh(path) {
  const raw = String(path || '').trim()
  if (!raw) throw new Error('缺少工作区路径')
  const result = await trustWorkspace(raw)
  await loadWorkspaceNames({ force: true })
  return result
}

/** 撤销工作区信任并刷新列表。 */
export async function untrustWorkspaceAndRefresh(path) {
  const raw = String(path || '').trim()
  if (!raw) throw new Error('缺少工作区路径')
  const result = await untrustWorkspace(raw)
  await loadWorkspaceNames({ force: true })
  return result
}
