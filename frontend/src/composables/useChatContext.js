/** 上下文占用统计（右侧会话面板 · 上下文）与会话快照时间线（回滚）。 */
import { ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import {
  compactConversation,
  getAgentContext,
  getConversationTimeline,
  rollbackConversation,
  saveSettings,
} from '../api'
import { formatCheckpointTime } from './useChatUtils'

export function useChatContext({
  activeId,
  loading,
  reloadMessages,
  scrollToBottom,
}) {
  const contextStats = ref(null)
  // contextStats 归属的会话 id：切会话/新建时清空，避免把 A 的统计显示到 B 上
  const contextStatsId = ref(null)
  const compacting = ref(false)
  const autoCompactSaving = ref(false)
  const contextWindowSaving = ref(false)
  // 右侧面板的加载与持久错误态（失败不再只剩 toast 或静默吞掉）
  const panelContextLoading = ref(false)
  const panelContextError = ref('')

  // 右侧会话面板的静默取数：失败不弹错；独立序号，避免与其它请求互相作废；
  // await 后校验会话没被切走。
  let panelReqId = 0

  async function loadContextStats(id = activeId.value) {
    if (id == null) {
      panelReqId += 1
      contextStats.value = null
      contextStatsId.value = null
      panelContextLoading.value = false
      panelContextError.value = ''
      return null
    }
    const reqId = ++panelReqId
    // 切到另一个会话：先清掉旧会话统计，别让 B 顶着 A 的数字撑过加载期
    if (String(contextStatsId.value) !== String(id)) {
      contextStats.value = null
    }
    panelContextLoading.value = true
    panelContextError.value = ''
    try {
      const stats = await getAgentContext(id)
      if (reqId !== panelReqId) return null
      if (String(id) !== String(activeId.value)) return null
      contextStats.value = stats
      contextStatsId.value = id
      return stats
    } catch (error) {
      if (reqId !== panelReqId) return null
      if (String(id) !== String(activeId.value)) return null
      // 同会话刷新失败保留旧数据（错误条另显）；切会话失败不留旧会话数据
      if (String(contextStatsId.value) !== String(id)) {
        contextStats.value = null
        contextStatsId.value = null
      }
      panelContextError.value = error.response?.data?.detail || '读取上下文统计失败'
      return null
    } finally {
      if (reqId === panelReqId) panelContextLoading.value = false
    }
  }

  const timelineVisible = ref(false)
  const timelineLoading = ref(false)
  const timelineError = ref('')
  const timelineItems = ref([])

  async function openTimeline() {
    if (!activeId.value) return
    timelineVisible.value = true
    timelineLoading.value = true
    timelineError.value = ''
    try {
      const res = await getConversationTimeline(activeId.value)
      timelineItems.value = res.items || []
    } catch (error) {
      timelineError.value = error.response?.data?.detail || '读取快照失败'
      timelineItems.value = []
    } finally {
      timelineLoading.value = false
    }
  }

  async function rollbackTo(cp) {
    if (!activeId.value || loading.value) return
    try {
      await ElMessageBox.confirm(
        `回滚把消息历史与任务清单恢复到该快照（${formatCheckpointTime(cp.created_at)}，` +
          `消息 ${cp.messages} 条）；比它新的消息会从会话里删除，仍可从更新的快照回滚回来。确定继续？`,
        '回滚到快照',
        { type: 'warning', confirmButtonText: '回滚', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
    try {
      const res = await rollbackConversation(activeId.value, cp.checkpoint_id)
      await reloadMessages(activeId.value)
      timelineVisible.value = false
      ElMessage.success(`已回滚（恢复 ${res.restored_messages} 条消息）`)
      scrollToBottom(true)
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '回滚失败')
    }
  }

  async function handleCompact() {
    if (!activeId.value || compacting.value) return
    const id = activeId.value
    compacting.value = true
    try {
      const result = await compactConversation(id)
      if (result.compacted) {
        ElMessage.success(
          `已压缩：保留最近 ${result.kept_messages} 条，${result.summarized_messages} 条并入摘要`,
        )
      } else {
        ElMessage.info(result.reason || '无需压缩')
      }
      // 压缩已成功：刷新统计单独容错，失败不能误报成「压缩失败」
      try {
        const stats = await getAgentContext(id)
        if (String(activeId.value) === String(id)) {
          contextStats.value = stats
          contextStatsId.value = id
          panelContextError.value = ''
        }
      } catch (error) {
        const detail = error.response?.data?.detail || '读取上下文统计失败'
        if (String(activeId.value) === String(id)) {
          panelContextError.value = detail
        }
        ElMessage.warning(`压缩已完成，但刷新统计失败：${detail}`)
      }
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '压缩失败')
    } finally {
      compacting.value = false
    }
  }

  /** Auto-compact at：保存到运行时配置（下一次统计/运行即按新阈值判定）。 */
  async function handleAutoCompactChange(pct) {
    if (!activeId.value || autoCompactSaving.value) return
    const value = Math.round(Number(pct))
    if (!Number.isFinite(value) || value < 50 || value > 100) return
    const id = activeId.value
    autoCompactSaving.value = true
    try {
      await saveSettings({ auto_compact_at_pct: value })
      ElMessage.success(`Auto-compact at 已设为 ${value}%`)
      if (String(activeId.value) !== String(id)) return
      try {
        const stats = await getAgentContext(id)
        if (String(activeId.value) === String(id)) {
          contextStats.value = stats
          contextStatsId.value = id
          panelContextError.value = ''
        }
      } catch (error) {
        const detail = error.response?.data?.detail || '读取上下文统计失败'
        if (String(activeId.value) === String(id)) panelContextError.value = detail
        ElMessage.warning(`阈值已保存，但刷新统计失败：${detail}`)
      }
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '保存 Auto-compact 阈值失败')
    } finally {
      autoCompactSaving.value = false
    }
  }

  function formatContextWindowLabel(tokens) {
    if (tokens >= 1000000) return `${tokens / 1000000}M`
    if (tokens >= 1000) return `${Math.round(tokens / 1000)}K`
    return `${tokens} tokens`
  }

  /** 上下文窗口快捷设置：0=Auto（按模板类别），否则直接作为历史 token 预算。 */
  async function handleContextWindowChange(tokens) {
    if (!activeId.value || contextWindowSaving.value) return
    const value = Math.round(Number(tokens))
    if (!Number.isFinite(value) || value < 0 || value > 1000000) return
    const id = activeId.value
    contextWindowSaving.value = true
    try {
      await saveSettings({ context_budget_override: value })
      ElMessage.success(
        value > 0
          ? `上下文窗口已设为 ${formatContextWindowLabel(value)}`
          : '上下文窗口已设为 Auto',
      )
      if (String(activeId.value) !== String(id)) return
      try {
        const stats = await getAgentContext(id)
        if (String(activeId.value) === String(id)) {
          contextStats.value = stats
          contextStatsId.value = id
          panelContextError.value = ''
        }
      } catch (error) {
        const detail = error.response?.data?.detail || '读取上下文统计失败'
        if (String(activeId.value) === String(id)) panelContextError.value = detail
        ElMessage.warning(`上下文窗口已保存，但刷新统计失败：${detail}`)
      }
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '保存上下文窗口设置失败')
    } finally {
      contextWindowSaving.value = false
    }
  }

  return {
    contextStats,
    panelContextLoading,
    panelContextError,
    compacting,
    autoCompactSaving,
    contextWindowSaving,
    loadContextStats,
    timelineVisible,
    timelineLoading,
    timelineError,
    timelineItems,
    openTimeline,
    formatCheckpointTime,
    rollbackTo,
    handleCompact,
    handleAutoCompactChange,
    handleContextWindowChange,
  }
}
