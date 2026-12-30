<template>
  <div v-loading="loading" class="docx-viewer" :style="{ background: palette.bg }">
    <div v-if="error" class="dx-error"><el-empty :description="error" /></div>
    <template v-else>
      <div class="dx-toolbar">
        <span class="dx-progress" :title="activeTitle">
          {{ activeTitle || '文档' }}
          <template v-if="chapterTotal">
            · 第 {{ chapterIndex }} / {{ chapterTotal }} 节 · {{ progressPercent }}%
          </template>
          <template v-else> · {{ progressPercent }}%</template>
        </span>
        <span class="dx-flex" />
        <ReaderControls mode="docx" />
      </div>
      <div class="dx-body">
        <div
          ref="containerEl"
          class="dx-container"
          :class="themeClass"
          :style="containerStyle"
          @scroll="onScroll"
        />
        <ScrollRail
          :ratio="scrollRatio"
          :thumb-ratio="scrollThumb"
          @seek="seekScrollRatio"
          @wheel="onRailWheel"
        />
      </div>
    </template>
  </div>
</template>

<script setup>
// DOCX 查看器：docx-preview 保留 Word 排版渲染为 HTML。
// - 页级 content-visibility: auto（docx-preview 按 Word 分节输出 <section class="docx">）；
// 目录 = 渲染后收集 h1~h6 标题锚点；
// - 位置记忆：v2 为「最近标题 + 距下一标题的比例」，无标题文档退回整篇滚动比例；
// - 引用定位：文本检索；定位/恢复前都先滚到目标分节触发 content-visibility 渲染。
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import axios from 'axios'
import { renderAsync } from 'docx-preview'
import { fetchDocumentFileBlob } from '../../api'
import ReaderControls from './ReaderControls.vue'
import ScrollRail from './ScrollRail.vue'
import { readerPalette, useReaderPrefs } from '../../composables/useReaderPrefs'
import { findTextInElement, flashElement, scrollToAndFlash } from './textSearch'
import { fallbackChapterLevel, headingLevelOf, numericHeadingLevel } from './docxOutline'

const props = defineProps({
  relativePath: { type: String, required: true },
  srcUrl: { type: String, required: true },
})

const emit = defineEmits(['ready', 'error', 'position', 'active-change'])

const loading = ref(false)
const error = ref('')
const containerEl = ref(null)
const prefs = useReaderPrefs()
const palette = computed(() => readerPalette(prefs.theme))
const progressPercent = ref(0)
const activeTitle = ref('')
const chapterIndex = ref(1)
const chapterTotal = ref(0)
// 悬浮滚动导轨状态（位置 0~1 / 可视占比 0~1）
const scrollRatio = ref(0)
const scrollThumb = ref(0.1)
const themeClass = computed(() =>
  prefs.theme === 'sepia' ? 'dx-theme-sepia' : prefs.theme === 'dark' ? 'dx-theme-dark' : '',
)
const containerStyle = computed(() => ({ zoom: String(prefs.docxZoom) }))
let headings = []
let activeId = ''
let scrollTimer = null

onMounted(load)

async function load() {
  loading.value = true
  error.value = ''
  try {
    // C3：直链 /api/documents/file 无鉴权头会 401；无 blob URL 时走带 token 的 axios 取字节
    let data
    if (props.srcUrl) {
      const res = await axios.get(props.srcUrl, { responseType: 'arraybuffer' })
      data = res.data
    } else {
      const blob = await fetchDocumentFileBlob(props.relativePath)
      data = await blob.arrayBuffer()
    }
    await renderAsync(data, containerEl.value, null, {
      className: 'docx',
      inWrapper: true,
      ignoreLastRenderedPageBreak: false,
      experimental: false,
    })
    await nextTick()
    collectHeadings()
    syncChapterTotal()
    reportScroll({ emitPosition: false })
    emit('ready')
  } catch (e) {
    error.value = e?.response?.data?.detail || e?.message || 'DOCX 渲染失败'
    emit('error', error.value)
  } finally {
    loading.value = false
  }
}

