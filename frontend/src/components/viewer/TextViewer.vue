<template>
  <div v-loading="loading" class="text-viewer">
    <div v-if="error" class="tv-error">
      <el-empty :description="error" />
    </div>
    <template v-else-if="data">
      <div class="tv-toolbar">
        <span class="tv-progress" :title="activeTitle">
          {{ activeTitle || '正文' }}
          <template v-if="chapterTotal">
            · 第 {{ chapterIndex }} / {{ chapterTotal }} 章 · {{ progressPercent }}%
          </template>
          <template v-else> · {{ progressPercent }}%</template>
        </span>
        <span v-if="outlineHintText" class="tv-outline-hint">{{ outlineHintText }}</span>
        <span class="tv-flex" />
        <ReaderControls mode="text" />
      </div>
      <div v-if="isLegacyDoc" class="tv-banner">
        <el-icon><InfoFilled /></el-icon>
        旧版 .doc（Word 97-2003）以提取文本方式预览，不含图片与排版；
        用 Word「另存为 .docx」后重新上传，可获得保留排版和图片的专业视图
      </div>
      <div v-else-if="data.truncated" class="tv-banner">
        <el-icon><WarningFilled /></el-icon>
        文档共 {{ data.char_count?.toLocaleString() }} 字符，预览仅前
        {{ (data.content || '').length.toLocaleString() }} 字符，定位可能超出范围
      </div>
      <div class="tv-body">
        <div
          ref="scrollEl"
          class="tv-scroll"
          :class="{ 'tv-code-mode': isCode }"
          :style="surfaceStyle"
          @scroll="onScroll"
        >
          <div class="tv-column" :style="columnStyle">
            <div
              v-for="(sec, secIndex) in sections"
              :key="sec.id"
              :id="sec.id"
              class="doc-section"
              :data-sec-title="sec.title"
            >
              <MarkdownContent v-if="isMarkdown" :content="sec.source" :base-dir="baseDir" />
              <div
                v-else-if="isCode"
                class="doc-code"
                v-html="codeSectionHtmls[secIndex]"
              />
              <pre v-else class="tv-plain">{{ sec.source }}</pre>
            </div>
          </div>
        </div>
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
// 文本类查看器（md / txt / 提取文本的 csv·xlsx·doc）：
// - 按标题分节渲染（无标题长文按行数分段，避免巨型单节）；
// - 目录 = 各节标题锚点；
// - 位置记忆 = 当前节 id + 节内滚动比例；
// - 引用定位 = 压平文本在渲染 DOM 里检索（见 textSearch.js）。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { InfoFilled, WarningFilled } from '@element-plus/icons-vue'
import MarkdownContent from '../MarkdownContent.vue'
import ReaderControls from './ReaderControls.vue'
import ScrollRail from './ScrollRail.vue'
import { readerPalette, useReaderPrefs } from '../../composables/useReaderPrefs'
import { previewDocument } from '../../api'
import {
  buildTextIndex,
  charIndexAtViewportTop,
  findElementById,
  findTextRangeInElement,
  flashElement,
  highlightTextRange,
  legacyApplyPosition,
  scrollTargetOfIndex,
} from './textSearch'
import { buildTxtOutline, outlineHint, tocFromSections } from './txtOutline'
import {
  escapeCodeHtml,
  highlightCodeHtml,
  languageFromPath,
} from '../../utils/codeHighlight.js'

const props = defineProps({
  relativePath: { type: String, required: true },
  // 桌面端本地文本等无后端场景：直接传与 previewDocument 同构的数据
  previewData: { type: Object, default: null },
  // Markdown 本地文件链接的相对路径基准目录（桌面端预览）
  baseDir: { type: String, default: '' },
})

const emit = defineEmits(['ready', 'error', 'position', 'active-change'])

const loading = ref(false)
const error = ref('')
const data = ref(null)
const scrollEl = ref(null)

