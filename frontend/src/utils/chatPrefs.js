/**
 * 输入区偏好的纯归一逻辑（无 Vue / 无 localStorage 依赖，Node 单测可直接跑）。
 *
 * 语义：
 * - 未保存过偏好（全新浏览器/首次安装）按默认「自动模式」：联网开，知识库随扩展能力开；
 * - 自动模式：联网/知识库都启用（知识库受扩展兼容能力约束）；
 * - 手动模式：按用户各自勾选恢复（知识库同样受扩展能力约束）；
 * - 未知/损坏的 toolMode 回退自动模式。
 */

export const CHAT_PREFS_KEY = 'rag_chat_prefs'
export const CHAT_PANEL_KEY = 'rag_session_collapsed'

export function normalizeChatPrefs(saved, kbEnabled) {
  const prefs = saved && typeof saved === 'object' ? saved : null
  const toolMode = prefs?.toolMode === 'manual' ? 'manual' : 'auto'
  const kb = !!kbEnabled
  if (toolMode === 'auto') {
    return { toolMode: 'auto', useWebSearch: true, useKnowledgeBase: kb }
  }
  return {
    toolMode: 'manual',
    useWebSearch: !!prefs?.useWebSearch,
    useKnowledgeBase: !!prefs?.useKnowledgeBase && kb,
  }
}
