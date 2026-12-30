<template>
  <div v-loading="loading" class="epub-viewer">
    <div v-if="!error" class="ep-toolbar" :data-href="currentHrefValue">
      <span class="ep-progress" :title="chapterLabel">
        {{ chapterLabel || '正在载入…' }}
        <template v-if="chapterTotal"> · 第 {{ chapterIndex }} / {{ chapterTotal }} 章 · {{ progressPercent }}%</template>
      </span>
      <span class="ep-flex" />
      <ReaderControls mode="epub" />
    </div>
    <div v-if="error" class="ep-error"><el-empty :description="error" /></div>
    <div v-else class="ep-body">
      <div ref="containerEl" class="ep-container" />
      <ScrollRail
        :ratio="railRatio"
        :thumb-ratio="railThumb"
        :title="`拖动跳章（第 ${chapterIndex} / ${chapterTotal || '?'} 章，滚轮可翻章）`"
        @seek="seekChapterRatio"
        @wheel="onRailWheel"
      />
    </div>
    <div v-if="searching" class="ep-searching">
      <el-icon class="is-loading"><Loading /></el-icon>
      正在全书定位引用…
    </div>
  </div>
</template>

<script setup>
// EPUB 查看器：epub.js 章节化阅读。
// - 目录：spine navigation（book.loaded.navigation）；
// - 位置记忆：relocated 事件的 CFI（epub 原生书签）；
// - 引用定位：顺序扫描 spine 各章文本，命中后打开该章并高亮。
// - 阅读主题/字号/版心注入 iframe；ResizeObserver 跟随抽屉尺寸调用 resize()
//   （epub.js 只在 renderTo 时量一次高度，抽屉动画结束后会留下半屏空白）。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Loading } from '@element-plus/icons-vue'
import ePub from 'epubjs'
import ReaderControls from './ReaderControls.vue'
import ScrollRail from './ScrollRail.vue'
import { flattenText, findTextInElement, flashElement } from './textSearch'
import { epubHrefKey, resolveSpineHref } from './epubHref'
import { readerPalette, useReaderPrefs } from '../../composables/useReaderPrefs'

const props = defineProps({
  relativePath: { type: String, required: true },
  srcUrl: { type: String, default: '' },
  // 桌面端本地预览传原始字节：blob URL 没有 .epub 后缀，epub.js 会当成目录去取
  // META-INF/container.xml 而挂起；ArrayBuffer 输入则直接按二进制解包。
  srcData: { type: [ArrayBuffer, Uint8Array], default: null },
})

const emit = defineEmits(['ready', 'error', 'position', 'active-change', 'selection', 'progress'])

const loading = ref(false)
const error = ref('')
const searching = ref(false)
const containerEl = ref(null)

let book = null
let rendition = null
let tocFlat = []
let currentCfi = ''
let resizeObserver = null
let resizeTimer = null
let lastSize = ''
let disposed = false
// 初次 rendition.display() 触发的 relocated 只是"打开了书的开头"，不是用户
// 的阅读位置；在 onReady / 位置恢复之前上报会被 saver 写回 localStorage，
// 大书加载稍慢就会把已记住的 CFI 覆盖成起始位置
let positionReady = false
let lastPositionCfi = ''

const prefs = useReaderPrefs()
const chapterIndex = ref(0)
const chapterTotal = ref(0)
const chapterLabel = ref('')
const currentHrefValue = ref('')
const progressPercent = computed(() =>
  chapterTotal.value
    ? Math.round((chapterIndex.value / chapterTotal.value) * 100)
    : 0,
)

