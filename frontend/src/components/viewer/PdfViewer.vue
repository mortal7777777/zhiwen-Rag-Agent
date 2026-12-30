<template>
  <div
    v-loading="loading"
    class="pdf-viewer"
    :style="scrollStyle"
    @copy="onCopyOcrSelection"
  >
    <div v-if="error" class="pv-error"><el-empty :description="error" /></div>
    <template v-else>
      <div class="pv-toolbar">
        <el-button text size="small" :disabled="currentPage <= 1" @click="goToPage(currentPage - 1)">‹</el-button>
        <span class="pv-progress" :title="activeLabel">
          <template v-if="activeLabel">{{ activeLabel }} · </template>第
          <input
            class="pv-page-input"
            :value="pageInput"
            @change="onPageInput"
          />
          / {{ pageCount || '-' }} 页 · {{ progressPercent }}%
        </span>
        <el-button text size="small" :disabled="currentPage >= pageCount" @click="goToPage(currentPage + 1)">›</el-button>
        <el-tooltip
          content="扫描版 PDF 没有文字层：复制本页 OCR 文字"
          placement="top"
          :show-after="600"
        >
          <el-button text size="small" :disabled="!pageCount" @click="copyPageText">
            复制本页
          </el-button>
        </el-tooltip>
        <el-button text size="small" :disabled="!pageCount" @click="openPageText">
          文字
        </el-button>
        <span class="pv-flex" />
        <el-button
          v-if="zoom !== 'width'"
          text
          size="small"
          title="恢复适合宽度"
          @click="resetZoom"
        >
          适宽
        </el-button>
        <ReaderControls
          mode="pdf"
          :zoom-label="zoomLabel"
          :can-zoom-in="canZoomIn"
          :can-zoom-out="canZoomOut"
          @zoom-in="zoomIn"
          @zoom-out="zoomOut"
        />
      </div>
      <div class="pv-body">
        <div
          ref="scrollEl"
          class="pv-scroll"
          :class="themeClass"
          @scroll="onScroll"
        >
          <div
            v-for="n in pageCount"
            :key="n"
            :ref="(el) => setPageEl(n, el)"
            class="pv-page"
            :data-page="n"
          >
            <canvas class="pv-canvas" />
            <div class="pv-text-layer textLayer" />
            <div class="pv-page-no">{{ n }}</div>
          </div>
          <div v-if="!pageCount && !loading" class="pv-error"><el-empty description="PDF 无内容" /></div>
        </div>
        <ScrollRail
          :ratio="scrollRatio"
          :thumb-ratio="scrollThumb"
          @seek="seekScrollRatio"
          @wheel="onRailWheel"
        />
      </div>
      <!-- 文字面板：扫描版 PDF 的 OCR 文字（可划选，也可整页复制） -->
      <el-dialog
        v-model="pageTextVisible"
        :title="`第 ${currentPage} 页 · 文字`"
        width="min(760px, 92vw)"
        append-to-body
        class="pv-text-dialog"
      >
        <div v-loading="pageTextLoading" class="pv-page-text">
          <el-empty
            v-if="!pageTextLoading && !pageText"
            :description="pageTextError || '本页没有可用的文字'"
          />
          <MarkdownContent v-else :content="pageText" />
        </div>
        <template #footer>
          <span class="pv-text-source">
            {{
              pageTextSource === 'ocr'
                ? '来源：解析阶段 OCR'
                : pageTextSource === 'native'
                  ? '来源：PDF 文本层'
                  : ''
            }}
          </span>
          <el-button size="small" @click="pageTextVisible = false">关闭</el-button>
          <el-button size="small" type="primary" :disabled="!pageText" @click="copyDialogText">
            复制本页
          </el-button>
        </template>
      </el-dialog>
    </template>
  </div>
</template>

<script setup>
// PDF 查看器：pdf.js 原排版渲染。
// - 懒渲染：IntersectionObserver 只渲染可视页 ±1 页，远离的页取消任务并清空画布；
// - 目录：pdf outline 书签，dest 解析为页码；
// - 引用定位：优先来源页码，并用引用文本在附近页校验（修 off-by-one / 旧页码）；
// - 位置记忆：当前页码。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as pdfjsLib from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import { ElMessage } from 'element-plus/es/components/message/index'
import ReaderControls from './ReaderControls.vue'
import ScrollRail from './ScrollRail.vue'
import MarkdownContent from '../MarkdownContent.vue'
import { getDocumentPageText } from '../../api'
import { readerPalette, useReaderPrefs } from '../../composables/useReaderPrefs'
import { findTextRangeInElement, flattenText, highlightTextRange } from './textSearch'
import { readPdfPageSamples, writePdfPageSamples } from './pdfPageCache'
import { PAGE_TOP_OFFSET, pageAtViewport, pageTopFraction } from './pdfLayout'
import { layoutOcrLines } from './ocrLayer'

pdfjsLib.GlobalWorkerOptions.workerSrc = workerUrl

const props = defineProps({
  relativePath: { type: String, required: true },
  srcUrl: { type: String, required: true },
  // 页尺寸缓存键（DocumentViewer 提供；为空时本次仍采样，只不读缓存）
  mtime: { type: String, default: '' },
})

const emit = defineEmits(['ready', 'error', 'position', 'active-change'])

const loading = ref(false)
const error = ref('')
const scrollEl = ref(null)
const pageCount = ref(0)
const currentPage = ref(1)
const pageInput = ref(1)
const zoom = ref('width')
// A−/A+ 在这组倍率之间切换（相对"适合宽度"的系数），与页尺寸/目录无关
const ZOOM_STEPS = [0.5, 0.75, 1, 1.25, 1.5, 2]
const prefs = useReaderPrefs()
const palette = computed(() => readerPalette(prefs.theme))
const scrollStyle = computed(() => ({ background: palette.value.bg }))
const themeClass = computed(() =>
  prefs.theme === 'sepia' ? 'pv-theme-sepia' : prefs.theme === 'dark' ? 'pv-theme-dark' : '',
)
const progressPercent = computed(() =>
  pageCount.value ? Math.round((currentPage.value / pageCount.value) * 100) : 0,
)
// 悬浮滚动导轨状态（位置 0~1 / 可视占比 0~1）
const scrollRatio = ref(0)
const scrollThumb = ref(0.1)