const prefs = useReaderPrefs()
const progressPercent = ref(0)
const activeTitle = ref('')
// 悬浮滚动导轨状态（位置 0~1 / 可视占比 0~1）
const scrollRatio = ref(0)
const scrollThumb = ref(0.2)
const palette = computed(() => readerPalette(prefs.theme))
const surfaceStyle = computed(() => ({ background: palette.value.bg }))
const columnStyle = computed(() => ({
  '--reader-width': `${prefs.maxWidth}px`,
  '--reader-font-size': `${prefs.fontSize}px`,
  '--reader-line-height': String(prefs.lineHeight),
  '--reader-fg': palette.value.fg,
}))

const isMarkdown = computed(() => data.value?.kind === 'markdown')
const isLegacyDoc = computed(() =>
  props.relativePath.toLowerCase().endsWith('.doc'),
)
// 代码文件（.py/.js/.ts/.json/.vue/.sql/...）：按源码语言着色 + 行号，不按章节切
const codeLang = computed(() => {
  if (!data.value || isMarkdown.value) return ''
  const lang = languageFromPath(props.relativePath)
  return lang !== 'text' ? lang : ''
})
const isCode = computed(() => Boolean(codeLang.value))

// ---------------- 分节（启发式纯函数见 txtOutline.js） ----------------

const CODE_SECTION_LINES = 400
const codeSections = computed(() => {
  if (!isCode.value || !data.value) return []
  const lines = String(data.value.content || '').replace(/\r\n?/g, '\n').split('\n')
  const chunks = []
  for (let start = 0; start < lines.length; start += CODE_SECTION_LINES) {
    chunks.push({
      id: `sec-code-${start}`,
      title: data.value.name || '代码',
      level: 1,
      kind: 'code',
      startLine: start + 1,
      source: lines.slice(start, start + CODE_SECTION_LINES).join('\n'),
    })
  }
  if (!chunks.length) {
    chunks.push({
      id: 'sec-code-0',
      title: data.value.name || '代码',
      level: 1,
      kind: 'code',
      startLine: 1,
      source: '',
    })
  }
  return chunks
})
const outline = computed(() => {
  if (!data.value) return { sections: [], diagnostics: null }
  if (isCode.value) {
    return {
      sections: codeSections.value,
      diagnostics: {
        markdown: false,
        code: true,
        headingCount: 0,
        segmented: false,
        segmentLines: CODE_SECTION_LINES,
        fallbackSegments: 0,
        tocListingLines: 0,
        headerLines: 0,
        markerKinds: {},
        modes: {},
      },
    }
  }
  return buildTxtOutline(data.value.content, isMarkdown.value)
})
const sections = computed(() => outline.value.sections)
const codeSectionHtmls = computed(() => {
  if (!isCode.value) return []
  const lang = codeLang.value
  const label = escapeCodeHtml(lang)
  return sections.value.map(
    (sec) =>
      '<div class="code-block reader-code">' +
      '<div class="code-head">' +
      `<span class="code-lang">${label}</span>` +
      '</div>' +
      `<pre><code class="language-${label}">${highlightCodeHtml(sec.source, lang, sec.startLine || 1)}</code></pre>` +
      '</div>',
  )
})
const outlineHintText = computed(() =>
  outlineHint(outline.value.diagnostics),
)
// 章节序号（"第 x / y 章"）：检测到标题结构时才显示，分段兜底/代码文件不算章节
const chapterIndex = ref(1)
// Markdown 的前言/正文块（无标题节）不计入章节总数与序号
const chapterSections = computed(() =>
  isMarkdown.value
    ? sections.value.filter((sec) => sec.kind === 'markdown')
    : sections.value,
)
const chapterTotal = computed(() => {
  const diagnostics = outline.value.diagnostics
  const hasHeadings = Number(diagnostics?.headingCount || 0) > 0
  return hasHeadings ? chapterSections.value.length : 0
})

// ---------------- 加载 ----------------

onMounted(load)

async function load() {
  loading.value = true
  error.value = ''
  try {
    data.value = props.previewData || (await previewDocument(props.relativePath))
    await nextTick()
    reportScroll({ emitPosition: false })
    emit('ready')
  } catch (e) {
    error.value = e?.response?.data?.detail || e?.message || '文档加载失败'
    emit('error', error.value)
  } finally {
    loading.value = false
  }
}