onMounted(load)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const source = props.srcData
      ? ArrayBuffer.isView(props.srcData)
        ? props.srcData.buffer.slice(
            props.srcData.byteOffset,
            props.srcData.byteOffset + props.srcData.byteLength,
          )
        : props.srcData
      : props.srcUrl
    if (!source) throw new Error('缺少 EPUB 数据源')
    book = ePub(source)
    rendition = book.renderTo(containerEl.value, {
      width: '100%',
      height: '100%',
      // 滚动模式：分页模式（paginated）没有滚动条且滚轮不翻页，
      // 桌面阅读场景用每章滚动（章内滚轮/滚动条原生可用）
      flow: 'scrolled-doc',
      allowScriptedContent: false,
    })
    rendition.on('relocated', (loc) => {
      if (loc?.start?.cfi) {
        const cfi = loc.start.cfi
        currentCfi = cfi
        // 同一 CFI（如 resize 触发的重复 relocated）不重复上报，避免初始
        // 起始位置在位置恢复之前被写进 localStorage
        if (!positionReady || cfi === lastPositionCfi) {
          lastPositionCfi = cfi
        } else {
          lastPositionCfi = cfi
          emit('position', { cfi })
        }
      }
      updateChapter(loc)
      const href = loc?.start?.href
      if (href) emit('active-change', { href })
    })
    // EPUB 正文在 iframe 内，父页面拿不到选区；epub.js 提供 selected 事件
    rendition.on('selected', (cfiRange, contents) => {
      try {
        const win = contents?.window
        const sel = win?.getSelection?.()
        const text = String(sel?.toString() || '').trim()
        if (text.length < 2) return
        let node = sel?.anchorNode
        const el = node?.nodeType === 3 ? node.parentElement : node
        const block = el?.closest?.(
          'p, li, blockquote, pre, h1, h2, h3, h4, h5, h6, div',
        )
        const context = String(block?.innerText || text).trim().slice(0, 1500)
        emit('selection', {
          text: text.slice(0, 4000),
          context,
          cfi: cfiRange,
        })
      } catch {
        /* iframe 跨域/销毁竞态：忽略本次选区 */
      }
    })
    await rendition.display()
    if (disposed) return
    // display() 的 relocated 要等下一帧 reportLocation 才发出（晚于 ready），
    // 这里先把起始 CFI 记为"已知位置"，让首个首屏 relocated 不触发位置上报
    try {
      const initial = rendition.currentLocation?.()
      const startCfi = initial?.start?.cfi || ''
      if (startCfi) {
        currentCfi = currentCfi || startCfi
        lastPositionCfi = startCfi
      }
    } catch {
      // 取初始位置失败不影响阅读；后续 relocated 仍按去重守卫处理
    }
    tocFlat = await flattenNavigation()
    if (disposed) return
    updateChapter(null)
    applyTheme()
    setupResize()
    // 抽屉宽度动画结束后再量一次，保证 iframe 铺满正文区
    await nextTick()
    if (disposed) return
    scheduleResize(0)
    window.setTimeout(() => {
      if (!disposed) scheduleResize(0)
    }, 350)
    positionReady = true
    emit('ready')
  } catch (e) {
    if (disposed) return
    error.value = e?.message || 'EPUB 加载失败'
    emit('error', error.value)
  } finally {
    loading.value = false
  }
}

// ---------------- 章节进度 / 主题 / 尺寸 ----------------

function chapterKey(href) {
  return epubHrefKey(href)
}

function updateChapter(loc) {
  const total = Number(book?.spine?.length || 0)
  chapterTotal.value = total
  const idx = Number(loc?.start?.index)
  if (Number.isFinite(idx) && idx >= 0) {
    chapterIndex.value = idx + 1
    lastRailIndex = idx
  } else if (!chapterIndex.value) chapterIndex.value = 1
  currentHrefValue.value = String(loc?.start?.href || currentHref() || '')
  const key = chapterKey(currentHrefValue.value)
  if (key) {
    const hit = tocFlat.find((entry) => chapterKey(entry.href) === key)
    if (hit?.label) chapterLabel.value = hit.label
  }
  if (!chapterLabel.value) {
    const lower = key.toLowerCase()
    if (lower.includes('cover')) chapterLabel.value = '封面'
    else if (lower.includes('titlepage')) chapterLabel.value = '书名页'
    else if (lower.includes('toc') || lower.includes('nav')) chapterLabel.value = '目录'
    else chapterLabel.value = total ? `第 ${chapterIndex.value} 章` : '正文'
  }
  emit('progress', {
    index: chapterIndex.value,
    total,
    label: chapterLabel.value,
    percent: progressPercent.value,
  })
}

function currentHref() {
  try {
    return rendition?.currentLocation?.()?.start?.href || ''
  } catch {
    return ''
  }
}

// ---------------- 悬浮滚动导轨（按章定位） ----------------

const railRatio = computed(() =>
  chapterTotal.value > 1
    ? (chapterIndex.value - 1) / (chapterTotal.value - 1)
    : 0,
)
const railThumb = computed(() =>
  chapterTotal.value > 0 ? 1 / chapterTotal.value : 1,
)

