import { reactive } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { fileKind, isPreviewable } from '../utils/fileLinks'

/**
 * 桌面端本地文件引用：主进程负责路径边界/敏感文件/大小校验，
 * 这里只维护预览抽屉状态并把错误翻译成用户能看懂的提示。
 */
const state = reactive({
  visible: false,
  loading: false,
  error: '',
  file: null,
  path: '',
  name: '',
  baseDir: '',
})

let requestSeq = 0

export function desktopAvailable() {
  return (
    typeof window !== 'undefined' &&
    !!window.zhiwenShell &&
    typeof window.zhiwenShell.readFilePath === 'function'
  )
}

function shell() {
  return typeof window !== 'undefined' ? window.zhiwenShell : null
}

function hasBridgeMethod(name) {
  const bridge = shell()
  return !!(bridge && typeof bridge[name] === 'function')
}

/** 在资源管理器中打开目录（工作区目录；仅桌面端，后端本地模式）。 */
export async function openDirectoryInExplorer(path) {
  const target = String(path || '').trim()
  if (!target) return
  if (!desktopAvailable()) {
    ElMessage.info('在资源管理器中打开仅桌面客户端支持')
    return
  }
  if (!hasBridgeMethod('openDirectory')) {
    ElMessage.error('当前桌面客户端版本不支持打开目录，请更新客户端')
    return
  }
  try {
    const result = await shell().openDirectory({ path: target })
    if (!result?.ok) ElMessage.error(result?.error || '打开目录失败')
  } catch {
    ElMessage.error('打开目录失败')
  }
}

export async function revealFile(path, baseDir = '') {
  if (!desktopAvailable()) {
    ElMessage.info('本地文件链接仅桌面客户端支持')
    return
  }
  try {
    const sh = shell()
    const result =
      baseDir && typeof sh.revealWorkspacePath === 'function'
        ? await sh.revealWorkspacePath({ workspace: baseDir, path })
        : await sh.revealPath({ path, baseDir })
    if (!result?.ok) ElMessage.error(result?.error || '打开资源管理器失败')
  } catch {
    ElMessage.error('打开资源管理器失败')
  }
}

/** 用系统默认编辑器/关联程序打开工作区内文本/代码文件（工作区可在仓库外）。 */
export async function openWorkspaceInEditor(workspace, path) {
  if (!desktopAvailable()) {
    ElMessage.info('在编辑器中打开仅桌面客户端可用')
    return { ok: false, error: 'desktop_only' }
  }
  const sh = shell()
  try {
    if (hasBridgeMethod('openWorkspacePath')) {
      const result = await sh.openWorkspacePath({ workspace, path })
      if (!result?.ok) ElMessage.error(result?.error || '无法在编辑器中打开文件')
      return result || { ok: false }
    }
    const result = await sh.openPath({ path, baseDir: workspace })
    if (!result?.ok) ElMessage.error(result?.error || '无法在编辑器中打开文件')
    return result || { ok: false }
  } catch (error) {
    ElMessage.error('无法在编辑器中打开文件')
    return { ok: false, error: String(error?.message || error) }
  }
}

export async function openFile(path, baseDir = '') {
  if (!desktopAvailable()) {
    ElMessage.info('本地文件链接仅桌面客户端支持')
    return
  }
  const kind = fileKind(path)
  if (!isPreviewable(kind)) {
    await revealFile(path, baseDir)
    return
  }

  const seq = ++requestSeq
  state.visible = true
  state.loading = true
  state.error = ''
  state.file = null
  state.path = path
  state.baseDir = baseDir
  state.name = path.split(/[\\/]/).filter(Boolean).pop() || path
  try {
    const sh = shell()
    const result =
      baseDir && typeof sh.readWorkspacePath === 'function'
        ? await sh.readWorkspacePath({ workspace: baseDir, path })
        : await sh.readFilePath({ path, baseDir })
    if (seq !== requestSeq) return
    if (!result?.ok) {
      state.error = result?.error || '读取文件失败'
      return
    }
    state.file = result
  } catch {
    if (seq === requestSeq) state.error = '读取文件失败'
  } finally {
    if (seq === requestSeq) state.loading = false
  }
}

export function closePreview() {
  requestSeq += 1
  state.visible = false
  state.loading = false
  state.error = ''
  state.file = null
  state.path = ''
  state.name = ''
  state.baseDir = ''
}

export function setPreviewVisible(visible) {
  if (visible) {
    state.visible = true
  } else {
    closePreview()
  }
}

export function useDesktopFiles() {
  return {
    state,
    openFile,
    revealFile,
    openDirectoryInExplorer,
    openWorkspaceInEditor,
    closePreview,
    setPreviewVisible,
    desktopAvailable,
  }
}