// ---------------- 目录 / 跳转 ----------------

function getToc() {
  if (isCode.value) return []
  return tocFromSections(sections.value, { markdown: isMarkdown.value })
}

function jumpTo(entry) {
  const sc = scrollEl.value
  const el = entry?.id ? findElementById(sc, entry.id) : null
  if (!el || !sc) return
  // 标题行才是落点：节本身带 border-top + padding-top（约 22px），
  // 直接对节 offsetTop 会让标题停在视口下方一截
  const anchor = el.querySelector('h1,h2,h3,h4,h5,h6') || el.querySelector('.tv-plain') || el
  const seq = ++jumpSeq
  sc.scrollTo({ top: Math.max(0, anchor.offsetTop - 12), behavior: 'smooth' })
  // 主动高亮（等滚动节报告会把上一节列为 active，目录高亮差一节）
  activeId = entry.id
  emit('active-change', entry.id)
  flashElement(anchor)
  settleJump(anchor, sc, 12, seq)
}

// 平滑滚动结束（含字体/布局在滚动途中定型）后按 rect 精校，误差 <=2px。
// 用户一旦自己滚动（滚轮/触摸/拖滚动条）就放弃校正，避免和用户抢位置。
async function settleJump(anchor, sc, offset, seq) {
  const cancel = () => {
    if (seq === jumpSeq) jumpSeq += 1
  }
  sc.addEventListener('wheel', cancel, { passive: true })
  sc.addEventListener('touchstart', cancel, { passive: true })
  sc.addEventListener('pointerdown', cancel, { passive: true })
  try {
    let last = -1
    let still = 0
    for (let i = 0; i < 48; i++) {
      await new Promise((r) => requestAnimationFrame(() => r()))
      if (seq !== jumpSeq) return
      if (Math.abs(sc.scrollTop - last) < 0.5) still += 1
      else still = 0
      last = sc.scrollTop
      if (still >= 3) break
    }
    if (seq !== jumpSeq) return
    for (let i = 0; i < 3; i++) {
      const delta = anchor.getBoundingClientRect().top - sc.getBoundingClientRect().top - offset
      if (Math.abs(delta) <= 2) return
      sc.scrollTop += delta
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r())))
      if (seq !== jumpSeq) return
    }
  } finally {
    sc.removeEventListener('wheel', cancel)
    sc.removeEventListener('touchstart', cancel)
    sc.removeEventListener('pointerdown', cancel)
  }
}

// ---------------- 滚动：当前节高亮 + 位置记忆 ----------------

let scrollTimer = null
let activeId = ''
let jumpSeq = 0
// 文本字符索引缓存（内容不变则索引不变；key 含 content 长度防错配）
let textIndexCache = { key: '', index: null }

function getTextIndex() {
  const sc = scrollEl.value
  if (!sc) return null
  const key = `${props.relativePath}|${data.value?.content?.length || ''}`
  if (!textIndexCache.index || textIndexCache.key !== key) {
    textIndexCache = { key, index: buildTextIndex(sc) }
  }
  return textIndexCache.index
}

function onScroll() {
  if (scrollTimer) return
  scrollTimer = setTimeout(() => {
    scrollTimer = null
    reportScroll()
  }, 150)
}

function visibleSection() {
  const sc = scrollEl.value
  if (!sc) return null
  const top = sc.scrollTop + 80
  let hit = null
  for (const sec of sections.value) {
    const el = findElementById(sc, sec.id)
    if (!el) continue
    if (el.offsetTop <= top) hit = { sec, el }
    else break
  }
  return hit || (sections.value[0]
    ? { sec: sections.value[0], el: findElementById(sc, sections.value[0].id) }
    : null)
}

