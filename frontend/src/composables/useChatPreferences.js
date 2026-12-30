/**
 * 输入区偏好持久化：自动/手动模式、联网/知识库开关、模板、侧栏折叠。
 * 存 localStorage，组件重建后恢复；浏览器禁用存储时静默忽略。
 *
 * 初始化坑（2026-12-18 手测发现并修复）：
 * - 原先 loadPrefs 恢复 toolMode='manual' 会触发 watch(toolMode)，把刚恢复的
 *   useKnowledgeBase/useWebSearch 重置为 false；且无缓存时默认 ref(false)
 *   让「自动模式 = 两者都启用」失效，新用户看不到「范围」chip。
 * - 现在用 hydrate 标志 + flush:'sync' watcher：恢复过程不触发联动/写回；
 *   无缓存按自动模式初始化（纯逻辑见 utils/chatPrefs.js）。
 */
import { ref, watch } from 'vue'
import { capabilityEnabled } from './useCapabilities'
import { CHAT_PANEL_KEY, CHAT_PREFS_KEY, normalizeChatPrefs } from '../utils/chatPrefs.js'

export function useChatPreferences({ templateId, sessionCollapsed }) {
  // auto=自动（两者都启用）/ manual=手动
  const toolMode = ref('auto')
  const useWebSearch = ref(false)
  const useKnowledgeBase = ref(false)
  let hydrating = false

  function loadPrefs() {
    hydrating = true
    try {
      let saved = null
      try {
        const raw = localStorage.getItem(CHAT_PREFS_KEY)
        if (raw) saved = JSON.parse(raw)
      } catch {
        // 坏 JSON / 存储不可用：按无缓存默认值处理
      }
      const resolved = normalizeChatPrefs(saved, capabilityEnabled('knowledge_base'))
      toolMode.value = resolved.toolMode
      useWebSearch.value = resolved.useWebSearch
      useKnowledgeBase.value = resolved.useKnowledgeBase
      if (saved && typeof saved.templateId === 'number') {
        templateId.value = saved.templateId
      }
      try {
        sessionCollapsed.value = localStorage.getItem(CHAT_PANEL_KEY) === '1'
      } catch {
        // ignore
      }
    } finally {
      hydrating = false
    }
  }

  function savePrefs() {
    try {
      localStorage.setItem(
        CHAT_PREFS_KEY,
        JSON.stringify({
          toolMode: toolMode.value,
          useWebSearch: useWebSearch.value,
          useKnowledgeBase: useKnowledgeBase.value,
          templateId: templateId.value,
        }),
      )
      localStorage.setItem(CHAT_PANEL_KEY, sessionCollapsed.value ? '1' : '0')
    } catch {
      // ignore
    }
  }

  // flush:'sync' + hydrating：loadPrefs 赋值时回调立即执行并被跳过，
  // 不会排队到 hydrating 复位后再把恢复值冲掉。
  watch(
    toolMode,
    (value) => {
      if (hydrating) return
      // 打开自动 = 联网/知识库都开启；关闭自动 = 都不开启（可再单独勾选）
      if (value === 'auto') {
        useWebSearch.value = true
        useKnowledgeBase.value = capabilityEnabled('knowledge_base')
      } else {
        useWebSearch.value = false
        useKnowledgeBase.value = false
      }
    },
    { flush: 'sync' },
  )

  // 扩展页启用/关闭知识库后，当前页的开关立即跟随
  watch(
    () => capabilityEnabled('knowledge_base'),
    (enabled) => {
      if (!enabled) useKnowledgeBase.value = false
      else if (toolMode.value === 'auto') useKnowledgeBase.value = true
    },
  )

  watch(
    [toolMode, useWebSearch, useKnowledgeBase, templateId, sessionCollapsed],
    () => {
      if (hydrating) return
      savePrefs()
    },
    { flush: 'sync' },
  )

  return { toolMode, useWebSearch, useKnowledgeBase, loadPrefs }
}