function onScroll() {
  onRailScroll()
  scheduleSyncCurrentPage()
}

function onRailScroll() {
  const sc = scrollEl.value
  if (!sc) return
  const max = sc.scrollHeight - sc.clientHeight
  scrollRatio.value = max > 0 ? sc.scrollTop / max : 0
  scrollThumb.value = sc.scrollHeight > 0 ? sc.clientHeight / sc.scrollHeight : 1
}

function seekScrollRatio(ratio) {
  const sc = scrollEl.value
  if (!sc) return
  jumpSeq += 1
  const max = sc.scrollHeight - sc.clientHeight
  sc.scrollTop = Math.min(1, Math.max(0, ratio)) * max
}

function onRailWheel(deltaY) {
  jumpSeq += 1
  scrollEl.value?.scrollBy({ top: deltaY })
}
// 目录条目（书签）：当前页往上最近的一条作为「章节名」展示
const tocEntries = ref([])
const activeLabel = computed(() => {
  let hit = null
  for (const entry of tocEntries.value) {
    if (!entry.page || entry.page > currentPage.value) continue
    if (!hit || entry.page >= hit.page) hit = entry
  }
  return hit?.label || ''
})
function zoomIndex() {
  if (typeof zoom.value !== 'number') return -1
  let best = 0
  ZOOM_STEPS.forEach((step, index) => {
    if (Math.abs(step - zoom.value) < Math.abs(ZOOM_STEPS[best] - zoom.value)) {
      best = index
    }
  })
  return best
}
const zoomLabel = computed(() => {
  const index = zoomIndex()
  if (index < 0) return '适宽'
  return `${Math.round(ZOOM_STEPS[index] * 100)}%`
})
const canZoomIn = computed(() => {
  const index = zoomIndex()
  return index < 0 ? ZOOM_STEPS.length > 1 : index < ZOOM_STEPS.length - 1
})
const canZoomOut = computed(() => {
  const index = zoomIndex()
  return index < 0 ? true : index > 0
})
function applyZoom(next) {
  zoom.value = next
  onZoomChange()
}
function zoomIn() {
  const index = zoomIndex()
  applyZoom(ZOOM_STEPS[index < 0 ? ZOOM_STEPS.indexOf(1.25) : Math.min(ZOOM_STEPS.length - 1, index + 1)])
}
function zoomOut() {
  const index = zoomIndex()
  applyZoom(ZOOM_STEPS[index < 0 ? ZOOM_STEPS.indexOf(0.75) : Math.max(0, index - 1)])
}
function resetZoom() {
  applyZoom('width')
}
// 超长书签目录只渲染前 400 条（DocumentViewer 会显示截断提示）
const TOC_LIMIT = 400

// 页状态：元素 / 基础尺寸 / 渲染任务 / 已渲染的缩放标识
const pageEls = new Map()
const pageInfo = new Map()
const pageCache = new Map()
const ocrPages = new Map()
let pdfDoc = null
let observer = null
let resizeObserver = null
let jumpSeq = 0
// IntersectionObserver 的缓冲页集合（含 rootMargin 700px 的视口外邻页），
// 只用于懒渲染；当前页由 syncCurrentPage 按真实视口计算
const bufferedPages = new Set()
// 最近一次上报的位置，用于去重（避免 scroll 事件重复 emit 相同位置）
let syncedPage = 1
let syncedTop = 0
let syncRaf = 0

function setPageEl(n, el) {
  if (el) pageEls.set(n, el)
  else pageEls.delete(n)
}

function info(n) {
  if (!pageInfo.has(n)) {
    pageInfo.set(n, { baseW: 0, baseH: 0, task: null, renderedKey: '', ocrSeq: 0 })
  }
  return pageInfo.get(n)
}

async function getPage(n) {
  if (!pageCache.has(n)) pageCache.set(n, await pdfDoc.getPage(n))
  return pageCache.get(n)
}

// ---------------- 加载 ----------------

onMounted(load)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const task = pdfjsLib.getDocument({ url: props.srcUrl })
    pdfDoc = await task.promise
    pageCount.value = pdfDoc.numPages
    await observePages()
    // 首屏先渲染（不等后台任务），避免大书"取尺寸"阻塞首次出图
    renderVisible()
    emit('ready')
    // 后台采样占位高度（修正滚动条长度），不阻塞交互
    prefetchViewports()
  } catch (e) {
    error.value = e?.message || 'PDF 加载失败'
    emit('error', error.value)
  } finally {
    loading.value = false
  }
}

async function observePages() {
  await nextTick()
  observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const n = Number(entry.target.dataset.page)
        if (entry.isIntersecting) bufferedPages.add(n)
        else bufferedPages.delete(n)
      }
      syncCurrentPage()
      renderVisible()
    },
    { root: scrollEl.value, rootMargin: '700px 0px' },
  )
  for (const el of pageEls.values()) observer.observe(el)
  // 容器宽度变化（窗口缩放）→ 重算缩放重渲染
  let resizeTimer = null
  resizeObserver = new ResizeObserver(() => {
    if (resizeTimer) clearTimeout(resizeTimer)
    resizeTimer = setTimeout(() => {
      for (const p of pageInfo.values()) p.renderedKey = ''
      for (let n = 1; n <= pageCount.value; n++) setWrapperHeight(n)
      renderVisible()
      scheduleSyncCurrentPage()
    }, 300)
  })
  if (scrollEl.value) resizeObserver.observe(scrollEl.value)
}

