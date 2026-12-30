/**
 * 全局右键菜单（单例状态）与复制/路径小工具。
 * 任意组件调用 openContextMenu(event, items) 即可弹出；由 App.vue 挂载的
 * ContextMenu.vue 渲染（Teleport 到 body，层级高于对话框）。
 *
 * items: [{ label, action, hint?, danger?, disabled? } | { divider: true } | { heading: '...' }]
 */
import { reactive } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'

export const contextMenuState = reactive({
  open: false,
  x: 0,
  y: 0,
  title: '',
  items: [],
  seq: 0,
})

export function openContextMenu(event, items, { title = '' } = {}) {
  const list = Array.isArray(items) ? items.filter(Boolean) : []
  if (!list.length) return
  if (event && typeof event.preventDefault === 'function') event.preventDefault()
  if (event && typeof event.stopPropagation === 'function') event.stopPropagation()
  const x = Number(event?.clientX ?? 0) || 0
  const y = Number(event?.clientY ?? 0) || 0
  contextMenuState.title = String(title || '')
  contextMenuState.items = list
  contextMenuState.x = x
  contextMenuState.y = y
  contextMenuState.seq += 1
  contextMenuState.open = true
}

export function closeContextMenu() {
  if (!contextMenuState.open) return
  contextMenuState.open = false
  contextMenuState.items = []
  contextMenuState.title = ''
}

/** 复制文本到剪贴板（优先 async clipboard，失败回退隐藏 textarea）。 */
export async function copyText(text, successMessage = '已复制') {
  const value = String(text ?? '')
  if (!value) return false
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value)
      ElMessage.success(successMessage)
      return true
    }
  } catch {
    // 回退 execCommand
  }
  try {
    const el = document.createElement('textarea')
    el.value = value
    el.setAttribute('readonly', 'readonly')
    el.style.position = 'fixed'
    el.style.left = '-9999px'
    el.style.top = '-9999px'
    document.body.appendChild(el)
    el.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(el)
    if (ok) {
      ElMessage.success(successMessage)
      return true
    }
  } catch {
    // 忽略，下方统一提示
  }
  ElMessage.error('复制失败')
  return false
}

/** 路径最后一段（兼容 Windows 反斜杠与 POSIX 斜杠）。 */
export function baseName(path) {
  const raw = String(path || '').trim().replace(/[\\/]+$/, '')
  if (!raw) return ''
  const index = Math.max(raw.lastIndexOf('\\'), raw.lastIndexOf('/'))
  return index >= 0 ? raw.slice(index + 1) : raw
}

/** 拼接展示用路径：相对路径拼到工作区后面；已是绝对路径则原样返回。 */
export function joinDisplayPath(base, path) {
  const rel = String(path || '').trim()
  if (!rel) return String(base || '').trim()
  if (/^([A-Za-z]:[\\/]|[\\/])/.test(rel)) return rel
  const root = String(base || '').trim()
  if (!root) return rel
  const sep = root.includes('\\') ? '\\' : '/'
  const cleanRoot = root.replace(/[\\/]+$/, '')
  const cleanRel = rel.replace(/^[\\/]+/, '').replace(/[\\/]+/g, sep)
  return `${cleanRoot}${sep}${cleanRel}`
}
