/**
 * 头部快捷切换：供应商 / 思考强度 / 敏感操作权限模式。
 * 读设置快照，切换走轻量端点（只清对话缓存，不触发嵌入/重排重载）。
 * 流式生成中禁用。
 */
import { computed, inject, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import {
  getSettings,
  switchChatProvider,
  switchChatThinking,
  switchToolPermissionMode,
} from '../api'
import {
  normalizePermissionMode,
  permissionEnvLabel,
  permissionModeLabel,
  permissionTooltip,
} from '../utils/permissionModes.js'

// C4：旧 allow 迁移到 bypass 后首次「使用」时也需强警告（每页面会话一次）
let bypassHostAlerted = false
const THINKING_LABELS = { low: '低', medium: '中', high: '高', max: '最高' }
const THINKING_OPTIONS = [
  { value: 'low', label: '低' },
  { value: 'medium', label: '中' },
  { value: 'high', label: '高（默认）' },
  { value: 'max', label: '最高' },
]

export function useQuickSwitch() {
  const quickProviders = ref([])
  const quickActiveId = ref('')
  const quickModel = ref('')
  const quickBusy = ref(false)
  // 首次 getSettings 成功后才为 true（首次上手引导据此避免首帧误显示）
  const quickLoaded = ref(false)
  const quickPermissionMode = ref('manual')
  const permissionSummary = ref(null)
  const quickThinkingEnabled = ref(true)
  const quickThinkingEffort = ref('high')
  const modeBusy = ref(false)
  const thinkingBusy = ref(false)
  const openSettingsTab = inject('openSettingsTab', null)

  const quickActiveName = computed(
    () => quickProviders.value.find((p) => p.id === quickActiveId.value)?.name || '',
  )
  const quickPermissionLabel = computed(() =>
    permissionModeLabel(quickPermissionMode.value),
  )
  const quickPermissionEnvLabel = computed(() =>
    permissionEnvLabel((permissionSummary.value || {}).execution_env || 'host'),
  )
  const permissionChipTooltip = computed(() =>
    permissionTooltip(quickPermissionMode.value, permissionSummary.value),
  )
  const quickThinkingLabel = computed(() => {
    if (!quickThinkingEnabled.value) return '关闭'
    return THINKING_LABELS[quickThinkingEffort.value] || '高'
  })

  async function loadQuickProviders() {
    try {
      const snapshot = await getSettings()
      quickProviders.value = (snapshot.providers || []).filter(
        (p) => p.type === 'chat' && p.enabled,
      )
      quickActiveId.value =
        snapshot.active_chat_provider || quickProviders.value[0]?.id || ''
      quickPermissionMode.value = normalizePermissionMode(
        (snapshot.editable || {}).tool_permission_mode || 'manual',
      )
      permissionSummary.value = snapshot.permission_summary || null
      if (
        quickPermissionMode.value === 'bypass' &&
        (permissionSummary.value || {}).bypass_host_warning &&
        !bypassHostAlerted
      ) {
        bypassHostAlerted = true
        ElMessageBox.alert(
          '当前为 Bypass（高级）模式 · 本机执行：等价于本机用户权限，可读写任意文件、访问任意服务，不只是跳过确认。高危命令（T3）与控制面/密钥路径仍会被拒绝或要求确认。',
          'Bypass 模式强警告',
          { confirmButtonText: '知道了', type: 'warning' },
        ).catch(() => {})
      }
      syncQuickModel()
      quickLoaded.value = true
    } catch {
      /* 后端未就绪时静默，不影响对话主流程 */
    }
  }

  function syncQuickModel() {
    const active = quickProviders.value.find((p) => p.id === quickActiveId.value)
    quickModel.value = active?.model || ''
    quickThinkingEnabled.value = active ? active.thinking_enabled !== false : true
    quickThinkingEffort.value = active?.thinking_effort || 'high'
  }

  async function onQuickSwitch(command) {
    if (!command) return
    if (command === '__manage__') {
      openSettingsTab?.('models')
      return
    }
    if (command === quickActiveId.value) return
    quickBusy.value = true
    try {
      const res = await switchChatProvider(command)
      quickActiveId.value = res.active_chat_provider || command
      syncQuickModel()
      ElMessage.success(
        `已切换到 ${quickActiveName.value || command}（对后续消息生效）`,
      )
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '切换失败')
      await loadQuickProviders()
    } finally {
      quickBusy.value = false
    }
  }

  async function applyPermissionSwitch(mode, options = {}) {
    const res = await switchToolPermissionMode(mode, options)
    quickPermissionMode.value = normalizePermissionMode(
      res.tool_permission_mode || mode,
    )
    if (res.permission_summary) {
      permissionSummary.value = res.permission_summary
    } else if (permissionSummary.value) {
      permissionSummary.value = {
        ...permissionSummary.value,
        mode: quickPermissionMode.value,
      }
    }
    ElMessage.success(
      `权限模式：${permissionModeLabel(quickPermissionMode.value)}（对后续消息生效）`,
    )
  }

  async function onPermissionModeSwitch(mode) {
    if (!mode) return
    if (mode === '__manage__') {
      openSettingsTab?.('approval')
      return
    }
    if (modeBusy.value || normalizePermissionMode(mode) === quickPermissionMode.value) {
      return
    }
    modeBusy.value = true
    try {
      try {
        await applyPermissionSwitch(mode)
      } catch (error) {
        // C4：host 模式下切到 bypass 需强警告确认（后端 409）
        if (error.response?.status === 409) {
          try {
            await ElMessageBox.confirm(
              'Bypass（高级）在 host 模式下等价于本机用户权限：可读写任意文件、访问任意服务，不只是跳过确认。确定启用吗？',
              '启用 Bypass 模式',
              {
                confirmButtonText: '仍要启用',
                cancelButtonText: '取消',
                type: 'warning',
              },
            )
          } catch {
            return
          }
          await applyPermissionSwitch('bypass', { confirm_bypass: true })
        } else {
          throw error
        }
      }
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '切换权限模式失败')
      await loadQuickProviders()
    } finally {
      modeBusy.value = false
    }
  }

  async function onThinkingSwitch(command) {
    if (!command || thinkingBusy.value) return
    const enabled = command !== 'off'
    const effort = enabled ? command : quickThinkingEffort.value
    if (enabled && quickThinkingEnabled.value && quickThinkingEffort.value === effort) {
      return
    }
    if (!enabled && !quickThinkingEnabled.value) return
    thinkingBusy.value = true
    try {
      const res = await switchChatThinking(
        enabled
          ? { thinking_enabled: true, thinking_effort: effort }
          : { thinking_enabled: false },
      )
      quickThinkingEnabled.value = res.thinking_enabled !== false
      quickThinkingEffort.value = res.thinking_effort || effort
      const label = quickThinkingEnabled.value
        ? THINKING_LABELS[quickThinkingEffort.value] || quickThinkingEffort.value
        : '关闭'
      ElMessage.success(`思考：${label}（对后续消息生效）`)
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '切换思考强度失败')
      await loadQuickProviders()
    } finally {
      thinkingBusy.value = false
    }
  }

  return {
    quickProviders,
    quickActiveId,
    quickModel,
    quickBusy,
    quickLoaded,
    quickActiveName,
    quickPermissionMode,
    quickPermissionLabel,
    quickPermissionEnvLabel,
    permissionSummary,
    permissionChipTooltip,
    quickThinkingEnabled,
    quickThinkingEffort,
    quickThinkingLabel,
    thinkingOptions: THINKING_OPTIONS,
    modeBusy,
    thinkingBusy,
    loadQuickProviders,
    onQuickSwitch,
    onPermissionModeSwitch,
    onThinkingSwitch,
  }
}