// 后台采样页面基础尺寸：前 5 页 + 每 40 页一页（getPage 不免费，
// 千页大书逐页取尺寸要数秒且阻塞首屏；未采样页用最近样本的宽高比估高，
// 渲染到该页时自然修正）。抽样结果按 path+mtime 缓存，重开同一文件不再采样。
let pendingSamplePages = null
let mtimeWaiters = []

function collectSamples(pages) {
  const samples = {}
  for (const n of pages) {
    const p = info(n)
    if (p.baseW && p.baseH) {
      samples[n] = [Math.round(p.baseW * 100) / 100, Math.round(p.baseH * 100) / 100]
    }
  }
  return samples
}

function persistPageSamples(pages) {
  if (!pages?.length) return
  // mtime 还没取到时先挂起（DocumentViewer 异步拿 mtime，通常早于本次采样结束）
  if (!props.mtime) {
    pendingSamplePages = pages
    return
  }
  writePdfPageSamples(props.relativePath, props.mtime, pageCount.value, collectSamples(pages))
}

// DocumentViewer 的 mtime 是异步取回来的；页尺寸缓存按 path+mtime 校验，
// 太早读取会拿到空 mtime 而恒 miss（每次都退化成重新采样前几页）
function waitForMtime(timeoutMs = 1200) {
  if (props.mtime) return Promise.resolve(props.mtime)
  return new Promise((resolve) => {
    let settled = false
    const done = (value) => {
      if (settled) return
      settled = true
      resolve(value || '')
    }
    mtimeWaiters.push(done)
    setTimeout(() => {
      if (settled) return
      mtimeWaiters = mtimeWaiters.filter((fn) => fn !== done)
      done(props.mtime || '')
    }, timeoutMs)
  })
}

watch(
  () => props.mtime,
  (mtime) => {
    if (!mtime) return
    const waiters = mtimeWaiters
    mtimeWaiters = []
    for (const resolve of waiters) resolve(mtime)
    if (!pendingSamplePages) return
    const pages = pendingSamplePages
    pendingSamplePages = null
    persistPageSamples(pages)
  },
)

async function prefetchViewports() {
  const total = pageCount.value
  if (!pdfDoc || !total) return
  const mtime = await waitForMtime()
  if (!pdfDoc) return
  const defaultPages = []
  for (let n = 1; n <= Math.min(total, 5); n++) defaultPages.push(n)
  for (let n = 10; n <= total; n += 40) defaultPages.push(n)

  const cached = readPdfPageSamples(props.relativePath, mtime || props.mtime, total)
  let samplePages = defaultPages
  if (cached) {
    samplePages = Object.keys(cached)
      .map(Number)
      .filter((n) => n >= 1 && n <= total)
      .sort((a, b) => a - b)
    for (const n of samplePages) {
      const size = cached[n] || cached[String(n)]
      if (!Array.isArray(size) || !(size[0] > 0) || !(size[1] > 0)) continue
      const p = info(n)
      p.baseW = Number(size[0])
      p.baseH = Number(size[1])
      setWrapperHeight(n)
    }
  }
  if (!samplePages.length) samplePages = defaultPages
  if (!cached) {
    for (const n of defaultPages) {
      if (!pdfDoc) return
      try {
        const page = await getPage(n)
        // page.view 是未旋转的 MediaBox；/Rotate 90/270 的页宽高会互换，
        // 必须用 1:1 视口尺寸（与我们实际渲染的 viewport 同一套坐标）
        const vp = page.getViewport({ scale: 1 })
        const p = info(n)
        p.baseW = vp.width
        p.baseH = vp.height
        setWrapperHeight(n)
      } catch {
        return
      }
      if (n % 5 === 0) await new Promise((r) => setTimeout(r, 0))
    }
    persistPageSamples(defaultPages)
  }
  // 其余页按最近样本的宽高比估占位高度
  let si = 0
  for (let n = 1; n <= total; n++) {
    if (!pdfDoc) return
    if (si < samplePages.length - 1 && n === samplePages[si + 1]) si++
    if (info(n).baseW) continue
    const s = info(samplePages[si])
    if (!s.baseW) continue
    const p = info(n)
    p.baseW = s.baseW
    p.baseH = s.baseH
    setWrapperHeight(n)
  }
  scheduleSyncCurrentPage()
}

function contentWidth() {
  const sc = scrollEl.value
  // 下限防止抽屉/浏览器窗格极窄时算出负的 scale（pdf.js 的 --scale-factor
  // 为负会让文字层宽高为 0）
  return Math.max(240, (sc ? sc.clientWidth : 600) - 48)
}

function contentHeight() {
  const sc = scrollEl.value
  return Math.max(240, (sc ? sc.clientHeight : 700) - 40)
}

/** 当前缩放档位下的 CSS 缩放：适合宽度 / 适合页面 / 百分比（相对适合宽度）。 */
function pageScale(p) {
  const widthScale = contentWidth() / p.baseW
  if (zoom.value === 'page') {
    return Math.min(widthScale, contentHeight() / p.baseH)
  }
  const factor = typeof zoom.value === 'number' ? zoom.value : 1
  return widthScale * factor
}

function setWrapperHeight(n) {
  const p = info(n)
  const el = pageEls.get(n)
  if (!el || !p.baseW) return
  el.style.height = `${Math.round(p.baseH * pageScale(p))}px`
}

// ---------------- 渲染（可视 ±1） ----------------

function desiredRange() {
  if (!bufferedPages.size) return null
  const sorted = [...bufferedPages].sort((a, b) => a - b)
  const min = Math.max(1, sorted[0] - 1)
  const max = Math.min(pageCount.value, sorted[sorted.length - 1] + 1)
  return [min, max]
}