/** 拖动/点击导轨：按比例跳到对应章节（spine 序号） */
let lastRailIndex = -1
function seekChapterRatio(ratio) {
  const total = Number(book?.spine?.length || 0)
  if (!rendition || total <= 0) return
  const index = Math.min(total - 1, Math.max(0, Math.round(ratio * (total - 1))))
  // 拖动经过同一章不重复 display（每次 display 都会重新加载章节）
  if (index === lastRailIndex) return
  lastRailIndex = index
  const section = book.spine.get(index)
  if (section?.href) {
    try {
      rendition.display(section.href)
    } catch {
      // 章节跳转失败（渲染竞态）不影响继续阅读
    }
  }
}

/** 导轨上滚轮：按章前后翻 */
function onRailWheel(deltaY) {
  if (!rendition || !deltaY) return
  try {
    if (deltaY > 0) rendition.next()
    else rendition.prev()
  } catch {
    // ignore
  }
}

function applyTheme() {
  if (!rendition) return
  const palette = readerPalette(prefs.theme)
  const rules = {
    'html, body': {
      background: `${palette.bg} !important`,
      color: `${palette.fg} !important`,
      padding: '0 24px',
      'max-width': `${prefs.maxWidth}px`,
      margin: '0 auto',
      'line-height': String(prefs.lineHeight),
      // 竖滚动条由父页悬浮导轨代替，避免 iframe 内再出现一条原生轨道
      'scrollbar-width': 'none',
    },
    '::-webkit-scrollbar': {
      width: '0 !important',
      height: '0 !important',
    },
    'body, body *': { color: `${palette.fg} !important` },
    'a, a *': { color: `${palette.fg} !important` },
    'img, svg, video': { 'max-width': '100%', height: 'auto' },
    'p': { 'line-height': String(prefs.lineHeight) },
    // 引用定位高亮（iframe 内渲染，scoped 样式进不去，随主题规则注入）
    '.viewer-flash': {
      'background-color': 'rgba(255, 205, 64, 0.55) !important',
      'box-shadow': '0 0 0 2px rgba(255, 160, 0, 0.9), 0 0 16px rgba(255, 193, 7, 0.5)',
      'border-radius': '3px',
    },
    '::selection': { background: 'rgb(255 213 79 / 45%)' },
  }
  try {
    // 同名重注册会覆盖旧规则；select 后 epub.js 把样式注入所有已挂载章节
    rendition.themes.register('zhiwen-reader', rules)
    rendition.themes.select('zhiwen-reader')
    rendition.themes.fontSize(`${prefs.fontSize}px`)
  } catch {
    // 主题注入失败不影响正文阅读
  }
}

function setupResize() {
  if (!containerEl.value || typeof ResizeObserver === 'undefined') return
  resizeObserver?.disconnect()
  resizeObserver = new ResizeObserver(() => scheduleResize())
  resizeObserver.observe(containerEl.value)
}

function scheduleResize(delay = 120) {
  if (resizeTimer) clearTimeout(resizeTimer)
  resizeTimer = window.setTimeout(() => {
    resizeTimer = null
    applyResize()
  }, delay)
}

function applyResize() {
  const el = containerEl.value
  if (!el || !rendition) return
  const width = Math.floor(el.clientWidth)
  const height = Math.floor(el.clientHeight)
  if (width < 50 || height < 50) return
  const key = `${width}x${height}`
  if (key === lastSize) return
  lastSize = key
  try {
    rendition.resize(width, height, currentCfi || undefined)
  } catch {
    // 章节切换竞态：下次 ResizeObserver 会重试
  }
}

watch(
  () => [prefs.theme, prefs.fontSize, prefs.lineHeight, prefs.maxWidth],
  () => applyTheme(),
)

async function flattenNavigation() {
  try {
    const nav = await book.loaded.navigation
    const flat = []
    const walk = (items, depth) => {
      for (const it of items || []) {
        const label = (it.label || '').trim()
        if (label) flat.push({ label, href: it.href, indent: depth })
        if (it.subitems?.length && depth < 3) walk(it.subitems, depth + 1)
      }
    }
    walk(nav.toc, 0)
    return flat
  } catch {
    return []
  }
}

function getToc() {
  return tocFlat.slice(0, 400).map((t) => ({ ...t }))
}

