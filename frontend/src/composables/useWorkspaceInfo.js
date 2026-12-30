/**
 * 工作区 Git 信息：会话面板「项目分支」与输入区分支切换的数据源。
 *
 * - 工作区（project_dir）变化 / 启用时拉取；
 * - 一轮运行结束（true→false）后刷新（工具可能改了文件，脏状态变了）；
 * - 分支列表按需加载（打开输入区分支下拉时），切换成功后同步当前分支信息；
 * - 序号防竞态：切工作区后旧响应直接丢弃；
 * - 接口失败只保留错误文案，不阻塞面板/输入框。
 */
import { ref, watch } from 'vue'
import {
  checkoutWorkspaceBranch,
  getWorkspaceBranches,
  getWorkspaceInfo,
} from '../api'

export function useWorkspaceInfo({ workspace, running, enabled }) {
  const workspaceInfo = ref(null)
  const workspaceInfoLoading = ref(false)
  const workspaceInfoError = ref('')
  const branches = ref([])
  const branchesLoading = ref(false)
  const branchesError = ref('')
  const branchSwitching = ref('')
  let reqId = 0
  let branchReqId = 0

  function targetPath(path = workspace?.value) {
    return String(path || '').trim()
  }

  async function loadWorkspaceInfo(path = workspace?.value, { force = false } = {}) {
    const target = targetPath(path)
    const id = ++reqId
    if (!target) {
      workspaceInfo.value = null
      workspaceInfoLoading.value = false
      workspaceInfoError.value = ''
      return null
    }
    workspaceInfoLoading.value = true
    workspaceInfoError.value = ''
    try {
      const info = force
        ? await getWorkspaceInfo(target, { refresh: true })
        : await getWorkspaceInfo(target)
      if (id !== reqId) return null
      if (target !== targetPath()) return null
      workspaceInfo.value = info
      return info
    } catch (error) {
      if (id !== reqId) return null
      if (target !== targetPath()) return null
      workspaceInfo.value = null
      workspaceInfoError.value = error.response?.data?.detail || '读取项目分支失败'
      return null
    } finally {
      if (id === reqId) workspaceInfoLoading.value = false
    }
  }

  function resetBranches() {
    branchReqId += 1
    branches.value = []
    branchesLoading.value = false
    branchesError.value = ''
    branchSwitching.value = ''
  }

  async function loadBranches(path = workspace?.value) {
    const target = targetPath(path)
    const id = ++branchReqId
    if (!target || !enabled?.value) {
      branches.value = []
      branchesLoading.value = false
      branchesError.value = ''
      return null
    }
    branchesLoading.value = true
    branchesError.value = ''
    try {
      const data = await getWorkspaceBranches(target)
      if (id !== branchReqId || target !== targetPath()) return null
      branches.value = Array.isArray(data?.branches) ? data.branches : []
      branchesError.value = data?.error || ''
      return data
    } catch (error) {
      if (id !== branchReqId) return null
      branches.value = []
      branchesError.value =
        error.response?.data?.detail || '读取分支列表失败'
      return null
    } finally {
      if (id === branchReqId) branchesLoading.value = false
    }
  }

  async function switchBranch(branch, path = workspace?.value) {
    const target = targetPath(path)
    const name = String(branch || '').trim()
    if (!target || !name) throw new Error('缺少工作区或分支名')
    branchSwitching.value = name
    try {
      const data = await checkoutWorkspaceBranch(target, name)
      if (target === targetPath()) {
        if (data?.info) workspaceInfo.value = data.info
        else await loadWorkspaceInfo(target, { force: true })
        await loadBranches(target)
      }
      return data
    } finally {
      if (branchSwitching.value === name) branchSwitching.value = ''
    }
  }

  watch(
    [() => workspace?.value, () => enabled?.value],
    ([path, on]) => {
      resetBranches()
      if (!on) {
        // 未信任 / 面板收起：清空并取消在途响应（未信任工作区的接口会 403）
        reqId += 1
        workspaceInfo.value = null
        workspaceInfoLoading.value = false
        workspaceInfoError.value = ''
        return
      }
      loadWorkspaceInfo(path)
    },
    { immediate: true },
  )

  watch(running, (now, prev) => {
    if (prev && !now && enabled?.value && targetPath()) {
      // 工具可能刚改过文件：绕过短 TTL 缓存，脏状态要立刻反映
      loadWorkspaceInfo(workspace.value, { force: true })
    }
  })

  return {
    workspaceInfo,
    workspaceInfoLoading,
    workspaceInfoError,
    branches,
    branchesLoading,
    branchesError,
    branchSwitching,
    loadWorkspaceInfo,
    loadBranches,
    switchBranch,
  }
}