function renderVisible() {
  const range = desiredRange()
  if (range) {
    for (let n = range[0]; n <= range[1]; n++) renderPage(n)
  }
  // 观察器还没给出可视页（初始布局/尺寸抖动）时不做清理：否则会把刚渲染好的
  // 页当成屏外页，连文字层一起清空，且没有下一次回调来恢复
  if (!range) return
  // 屏外页：取消渲染并释放画布
  for (const [n, p] of pageInfo) {
    if (n >= range[0] && n <= range[1]) continue
    if (p.task) {
      p.task.cancel()
      p.task = null
    }
    // 让再次进入视口时能重新排队渲染（旧任务会先被等待结束）
    p.renderKey = ''
    const el = pageEls.get(n)
    const canvas = el?.querySelector('canvas')
    if (canvas && p.renderedKey) {
      canvas.width = 0
      canvas.height = 0
    }
    const layerDiv = el?.querySelector('.pv-text-layer')
    if (layerDiv) {
      p.ocrSeq = (p.ocrSeq || 0) + 1
      layerDiv.innerHTML = ''
      layerDiv.classList.remove('pv-ocr-layer')
    }
    // 页被回收/重渲染后高亮框已失效，一并清掉
    el?.querySelector('.cite-focus-layer')?.remove()
    p.renderedKey = ''
  }
}

function renderPage(n) {
  const p = info(n)
  const scaleKey = `${zoom.value}-${contentWidth()}-${contentHeight()}`
  if (p.renderedKey === scaleKey) return Promise.resolve()
  // 同一页同一缩放只跑一个渲染任务：IntersectionObserver 与 goToPage 可能同时触发
  if (p.renderKey === scaleKey && p.renderPromise) return p.renderPromise
  // 同页渲染串行化：pdf.js 不允许同一 canvas 并发 render；旧任务（可能是
  // 缩放前/屏外被取消的任务）结束后再跑本次，避免渲染被静默吞掉
  const previous = p.renderPromise || Promise.resolve()
  p.renderKey = scaleKey
  const promise = previous
    .catch(() => {})
    .then(() => {
      if (!pdfDoc || p.renderKey !== scaleKey) return undefined
      return doRenderPage(n, scaleKey)
    })
    .finally(() => {
      if (p.renderPromise === promise) {
        p.renderKey = ''
        p.renderPromise = null
      }
    })
  p.renderPromise = promise
  return promise
}

async function doRenderPage(n, scaleKey) {
  const p = info(n)
  const el = pageEls.get(n)
  if (!pdfDoc || !el) return
  // 缩放/重排后旧高亮框位置失效
  el.querySelector('.cite-focus-layer')?.remove()
  p.task?.cancel()
  let task = null
  try {
    const page = await getPage(n)
    // 用本页的 scaleKey 判断任务是否仍然有效（而不是全局 renderToken：
    // IntersectionObserver 在缩放/布局变化时会多次触发 renderVisible 抬高
    // token，用 token 判定会让已完成画布的渲染跳过文字层，留下不可划选的页）
    if (!pdfDoc || p.renderKey !== scaleKey) return
    // 真实页尺寸可能与此前按邻近样本估的宽高比不同（混合尺寸/横竖页）：
    // 首次渲染时用实际 viewport 修正，避免“适宽”和占位高度按错误比例计算
    const actual = page.getViewport({ scale: 1 })
    if (p.baseW !== actual.width || p.baseH !== actual.height) {
      p.baseW = actual.width
      p.baseH = actual.height
      setWrapperHeight(n)
    }
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    const cssScale = pageScale(p)
    const viewport = page.getViewport({ scale: cssScale * dpr })
    const canvas = el.querySelector('canvas')
    canvas.width = Math.floor(viewport.width)
    canvas.height = Math.floor(viewport.height)
    canvas.style.width = `${Math.floor(viewport.width / dpr)}px`
    canvas.style.height = `${Math.floor(viewport.height / dpr)}px`
    el.style.height = `${Math.floor(viewport.height / dpr)}px`
    task = page.render({ canvasContext: canvas.getContext('2d'), viewport })
    p.task = task
    await task.promise
    // 文本层：让 PDF 可划选/复制（与画布同尺寸，使用 CSS 像素视口）
    const layerDiv = el.querySelector('.pv-text-layer')
    if (layerDiv && p.renderKey === scaleKey) {
      const textViewport = page.getViewport({ scale: cssScale })
      layerDiv.innerHTML = ''
      layerDiv.classList.remove('pv-ocr-layer')
      layerDiv.style.width = `${Math.floor(textViewport.width)}px`
      layerDiv.style.height = `${Math.floor(textViewport.height)}px`
      // pdf.js 4.x 的 span 用 --scale-factor 计算 font-size，必须是 CSS 缩放
      layerDiv.style.setProperty('--scale-factor', String(cssScale))
      try {
        const textContent = await page.getTextContent()
        if (p.renderKey === scaleKey) {
          const hasNative = (textContent.items || []).some((it) =>
            String(it.str || '').trim(),
          )
          if (hasNative) {
            const textLayer = new pdfjsLib.TextLayer({
              textContentSource: textContent,
              container: layerDiv,
              viewport: textViewport,
            })
            // TextLayer 构造器按未旋转页面写宽高；/Rotate 90/270 需要翻转成
            // 屏幕坐标尺寸（mustFlip=true），否则文字层与画布差 90°
            pdfjsLib.setLayerDimensions(layerDiv, textViewport, true)
            await textLayer.render()
          } else {
            // 扫描版：pdf.js 文本层为空，用解析阶段 OCR 行框叠加透明可划选文字层
            void renderOcrTextLayer(n, layerDiv, textViewport, scaleKey, p)
          }
        }
      } catch (err) {
        // 文本层失败不影响画布阅读，但留下线索便于回归（重影 bug 就出在这里）
        if (import.meta.env.DEV) console.warn('[PdfViewer] text layer render failed', err)
      }
    }
    if (p.renderKey === scaleKey) p.renderedKey = scaleKey
  } catch {
    // RenderingCancelledException 是懒渲染的正常路径，其余单页失败也不致命
  } finally {
    if (p.task === task) p.task = null
  }
}