// docx-preview 把所有段落都渲染成 <p>，不输出 h1~h6：标题信息在 class 里
// （见 docxOutline.js）。没套标题样式的文档兜底用"第X章/节…"式短段落识别。
function pushHeading(el, level) {
  const id = `dx-h-${headings.length}`
  el.id = id
  headings.push({
    id,
    label: (el.textContent || '').trim().slice(0, 60) || `标题 ${headings.length + 1}`,
    indent: Math.max(0, level - 1),
    el,
  })
}

// 正文中位字号：纯数字 styleId（docx_1…docx_6）可能是正文样式，
// 需要用字号复核（≥ 中位数 × 1.15 才算标题）。抽样最多 400 段，避免大文档卡顿。
function medianFontSize(elements) {
  if (!elements.length) return 0
  const step = Math.max(1, Math.ceil(elements.length / 400))
  const sizes = []
  for (let i = 0; i < elements.length; i += step) {
    const size = parseFloat(getComputedStyle(elements[i]).fontSize)
    if (size > 0) sizes.push(size)
  }
  if (!sizes.length) return 0
  sizes.sort((a, b) => a - b)
  const mid = Math.floor(sizes.length / 2)
  return sizes.length % 2 ? sizes[mid] : (sizes[mid - 1] + sizes[mid]) / 2
}

function collectHeadings() {
  headings = []
  const root = containerEl.value
  if (!root) return
  const paragraphs = [...root.querySelectorAll('h1,h2,h3,h4,h5,h6,p')]
  const median = medianFontSize(paragraphs)
  paragraphs.forEach((el) => {
    const numeric = numericHeadingLevel(el.classList)
    const level = headingLevelOf({
      tagName: el.tagName,
      classList: el.classList,
      fontSize: numeric ? parseFloat(getComputedStyle(el).fontSize) : 0,
      medianFontSize: median,
    })
    if (level) pushHeading(el, level)
  })
  if (headings.length) return
  root.querySelectorAll('p').forEach((el) => {
    const text = (el.textContent || '').trim()
    if (fallbackChapterLevel(text)) pushHeading(el, 1)
  })
}

function syncChapterTotal() {
  chapterTotal.value = headings.length
}

function syncChapterIndex() {
  const index = headings.findIndex((h) => h.id === activeId)
  if (index >= 0) chapterIndex.value = index + 1
}

function getToc() {
  return headings.slice(0, 300).map((h) => ({
    id: h.id,
    label: h.label,
    indent: h.indent,
  }))
}

let jumpSeq = 0
// 判定"当前标题"时视口顶下方的容差：滚动到标题前 80px 即认为进入该节，
// 位置记忆恢复时同一常量反向换算，保证滚动位置可精确往返
const ACTIVE_OFFSET = 80

function nextFrame() {
  return new Promise((r) => requestAnimationFrame(() => r()))
}

function alignHeadingTop(el, sc, offset = 12) {
  const delta = el.getBoundingClientRect().top - sc.getBoundingClientRect().top - offset
  if (Math.abs(delta) > 2) sc.scrollTop += delta
}

async function jumpTo(entry) {
  const sc = containerEl.value
  const el = sc && entry?.id ? sc.querySelector(`#${CSS.escape(entry.id)}`) : null
  if (!el) return
  const seq = ++jumpSeq
  // 目标分节可能被 content-visibility 跳过：先滚到分节触发渲染，
  // 节高从占位值变成真实值后再按标题 rect 对齐（并二次校正）
  const section = el.closest('section.docx')
  if (section) sc.scrollTop = Math.max(0, section.offsetTop - 8)
  await new Promise((r) => setTimeout(r, 80))
  if (seq !== jumpSeq) return
  alignHeadingTop(el, sc)
  await nextFrame()
  if (seq !== jumpSeq) return
  alignHeadingTop(el, sc)
  activeId = entry.id
  activeTitle.value = String(entry.label || '')
  syncChapterIndex()
  emit('active-change', entry.id)
  flashElement(el)
}

function onScroll() {
  if (scrollTimer) return
  scrollTimer = setTimeout(() => {
    scrollTimer = null
    reportScroll()
  }, 150)
}