async function jumpTo(entry) {
  if (!entry?.href || !rendition) return
  // 目录 href 可能是畸形路径（Text/Volume01.xhtml.xhtml）或与 spine 层级不同：
  // 先解析成 spine 里的真实 href，再按 basename 兜底
  // 注意：book.spine.items 是 OPF 原始条目（只有 idref），章节对象在 spineItems
  const spineHrefs = (book?.spine?.spineItems || []).map((it) => it.href)
  const resolved = resolveSpineHref(entry.href, spineHrefs)
  const byKey = spineHrefs.find((h) => epubHrefKey(h) === epubHrefKey(entry.href))
  const candidates = [...new Set([resolved, entry.href, byKey].filter(Boolean))]
  for (const target of candidates) {
    try {
      await rendition.display(target)
    } catch {
      continue
    }
    // display() 失败不一定抛错：用 currentLocation 校验是否真的落到目标章节，
    // 没落到就换下一个候选（basename 兜底）
    let landed = ''
    try {
      landed = rendition.currentLocation?.()?.start?.href || ''
    } catch {
      // currentLocation 在渲染/销毁竞态可能抛错：按未落位处理
    }
    if (!landed || epubHrefKey(landed) === epubHrefKey(entry.href)) return
  }
  // 所有候选都没落到目标：保持当前位置
}

// ---------------- 引用定位：spine 全书扫描 ----------------

async function applyLocator(locator) {
  const anchor = locator?.anchorText
  if (!anchor || !book?.spine) return false
  const target = flattenText(anchor).slice(0, 60)
  if (target.length < 6) return false
  searching.value = true
  try {
    // book.spine.items 是 OPF 原始条目（只有 idref），章节对象在 spineItems
    for (const item of book.spine.spineItems || []) {
      if (!item?.href) continue
      let doc = null
      try {
        // Section.load() 解析出的是 <html> 元素（不是 Document），没有 .body
        doc = await item.load(book.load.bind(book))
      } catch {
        continue
      }
      const body = doc?.querySelector?.('body') || doc?.body || doc
      const flat = flattenText(body?.textContent || '')
      if (!flat.includes(target)) {
        try {
          item.unload()
        } catch {
          // 已卸载则忽略
        }
        continue
      }
      try {
        await rendition.display(item.href)
      } catch {
        try {
          item.unload()
        } catch {
          // 已卸载则忽略
        }
        continue
      }
      // 渲染后在活动 iframe 内精确定位滚动 + 高亮
      const contents = rendition.getContents()[0]
      if (contents?.document?.body) {
        const hit = findTextInElement(contents.document.body, anchor)
        if (hit?.element) {
          hit.element.scrollIntoView({ behavior: 'smooth', block: 'center' })
          flashElement(hit.element)
        }
      }
      return true
    }
    return false
  } finally {
    searching.value = false
  }
}

function applyPosition(pos) {
  if (pos?.cfi) rendition?.display(pos.cfi)
}

function prev() {
  try {
    rendition?.prev()
  } catch {
    // 章节边界/销毁竞态
  }
}

function next() {
  try {
    rendition?.next()
  } catch {
    // 章节边界/销毁竞态
  }
}

onBeforeUnmount(() => {
  disposed = true
  resizeObserver?.disconnect()
  resizeObserver = null
  if (resizeTimer) clearTimeout(resizeTimer)
  resizeTimer = null
  try {
    rendition?.destroy()
  } catch {
    // 销毁过程中的异常忽略
  }
  try {
    book?.destroy()
  } catch {
    // 包已销毁/队列正在收尾
  }
  rendition = null
  book = null
})

defineExpose({ getToc, jumpTo, applyLocator, applyPosition, prev, next })
</script>

<style scoped>
.epub-viewer {
  height: 100%;
  min-height: 0;
  position: relative;
  display: flex;
  flex-direction: column;
}

.ep-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-panel);
  flex: none;
}

.ep-progress {
  min-width: 0;
  max-width: 46%;
  font-size: var(--font-xs);
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ep-flex {
  flex: 1;
}

.ep-error {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}

.ep-body {
  position: relative;
  flex: 1;
  min-height: 0;
  display: flex;
}

.ep-container {
  flex: 1;
  min-height: 0;
}

.ep-searching {
  position: absolute;
  right: 16px;
  bottom: 16px;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: var(--radius-pill);
  font-size: var(--font-xs);
  color: var(--text-2);
  background: var(--bg-card);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.15);
}
</style>