function pageLayouts() {
  const layouts = []
  for (let n = 1; n <= pageCount.value; n++) {
    const el = pageEls.get(n)
    if (!el) continue
    layouts.push({ page: n, top: el.offsetTop, height: el.offsetHeight })
  }
  return layouts
}

// 当前页 = 真实视口里可见面积最大的页（不包含 700px 预加载缓冲）。
// 位置记忆随滚动记录页码 + 页内比例，收起/展开可按同一位置精确回放。
function syncCurrentPage() {
  const sc = scrollEl.value
  if (!sc) return
  const layouts = pageLayouts()
  const page = pageAtViewport(
    layouts,
    sc.scrollTop,
    sc.clientHeight,
    sc.scrollHeight,
  )
  if (!page) return
  const layout = layouts.find((p) => p.page === page)
  const top = pageTopFraction(layout, sc.scrollTop)
  if (page !== currentPage.value) {
    currentPage.value = page
    pageInput.value = page
    emit('active-change', { page })
  }
  if (page !== syncedPage || Math.abs(top - syncedTop) > 0.002) {
    syncedPage = page
    syncedTop = top
    emit('position', { v: 2, page, top })
  }
}

function scheduleSyncCurrentPage() {
  if (syncRaf) return
  syncRaf = requestAnimationFrame(() => {
    syncRaf = 0
    syncCurrentPage()
  })
}

// ---------------- 跳页 / 目录 ----------------

/** 目标页真实尺寸（未采样页此前是按最近样本估算的高度）。 */
async function ensurePageMetrics(n) {
  const p = info(n)
  if (!pdfDoc || p.baseW) return
  try {
    const page = await getPage(n)
    const vp = page.getViewport({ scale: 1 })
    p.baseW = vp.width
    p.baseH = vp.height
    setWrapperHeight(n)
  } catch {
    // 取尺寸失败沿用估算值
  }
}

// 目标页顶部（可加页内比例）与视口顶的偏差；≤2px 视为对齐。
function alignPageTop(n, top, offset) {
  const el = pageEls.get(n)
  const sc = scrollEl.value
  if (!el || !sc) return true
  const pageTop = el.getBoundingClientRect().top + top * el.getBoundingClientRect().height
  const delta = pageTop - sc.getBoundingClientRect().top - offset
  if (Math.abs(delta) <= 2) return true
  sc.scrollTop += delta
  return false
}

// 渲染/布局会让上方页高修正，滚动后按 rect 校正。相邻页的渲染发生在
// 目标页之后，单次校正会被后续位移再顶开——要求连续 3 帧偏差 <=2px 才收敛。
// 取消由 goToPage 在整段跳转（含取尺寸/渲染/校正）期间监听用户滚轮/触摸/拖动。
async function realignPage(n, top, offset, seq) {
  let stable = 0
  for (let i = 0; i < 18; i++) {
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r())))
    if (seq !== jumpSeq) return
    if (alignPageTop(n, top, offset)) {
      stable += 1
      if (stable >= 3) return
    } else {
      stable = 0
    }
  }
}

async function goToPage(n, { flash = false, top = 0 } = {}) {
  const target = Math.min(Math.max(1, n | 0), pageCount.value || 1)
  const fraction = Math.min(0.98, Math.max(0, Number(top) || 0))
  currentPage.value = target
  pageInput.value = target
  // 立即上报，目录高亮/位置记忆不必等 IntersectionObserver 回调
  syncedPage = target
  syncedTop = fraction
  emit('active-change', { page: target })
  emit('position', { v: 2, page: target, top: fraction })
  const sc = scrollEl.value
  const el = pageEls.get(target)
  if (!sc || !el) return
  const seq = ++jumpSeq
  // 用户在此期间自己滚轮/触摸/拖动会取消整段跳转与校正，不能把人拉回落点
  const cancel = () => {
    if (seq === jumpSeq) jumpSeq += 1
  }
  sc.addEventListener('wheel', cancel, { passive: true })
  sc.addEventListener('touchstart', cancel, { passive: true })
  sc.addEventListener('pointerdown', cancel, { passive: true })
  try {
    await ensurePageMetrics(target)
    if (seq !== jumpSeq) return
    // 先按当前（可能仍是估算的）偏移落位，触发目标页渲染
    sc.scrollTop = Math.max(
      0,
      el.offsetTop + fraction * el.getBoundingClientRect().height - PAGE_TOP_OFFSET,
    )
    renderVisible()
    await renderPage(target)
    if (seq !== jumpSeq) return
    await realignPage(target, fraction, PAGE_TOP_OFFSET, seq)
    if (flash && seq === jumpSeq) {
      el.classList.add('pv-flash')
      setTimeout(() => el.classList.remove('pv-flash'), 1800)
    }
  } finally {
    sc.removeEventListener('wheel', cancel)
    sc.removeEventListener('touchstart', cancel)
    sc.removeEventListener('pointerdown', cancel)
  }
}

function onPageInput(e) {
  const n = Number(String(e.target.value).replace(/\D/g, ''))
  if (n) goToPage(n)
  // 无效输入或越界页码（goToPage 会同步夹紧 pageInput）时，DOM 里的原始文本
  // 不会因 :value 未变化而被 Vue 重写，这里同步回显成实际页码；只挂 @change
  // （文本输入框回车/失焦都会触发），避免回车时 keyup.enter 再读一次被重置后的
  // 页码又跳一次页
  if (e?.target) e.target.value = String(pageInput.value)
}