function reportScroll({ emitPosition = true } = {}) {
  const sc = containerEl.value
  if (!sc) return
  const top = sc.scrollTop + ACTIVE_OFFSET
  let hit = null
  let hitIndex = -1
  for (let i = 0; i < headings.length; i++) {
    const h = headings[i]
    if (h.el.offsetTop <= top) {
      hit = h
      hitIndex = i
    } else break
  }
  if (hit && hit.id !== activeId) {
    activeId = hit.id
    activeTitle.value = String(hit.label || '')
    syncChapterIndex()
    emit('active-change', activeId)
  }
  const max = sc.scrollHeight - sc.clientHeight
  progressPercent.value = max > 0 ? Math.round((sc.scrollTop / max) * 100) : 100
  scrollRatio.value = max > 0 ? sc.scrollTop / max : 0
  scrollThumb.value = sc.scrollHeight > 0 ? sc.clientHeight / sc.scrollHeight : 1
  if (!emitPosition) return
  if (hit) {
    // 位置记忆落在「当前标题 ~ 下一标题」这一段的相对位置（而不是标题元素自身
    // 高度——标题只有几十 px，旧算法会把整章内的比例压成 0，恢复只能回到节首）
    const next = headings[hitIndex + 1]
    const start = hit.el.offsetTop
    const end = next ? next.el.offsetTop : Math.max(start + 1, sc.scrollHeight)
    const span = Math.max(1, end - start)
    const offsetRatio = Math.min(1, Math.max(0, (sc.scrollTop + ACTIVE_OFFSET - start) / span))
    emit('position', { v: 2, anchorId: hit.id, offsetRatio })
  } else {
    // 没有任何标题，或还在第一个标题之前（封面/扉页）：用整篇滚动比例兜底，
    // 保证无目录结构的 DOCX 也能记住位置与收起/展开回放
    emit('position', {
      v: 2,
      ratio: max > 0 ? Math.min(1, Math.max(0, sc.scrollTop / max)) : 0,
    })
  }
}

/** 导轨拖动/点击：按比例定位 */
function seekScrollRatio(ratio) {
  const sc = containerEl.value
  if (!sc) return
  jumpSeq += 1
  const max = sc.scrollHeight - sc.clientHeight
  sc.scrollTop = Math.min(1, Math.max(0, ratio)) * max
}

/** 导轨上滚轮：转给正文滚动容器 */
function onRailWheel(deltaY) {
  jumpSeq += 1
  containerEl.value?.scrollBy({ top: deltaY })
}

// 两段式：先滚到命中元素所在 Word 分节（section.docx 总有布局）触发渲染，
// 再精确定位——content-visibility 跳过渲染的节内 rect 不可靠
async function applyLocator(locator) {
  const sc = containerEl.value
  if (!sc || !locator?.anchorText) return false
  const hit = findTextInElement(sc, locator.anchorText)
  if (!hit?.element) return false
  const section = hit.element.closest('section.docx')
  if (section) {
    sc.scrollTop = section.offsetTop - 8
    await new Promise((r) => setTimeout(r, 150))
  }
  scrollToAndFlash(hit.element, sc)
  return true
}

async function applyPosition(pos) {
  const sc = containerEl.value
  if (!sc || !pos) return
  const seq = ++jumpSeq
  if (pos.anchorId) {
    let el = sc.querySelector(`#${CSS.escape(pos.anchorId)}`)
    if (!el) {
      // 文档结构变了、锚点已不存在：退回整篇比例（如有）
      if (!Number.isFinite(Number(pos.ratio))) return
    } else {
      // 目标分节可能被 content-visibility 跳过：先滚到分节触发真实排版，
      // 等它渲染后再按实际 offsetTop 计算落点（否则 offsetTop 基于占位高度）
      const section = el.closest('section.docx')
      if (section) {
        sc.scrollTop = Math.max(0, section.offsetTop - 8)
        await new Promise((r) => setTimeout(r, 100))
        if (seq !== jumpSeq) return
        el = sc.querySelector(`#${CSS.escape(pos.anchorId)}`) || el
      }
      const idx = headings.findIndex((h) => h.id === pos.anchorId)
      const next = idx >= 0 ? headings[idx + 1] : null
      const ratio =
        pos.v === 2 ? Math.min(1, Math.max(0, Number(pos.offsetRatio) || 0)) : 0
      const targetOf = () => {
        const start = el.offsetTop
        const end = next ? next.el.offsetTop : Math.max(start + 1, sc.scrollHeight)
        const span = Math.max(1, end - start)
        return Math.max(0, start + ratio * span - ACTIVE_OFFSET)
      }
      sc.scrollTop = targetOf()
      await nextFrame()
      if (seq !== jumpSeq) return
      // 分节/相邻节渲染后占位高度被真实高度替换，按最新布局再校一次
      sc.scrollTop = targetOf()
      reportScroll()
      return
    }
  }
  if (Number.isFinite(Number(pos.ratio))) {
    const ratio = Math.min(1, Math.max(0, Number(pos.ratio)))
    const apply = () => {
      const max = Math.max(0, sc.scrollHeight - sc.clientHeight)
      sc.scrollTop = ratio * max
    }
    // content-visibility 分节首次可能按占位高度（contain-intrinsic-size）计算
    // scrollHeight：先落一次让目标分节进入视口触发真实排版，等高度生效后再校
    apply()
    await new Promise((r) => setTimeout(r, 100))
    if (seq !== jumpSeq) return
    apply()
    await nextFrame()
    if (seq !== jumpSeq) return
    apply()
    reportScroll()
  }
}