function reportScroll({ emitPosition = true } = {}) {
  const hit = visibleSection()
  if (!hit) return
  if (hit.sec.id !== activeId) {
    activeId = hit.sec.id
    emit('active-change', activeId)
  }
  const index = chapterSections.value.findIndex((s) => s.id === hit.sec.id)
  if (index >= 0) chapterIndex.value = index + 1
  activeTitle.value = String(hit.sec.title || '').trim()
  const sc = scrollEl.value
  const textIndex = sc ? getTextIndex() : null
  const ci = sc ? charIndexAtViewportTop(sc, textIndex) : null
  if (sc) {
    const max = sc.scrollHeight - sc.clientHeight
    // 进度按字符位置算：行距/字号/版心重排时百分比不会跟着乱跳
    const total = textIndex?.total?.length || 0
    progressPercent.value =
      ci != null && total > 0
        ? Math.min(100, Math.round((ci / total) * 100))
        : max > 0
          ? Math.round((sc.scrollTop / max) * 100)
          : 100
    scrollRatio.value = max > 0 ? sc.scrollTop / max : 0
    scrollThumb.value = sc.scrollHeight > 0 ? sc.clientHeight / sc.scrollHeight : 1
  }
  // 位置记忆 = 视口顶部文本的平坦字符偏移（布局无关；几何方案在
  // 字体/分节变化后回放会错位两个屏以上）
  if (!emitPosition || ci == null) return
  emit('position', { char: ci })
}

// 行距/字号/版心变化会重排正文：先锚定视口顶部的字符，重排后滚回原位，
// 否则阅读位置会随重排漂移，工具栏那行的章节/进度也跟着跳
watch(
  () => [prefs.fontSize, prefs.lineHeight, prefs.maxWidth],
  async () => {
    const sc = scrollEl.value
    if (!sc || !data.value) return
    const textIndex = getTextIndex()
    const anchor = charIndexAtViewportTop(sc, textIndex)
    const aligned = anchor != null ? scrollTargetOfIndex(sc, textIndex, anchor) : null
    const delta = aligned != null ? sc.scrollTop - aligned : 0
    await nextTick()
    await new Promise((r) => requestAnimationFrame(() => r()))
    if (anchor != null) {
      const target = scrollTargetOfIndex(sc, textIndex, anchor)
      if (target != null) sc.scrollTop = Math.max(0, target + delta)
    }
    reportScroll({ emitPosition: false })
  },
)

/** 导轨拖动/点击：按比例定位 */
function seekScrollRatio(ratio) {
  const sc = scrollEl.value
  if (!sc) return
  const max = sc.scrollHeight - sc.clientHeight
  sc.scrollTop = Math.min(1, Math.max(0, ratio)) * max
}

/** 导轨上滚轮：转给正文滚动容器 */
function onRailWheel(deltaY) {
  scrollEl.value?.scrollBy({ top: deltaY })
}

// ---------------- 定位：引用锚点 → 上次位置 ----------------

// 返回 true 表示定位成功（父组件据此决定是否回退到记忆位置）。
// 布局真实（无 content-visibility）：节 offsetTop + 命中行号 × 行高 = 精确目标，
// 平滑滚动到命中字符所在行并高亮。
async function applyLocator(locator) {
  const sc = scrollEl.value
  if (!sc || !locator?.anchorText) return false
  const hit = findTextRangeInElement(sc, locator.anchorText)
  if (!hit?.range) return false
  // Range 字符级定位：取命中片段的真实渲染坐标（pre-wrap 软折行由浏览器计算，
  // 行号估算在软折行场景必错——以 Range rect 为准，全量布局后同步准确）
  let rects
  try {
    rects = Array.from(hit.range.getClientRects()).filter((r) => r.height > 0)
  } catch {
    rects = []
  }
  const first = rects[0]
  if (first) {
    const cRect = sc.getBoundingClientRect()
    sc.scrollTo({
      top: Math.max(0, sc.scrollTop + first.top - cRect.top - cRect.height * 0.3),
      behavior: 'smooth',
    })
  } else {
    hit.element?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
  }
  // 命中片段覆盖层高亮（逐行方框 + 脉冲）；纯文本整节是一个 <pre>，块级背景
  // 会把整章都染黄，所以这里用 Range 精确到引用内容本身
  const column = sc.querySelector('.tv-column')
  if (!highlightTextRange(hit.range, column || hit.element)) {
    flashElement(hit.element)
  }
  return true
}