function onZoomChange() {
  for (const p of pageInfo.values()) p.renderedKey = ''
  for (let n = 1; n <= pageCount.value; n++) setWrapperHeight(n)
  renderVisible()
  scheduleSyncCurrentPage()
}

const destCache = new Map()

async function resolveDest(item) {
  try {
    let dest = item.dest
    if (typeof dest === 'string') {
      if (destCache.has(dest)) return destCache.get(dest)
      dest = await pdfDoc.getDestination(dest)
    }
    if (Array.isArray(dest) && dest[0]) {
      const idx = await pdfDoc.getPageIndex(dest[0])
      const page = idx + 1
      // dest = [ref, view, x, y, ...]；y 是 PDF 用户空间坐标（底部为原点），
      // 换算成页内比例后跳转落在书签指向的位置而不是页首
      let top = 0
      const y = dest[3]
      if (typeof y === 'number' && Number.isFinite(y)) {
        try {
          const pg = await getPage(page)
          // 旋转页的用户空间 y 不能线性映射到屏幕纵向，保守按页首处理
          if (Number(pg.rotate || 0) % 360 === 0) {
            const [, y1, , y2] = pg.view
            const h = y2 - y1
            if (h > 0) top = Math.min(0.98, Math.max(0, (y2 - y) / h))
          }
        } catch {
          // 坐标解析失败按页首
        }
      }
      const out = { page, top }
      if (typeof item.dest === 'string') destCache.set(item.dest, out)
      return out
    }
  } catch {
    // 无效书签条目忽略
  }
  return null
}

// 书签标题修复：这批 PDF 的书签是 GBK 字节被 pdf.js 按 Latin-1 解码
// （显示成 "Ê×Ò³" 式乱码），重编码回字节再按 GBK 解出中文；
// 顺手剥掉试用版工具写进书签的水印前缀
function repairOutlineTitle(t) {
  if (!t) return '（无标题）'
  const s = t.split('[Trial version]').join('').trim()
  if (/[\u00C0-\u00FF]/.test(s)) {
    try {
      const bytes = new Uint8Array(s.length)
      for (let i = 0; i < s.length; i++) bytes[i] = s.charCodeAt(i) & 0xff
      const fixed = new TextDecoder('gbk').decode(bytes)
      if (!fixed.includes('\uFFFD') && /[\u4e00-\u9fff]/.test(fixed)) {
        return fixed
      }
    } catch {
      // TextDecoder 不支持 gbk 时原样返回
    }
  }
  return s || '（无标题）'
}

async function getToc() {
  if (!pdfDoc) return []
  try {
    const outline = await pdfDoc.getOutline()
    if (!outline?.length) return []
    const flat = []
    let truncated = false
    const walk = (items, depth) => {
      for (const it of items) {
        if (flat.length >= TOC_LIMIT) {
          truncated = true
          return
        }
        flat.push({ item: it, depth })
        if (it.items?.length && depth < 3) walk(it.items, depth + 1)
      }
    }
    walk(outline, 0)
    // dest → 页码并行解析（串行时几百条书签要秒级）
    await Promise.all(
      flat.map(async (e) => {
        const dest = await resolveDest(e.item)
        e.page = dest?.page ?? null
        e.top = dest?.top || 0
      }),
    )
    const entries = flat.map((e) => ({
      label: repairOutlineTitle(e.item.title),
      page: e.page,
      indent: e.depth,
      ...(e.top ? { top: e.top } : {}),
    }))
    tocEntries.value = entries
    return {
      entries,
      truncated,
    }
  } catch {
    return []
  }
}

// ---------------- 引用定位 / 位置恢复 ----------------

async function findPageByText(anchor, from, window = 2) {
  const target = flattenText(anchor).slice(0, 60)
  if (target.length < 6) return null
  const start = Math.max(1, from - window)
  const end =
    window === Infinity
      ? Math.min(pageCount.value, 400)
      : Math.min(pageCount.value, from + window)
  for (let n = start; n <= end; n++) {
    const page = await getPage(n)
    const tc = await page.getTextContent()
    const flat = flattenText(tc.items.map((it) => it.str).join(''))
    if (flat.includes(target)) return n
  }
  return null
}

async function applyLocator(locator) {
  if (!pdfDoc) return false
  let page = locator?.page || null
  const anchor = locator?.anchorText || ''
  if (anchor) {
    const fixed = await findPageByText(
      anchor,
      page || 1,
      page ? 2 : Infinity,
    )
    if (fixed) page = fixed
    else if (!page) return false
  }
  if (!page || page < 1 || page > pageCount.value) return false
  await goToPage(page, { flash: true })
  // 页面描边只是兜底：在已渲染的文字层里按引用文本定位命中片段，覆盖层高亮
  if (anchor) {
    const el = pageEls.get(page)
    const layerDiv = el?.querySelector('.pv-text-layer')
    if (el && layerDiv?.childElementCount) {
      const hit = findTextRangeInElement(layerDiv, anchor)
      if (hit?.range) {
        const rects = Array.from(hit.range.getClientRects()).filter(
          (r) => r.width > 1 && r.height > 1,
        )
        if (highlightTextRange(hit.range, el) && rects.length) {
          // 命中片段可能在页的下半部（或长页/双栏），把第一行滚到视口 30% 处
          const sc = scrollEl.value
          const first = rects[0]
          if (sc) {
            const cRect = sc.getBoundingClientRect()
            if (first.top < cRect.top + 40 || first.bottom > cRect.bottom - 40) {
              sc.scrollTo({
                top: Math.max(0, sc.scrollTop + first.top - cRect.top - cRect.height * 0.3),
                behavior: 'smooth',
              })
            }
          }
        }
      }
    }
  }
  return true
}