function prev() {
  const sc = containerEl.value
  if (sc) sc.scrollBy({ top: -sc.clientHeight * 0.9, behavior: 'smooth' })
}

function next() {
  const sc = containerEl.value
  if (sc) sc.scrollBy({ top: sc.clientHeight * 0.9, behavior: 'smooth' })
}

onBeforeUnmount(() => {
  if (scrollTimer) clearTimeout(scrollTimer)
})

defineExpose({ getToc, jumpTo, applyLocator, applyPosition, prev, next })
</script>

<style scoped>
.docx-viewer {
  height: 100%;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.dx-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-panel);
  flex: none;
}

.dx-progress {
  min-width: 0;
  max-width: 56%;
  font-size: var(--font-xs);
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.dx-flex {
  flex: 1;
}

.dx-error {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}

.dx-body {
  position: relative;
  flex: 1;
  min-height: 0;
  display: flex;
}

.dx-container {
  flex: 1;
  position: relative; /* offsetTop 相对本容器计算 */
  overflow-y: auto;
  background: transparent;
  /* 竖滚动条由悬浮导轨（ScrollRail）代替，避免双轨 */
  scrollbar-width: none;
}

.dx-container::-webkit-scrollbar {
  width: 0;
  height: 0;
}

/* 纸张主题：DOCX 是固定排版页面，用滤镜近似（页面白底 → 护眼泛黄 / 深色反相） */
.dx-theme-sepia {
  filter: sepia(0.35) saturate(0.95) brightness(0.98);
}

.dx-theme-dark {
  filter: invert(0.92) hue-rotate(180deg) brightness(0.95);
}

/* docx-preview 输出 .docx-wrapper > section.docx（Word 分节 = 页），
   屏外页跳过渲染，DOM 完整可检索 */
.dx-container :deep(.docx-wrapper) {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 16px 0 40px;
  background: none;
}

.dx-container :deep(.docx-wrapper > section.docx) {
  content-visibility: auto;
  contain-intrinsic-size: auto 1056px;
  box-shadow: 0 1px 6px rgba(0, 0, 0, 0.16);
  margin-bottom: 16px;
  background: #fff;
}

.dx-container :deep(.viewer-flash) {
  background-color: rgba(255, 205, 64, 0.45);
  border-radius: 3px;
  box-shadow:
    0 0 0 2px rgba(255, 179, 0, 0.85),
    0 0 14px rgba(255, 193, 7, 0.45);
  animation: viewer-flash-pulse 0.9s ease-in-out 2;
}

@keyframes viewer-flash-pulse {
  0%,
  100% {
    background-color: rgba(255, 205, 64, 0.38);
    box-shadow:
      0 0 0 2px rgba(255, 179, 0, 0.7),
      0 0 10px rgba(255, 193, 7, 0.3);
  }
  50% {
    background-color: rgba(255, 205, 64, 0.65);
    box-shadow:
      0 0 0 3px rgba(255, 153, 0, 0.95),
      0 0 20px rgba(255, 193, 7, 0.6);
  }
}
</style>
