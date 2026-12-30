/**
 * 会话内查找（Ctrl+F）：在已渲染的消息正文中定位关键词，用 CSS Custom
 * Highlight API 高亮（不修改 Vue 管理的 DOM，不会与 Markdown 重渲染打架）。
 * 命中计数 / 上一个 / 下一个 / Esc 关闭。
 */
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { collectTextMatches, moveMatchIndex } from '../utils/findInSession.js'

const HIGHLIGHT_ALL = 'rag-find'
const HIGHLIGHT_ACTIVE = 'rag-find-active'

function supportsHighlights() {
  return (
    typeof CSS !== 'undefined' &&
    !!CSS.highlights &&
    typeof Highlight !== 'undefined' &&
    typeof document !== 'undefined'
  )
}

export function useFindInSession({ messages, messagesRef, activeId }) {
  const open = ref(false)
  const query = ref('')
  const total = ref(0)
  const activeIndex = ref(-1)
  let ranges = []
  let recomputeTimer = null

  function clearHighlights() {
    if (!supportsHighlights()) return
    try {
      CSS.highlights.delete(HIGHLIGHT_ALL)
      CSS.highlights.delete(HIGHLIGHT_ACTIVE)
    } catch {
      // 忽略
    }
  }

  /** 当前消息区里属于消息正文的文本节点（用户气泡 + 助手 Markdown 正文）。 */
  function collectTextNodes() {
    const root = messagesRef.value
    if (!root || typeof document === 'undefined') return []
    const nodes = []
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const parent = node.parentElement
        if (!parent) return NodeFilter.FILTER_REJECT
        if (!parent.closest('.user-bubble, .assistant-content .markdown-body')) {
          return NodeFilter.FILTER_REJECT
        }
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT
        return NodeFilter.FILTER_ACCEPT
      },
    })
    while (walker.nextNode()) nodes.push(walker.currentNode)
    return nodes
  }

  function computeRanges(text) {
    if (!supportsHighlights()) return []
    const nodes = collectTextNodes()
    const matches = collectTextMatches(
      nodes.map((n) => n.nodeValue || ''),
      text,
    )
    const out = []
    for (const m of matches) {
      const node = nodes[m.nodeIndex]
      if (!node) continue
      try {
        const range = document.createRange()
        range.setStart(node, m.start)
        range.setEnd(node, m.end)
        out.push(range)
      } catch {
        // 节点结构异常时跳过该命中
      }
    }
    return out
  }

  function applyHighlights() {
    if (!supportsHighlights()) return
    try {
      CSS.highlights.delete(HIGHLIGHT_ALL)
      CSS.highlights.delete(HIGHLIGHT_ACTIVE)
      if (ranges.length) {
        CSS.highlights.set(HIGHLIGHT_ALL, new Highlight(...ranges))
        const active = ranges[activeIndex.value]
        if (active) CSS.highlights.set(HIGHLIGHT_ACTIVE, new Highlight(active))
      }
    } catch {
      // 高亮只是辅助信息，失败不影响计数与滚动
    }
  }

  function scrollToActive() {
    const range = ranges[activeIndex.value]
    if (!range) return
    const node = range.startContainer
    const el = node?.parentElement || (node?.nodeType === 1 ? node : null)
    el?.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
  }

  function recompute({ keepIndex = false } = {}) {
    if (recomputeTimer) {
      clearTimeout(recomputeTimer)
      recomputeTimer = null
    }
    const text = String(query.value || '')
    if (!open.value || !text) {
      ranges = []
      total.value = 0
      activeIndex.value = -1
      clearHighlights()
      return
    }
    ranges = computeRanges(text)
    total.value = ranges.length
    if (!ranges.length) {
      activeIndex.value = -1
    } else if (!keepIndex || activeIndex.value < 0 || activeIndex.value >= ranges.length) {
      activeIndex.value = 0
    }
    applyHighlights()
    if (ranges.length) scrollToActive()
  }

  function scheduleRecompute() {
    if (!open.value || !query.value) return
    if (recomputeTimer) clearTimeout(recomputeTimer)
    recomputeTimer = setTimeout(() => {
      recomputeTimer = null
      recompute({ keepIndex: true })
    }, 140)
  }

  function openFind() {
    open.value = true
    nextTick(() => recompute())
  }

  function closeFind() {
    if (recomputeTimer) {
      clearTimeout(recomputeTimer)
      recomputeTimer = null
    }
    open.value = false
    query.value = ''
    ranges = []
    total.value = 0
    activeIndex.value = -1
    clearHighlights()
  }

  function step(delta) {
    if (!total.value) return
    activeIndex.value = moveMatchIndex(activeIndex.value, total.value, delta)
    applyHighlights()
    scrollToActive()
  }

  function next() {
    step(1)
  }

  function prev() {
    step(-1)
  }

  watch(query, () => recompute())

  // 消息重渲染（Markdown 60ms 节流 / 流式结束 / 重载）后重新定位命中
  watch(
    () =>
      open.value
        ? (messages.value || []).map((m) => `${m?.role || ''}:${(m?.content || '').length}`).join(',')
        : '',
    () => scheduleRecompute(),
  )

  watch(activeId, () => {
    if (open.value) closeFind()
  })

  onBeforeUnmount(() => {
    if (recomputeTimer) clearTimeout(recomputeTimer)
    clearHighlights()
  })

  return { open, query, total, activeIndex, openFind, closeFind, next, prev, recompute }
}