function applyPosition(pos) {
  // v: 2 起带页内比例；旧格式 { page } 由带 700px 预加载边距的可见集取 max
  // 算出（系统性偏大，且收起/展开会累加），视为失效记忆，从第 1 页重新开始
  if (pos?.v !== 2 || !pos.page) return
  goToPage(pos.page, { top: pos.top || 0 })
}

function jumpTo(entry) {
  if (entry?.page) goToPage(entry.page, { flash: true, top: entry.top || 0 })
}

function prev() {
  if (currentPage.value > 1) goToPage(currentPage.value - 1)
}

function next() {
  if (currentPage.value < pageCount.value) goToPage(currentPage.value + 1)
}

// ---------------- 页面文字：扫描件无文本层时的 OCR 复制/查看 ----------------

// 扫描版 PDF 整页是图片，pdf.js 文本层为空、无法划选复制；解析阶段已按页
// OCR 并缓存（markdown + 行级像素框），这里按需取当前页文字与行框，在页面上
// 叠加透明可划选文字层。桌面壳打开的任意文件（绝对路径）不在知识库目录内，
// 跳过后端直接用 PDF 自身文本层。
const isKbPath = computed(
  () => !/^([a-zA-Z]:[\\/]|[\\/])/.test(String(props.relativePath || '')),
)
const pageTextVisible = ref(false)
const pageTextLoading = ref(false)
const pageText = ref('')
const pageTextSource = ref('')
const pageTextError = ref('')
let pageTextReq = 0

function loadOcrPage(n) {
  if (!isKbPath.value) {
    return Promise.resolve({ lines: [], width: 0, height: 0 })
  }
  if (!ocrPages.has(n)) {
    const promise = getDocumentPageText(props.relativePath, n)
      .then((data) => ({
        lines: Array.isArray(data?.lines) ? data.lines : [],
        width: Number(data?.width) || 0,
        height: Number(data?.height) || 0,
      }))
      .catch(() => ({ lines: [], width: 0, height: 0 }))
    ocrPages.set(n, promise)
  }
  return ocrPages.get(n)
}

async function renderOcrTextLayer(n, layerDiv, textViewport, scaleKey, p) {
  const seq = (p.ocrSeq = (p.ocrSeq || 0) + 1)
  const info = await loadOcrPage(n)
  if (!pdfDoc || !layerDiv.isConnected || p.ocrSeq !== seq) return
  if (p.renderKey !== scaleKey && p.renderedKey !== scaleKey) return
  if (!info.lines.length || !info.width || !info.height) return
  const laid = layoutOcrLines(
    info.lines,
    info.width,
    info.height,
    Math.floor(textViewport.width),
    Math.floor(textViewport.height),
  )
  if (!laid.length) return
  layerDiv.innerHTML = ''
  layerDiv.classList.add('pv-ocr-layer')
  const spans = []
  for (const item of laid) {
    const span = document.createElement('span')
    span.className = 'ocr-line'
    span.textContent = item.text
    span.style.left = `${item.left}px`
    span.style.top = `${item.top}px`
    span.style.fontSize = `${item.fontSize}px`
    layerDiv.appendChild(span)
    spans.push([span, item])
  }
  // 中文字体宽度不一定等于 OCR 框宽，按实测自然宽横向缩放到行框宽度，
  // 划选高亮才能贴合扫描页上的文字行（纯视觉校正，不影响复制文本）
  for (const [span, item] of spans) {
    const natural = span.getBoundingClientRect().width
    if (natural > 0 && item.width > 0) {
      span.style.transform = `scaleX(${item.width / natural})`
    }
  }
}

// 跨行复制 OCR 透明文字层时，浏览器默认会把绝对定位的 span 直接拼接成一段；
// 按行取选区交集并补齐换行（单行内部分选择保持原样，原生文字层不受影响）。
function onCopyOcrSelection(event) {
  const sel = window.getSelection?.()
  if (!sel || sel.isCollapsed || !sel.rangeCount) return
  const selRange = sel.getRangeAt(0)
  const lineEls = Array.from(document.querySelectorAll('.pv-ocr-layer .ocr-line'))
  if (!lineEls.length) return
  const parts = []
  for (const el of lineEls) {
    if (!selRange.intersectsNode(el)) continue
    const lineRange = document.createRange()
    lineRange.selectNodeContents(el)
    const inter = selRange.cloneRange()
    if (selRange.compareBoundaryPoints(Range.START_TO_START, lineRange) < 0) {
      inter.setStart(lineRange.startContainer, lineRange.startOffset)
    }
    if (selRange.compareBoundaryPoints(Range.END_TO_END, lineRange) > 0) {
      inter.setEnd(lineRange.endContainer, lineRange.endOffset)
    }
    if (inter.collapsed) continue
    const part = inter.toString()
    if (part) parts.push(part)
  }
  if (!parts.length || !event.clipboardData) return
  event.preventDefault()
  event.clipboardData.setData('text/plain', parts.join('\n'))
}

async function pdfjsPageText(n) {
  try {
    const page = await getPage(n)
    const tc = await page.getTextContent()
    return tc.items
      .map((it) => `${it.str || ''}${it.hasEOL ? '\n' : ''}`)
      .join('')
      .replace(/[ \t]+\n/g, '\n')
      .trim()
  } catch {
    return ''
  }
}

/** 取第 n 页文字：OCR 缓存优先，PDF 原生文本层兜底。返回空串表示本页无文字。 */
async function fetchPageText(n = currentPage.value) {
  const req = ++pageTextReq
  pageTextLoading.value = true
  pageTextError.value = ''
  let text = ''
  let source = ''
  try {
    if (isKbPath.value) {
      try {
        const data = await getDocumentPageText(props.relativePath, n)
        if (req !== pageTextReq) return ''
        text = data.text || ''
        source = data.source || ''
      } catch {
        // 后端不可用/文档未解析：退回 PDF 自身文本层
      }
    }
    if (!text) {
      text = await pdfjsPageText(n)
      source = text ? 'native' : ''
    }
    if (req !== pageTextReq) return ''
    pageText.value = text
    pageTextSource.value = source
    if (!text) pageTextError.value = '本页没有可用的文字（扫描件可能尚未解析）'
    return text
  } finally {
    if (req === pageTextReq) pageTextLoading.value = false
  }
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    return
  } catch {
    // 非安全上下文/权限被拒：退回隐藏 textarea
  }
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;'
  document.body.appendChild(ta)
  ta.select()
  try {
    document.execCommand('copy')
  } finally {
    document.body.removeChild(ta)
  }
}