function applyPosition(pos) {
  const sc = scrollEl.value
  if (!sc || !pos) return
  // 新版：字符索引精确回放（瞬时定位，Range 基于当前真实布局）
  if (pos.char != null) {
    const top = scrollTargetOfIndex(sc, getTextIndex(), pos.char)
    if (top != null) {
      sc.scrollTo({ top, behavior: 'auto' })
      reportScroll()
      return
    }
  }
  // 旧版记忆（anchorId + offsetRatio）兜底
  if (legacyApplyPosition(sc, pos)) reportScroll()
}

function prev() {
  const sc = scrollEl.value
  if (sc) sc.scrollBy({ top: -sc.clientHeight * 0.9, behavior: 'smooth' })
}

function next() {
  const sc = scrollEl.value
  if (sc) sc.scrollBy({ top: sc.clientHeight * 0.9, behavior: 'smooth' })
}

onBeforeUnmount(() => {
  if (scrollTimer) clearTimeout(scrollTimer)
})

defineExpose({ getToc, jumpTo, applyLocator, applyPosition, prev, next })
</script>

<style scoped>
.text-viewer {
  height: 100%;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.tv-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-panel);
  flex: none;
}

.tv-progress {
  min-width: 0;
  max-width: 52%;
  font-size: var(--font-xs);
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tv-flex {
  flex: 1;
}

.tv-outline-hint {
  min-width: 0;
  max-width: 44%;
  font-size: var(--font-2xs);
  color: var(--text-3);
  background: var(--bg-hover);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  padding: 1px 8px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tv-error {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}

.tv-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 14px;
  margin: 10px 16px 0;
  border-radius: var(--radius-sm);
  font-size: var(--font-sm);
  line-height: 1.5;
  color: var(--text-2);
  background: var(--primary-soft, rgba(22, 119, 255, 0.08));
  border: 1px solid var(--border);
}

.tv-body {
  position: relative;
  flex: 1;
  min-height: 0;
  display: flex;
}

.tv-scroll {
  flex: 1;
  position: relative; /* offsetTop 相对本容器计算 */
  overflow-y: auto;
  padding: 18px 24px 60px;
  /* 竖滚动条由悬浮导轨（ScrollRail）代替，避免双轨 */
  scrollbar-width: none;
}

.tv-scroll::-webkit-scrollbar {
  width: 0;
  height: 0;
}

/* 阅读栏：限宽居中，收起目录后不会满屏拉宽；relative 供引用高亮覆盖层定位 */
.tv-column {
  position: relative;
  max-width: var(--reader-width, 880px);
  margin: 0 auto;
}

.doc-section {
  font-size: var(--reader-font-size, var(--font-lg));
  line-height: var(--reader-line-height, 1.85);
  color: var(--reader-fg, var(--text-1));
}

/* Markdown 正文跟随纸张主题，代码块保留自身的深色配色 */
.doc-section :deep(h1),
.doc-section :deep(h2),
.doc-section :deep(h3),
.doc-section :deep(h4),
.doc-section :deep(h5),
.doc-section :deep(h6),
.doc-section :deep(p),
.doc-section :deep(li),
.doc-section :deep(blockquote),
.doc-section :deep(td),
.doc-section :deep(th) {
  color: var(--reader-fg, var(--text-1));
}

.doc-section + .doc-section {
  margin-top: 28px;
  border-top: 1px solid var(--border);
  padding-top: 22px;
}

.doc-section :deep(h1),
.doc-section :deep(h2),
.doc-section :deep(h3) {
  margin-top: 1.2em;
}

.tv-plain {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: var(--reader-font-size, var(--font-base));
  line-height: var(--reader-line-height, 1.85);
  text-align: justify;
  font-family: var(--font-mono);
  color: var(--reader-fg, var(--text-1));
}

/* 代码文件：编译器风格代码块（行号 + 语法着色），分块之间不画章节分隔线 */
.doc-code :deep(.code-block) {
  margin: 0;
}

.tv-code-mode .doc-section + .doc-section {
  margin-top: 12px;
  border-top: none;
  padding-top: 0;
}

/* 跳转高亮（目录跳转等块级提示；引用定位用 textSearch.js 的覆盖层） */
.doc-section :deep(.viewer-flash) {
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