async function copyPageText() {
  const text = await fetchPageText()
  if (!text) {
    ElMessage.warning(pageTextError.value || '本页没有可复制的文字')
    return
  }
  await copyText(text)
  ElMessage.success(`已复制第 ${currentPage.value} 页文字（${text.length} 字）`)
}

function openPageText() {
  pageTextVisible.value = true
  fetchPageText()
}

async function copyDialogText() {
  if (!pageText.value) return
  await copyText(pageText.value)
  ElMessage.success(`已复制第 ${currentPage.value} 页文字（${pageText.value.length} 字）`)
}

// 面板打开时跟随当前页刷新（弹窗是模态的，正常滚动不会触发）
watch(currentPage, (n) => {
  if (pageTextVisible.value) fetchPageText(n)
})

// ---------------- 清理 ----------------

onBeforeUnmount(() => {
  if (syncRaf) cancelAnimationFrame(syncRaf)
  syncRaf = 0
  observer?.disconnect()
  resizeObserver?.disconnect()
  for (const p of pageInfo.values()) p.task?.cancel()
  pageCache.clear()
  ocrPages.clear()
  pdfDoc?.destroy()
  pdfDoc = null
})

defineExpose({ getToc, jumpTo, applyLocator, applyPosition, prev, next })
</script>

<style scoped>
.pdf-viewer {
  height: 100%;
  display: flex;
  flex-direction: column;
}

.pv-error {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}

.pv-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-panel);
  flex: none;
}

.pv-flex {
  flex: 1;
}

/* 窄窗格下整组换行，不把按钮文字拆成竖排 */
.pv-toolbar :deep(.el-button) {
  white-space: nowrap;
}

/* 文字面板（扫描版 PDF 的 OCR 文字）：内容区可滚动、可划选 */
.pv-page-text {
  min-height: 180px;
  max-height: 62vh;
  overflow-y: auto;
  padding-right: 6px;
  color: var(--text-1);
  font-size: var(--font-base);
  line-height: 1.7;
}

.pv-text-source {
  margin-right: 12px;
  color: var(--text-3);
  font-size: var(--font-xs);
}

.pv-progress {
  font-size: var(--font-sm);
  color: var(--text-2);
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  max-width: 46%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pv-page-input {
  width: 44px;
  text-align: center;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 2px 4px;
  font-size: var(--font-sm);
  background: transparent;
  color: var(--text-1);
}

.pv-body {
  position: relative;
  flex: 1;
  min-height: 0;
  display: flex;
}

.pv-scroll {
  flex: 1;
  position: relative; /* offsetTop 相对本容器计算 */
  overflow: auto; /* 极窄窗格下页面可横向滚动，而不是被裁掉 */
  padding: 20px;
  background: transparent;
}

/* 竖滚动条由悬浮导轨（ScrollRail）代替；保留横向滚动条（放大后需左右翻看） */
.pv-scroll::-webkit-scrollbar:vertical {
  width: 0;
}

/* 纸张主题：PDF 是位图渲染，只能用滤镜近似（页面白底 → 护眼泛黄 / 深色反相） */
.pv-theme-sepia {
  filter: sepia(0.35) saturate(0.95) brightness(0.98);
}

.pv-theme-dark {
  filter: invert(0.92) hue-rotate(180deg) brightness(0.95);
}

.pv-page {
  position: relative;
  margin: 0 auto 18px;
  width: fit-content;
  min-height: 200px;
  background: #fff;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.22);
  border-radius: var(--radius-xs);
  overflow: hidden;
}

.pv-canvas {
  display: block;
}

.pv-page-no {
  position: absolute;
  bottom: 4px;
  right: 8px;
  font-size: var(--font-2xs);
  color: var(--text-3);
  background: rgba(127, 127, 127, 0.12);
  border-radius: var(--radius-xs);
  padding: 0 5px;
}

.pv-flash {
  outline: 3px solid rgba(255, 213, 79, 0.9);
  outline-offset: 2px;
  transition: outline-color 1.2s ease;
}
</style>

<!-- pdf.js 的 TextLayer 在运行时生成 span/br，没有 scoped 的 data-v 属性，
     这些规则必须是全局样式（用 .pv-text-layer 前缀限定作用域）。否则文字层
     退化成普通 inline 文本堆在页面左上角，与画布文字重复显示（重影 bug）。 -->
<style>
.pv-text-layer {
  position: absolute;
  inset: 0;
  overflow: hidden;
  line-height: 1;
  -webkit-text-size-adjust: none;
  text-size-adjust: none;
  transform-origin: 0 0;
  z-index: 2;
}

.pv-text-layer :is(span, br) {
  color: transparent;
  position: absolute;
  white-space: pre;
  cursor: text;
  transform-origin: 0% 0%;
}

.pv-text-layer span.markedContent {
  top: 0;
  height: 0;
}

/* OCR 透明文字层：行框绝对定位、字号随行高，横向 scaleX 对齐扫描行宽 */
.pv-text-layer .ocr-line {
  display: inline-block;
  right: auto;
  bottom: auto;
  font-family: serif;
  white-space: pre;
}

.pv-text-layer ::selection {
  background: rgba(22, 119, 255, 0.25);
}

.pv-text-layer br::selection {
  background: transparent;
}
</style>
