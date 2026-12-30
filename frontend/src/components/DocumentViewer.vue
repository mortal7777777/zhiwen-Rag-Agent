<template>
  <el-drawer
    v-model="visible"
    :size="drawerSize"
    :class="['doc-viewer-drawer', { wide }]"
    :destroy-on-close="destroyOnClose"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    modal-class="doc-viewer-mask"
    append-to-body
    @closed="onClosed"
  >
    <template #header>
      <div class="dv-header">
        <span class="dv-title" :title="relativePath">{{ title }}</span>
        <span class="dv-header-flex" />
        <el-button
          v-if="localMode"
          text
          size="small"
          class="dv-reveal-btn"
          @click="revealLocal"
        >
          在文件夹中显示
        </el-button>
        <el-tooltip
          content="收起（保留阅读位置，右侧书图标可展开）"
          placement="bottom"
          :show-after="600"
          :hide-after="600"
        >
          <el-button
            text
            circle
            class="dv-collapse-btn"
            aria-label="收起"
            @click="collapse"
          >
            <el-icon :size="16"><DArrowRight /></el-icon>
          </el-button>
        </el-tooltip>
        <el-tooltip
          :content="wide ? '退出全屏' : '全屏阅读'"
          placement="bottom"
          :show-after="600"
          :hide-after="600"
        >
          <el-button
            text
            circle
            class="dv-wide-btn"
            :aria-label="wide ? '退出全屏' : '全屏阅读'"
            @click="toggleWide"
          >
            <el-icon :size="16"><FullScreen /></el-icon>
          </el-button>
        </el-tooltip>
      </div>
    </template>
    <div class="dv-layout">
      <aside v-if="toc.length" v-show="!tocCollapsed" class="dv-toc">
        <div class="dv-toc-head">
          <span>目录（{{ toc.length }}{{ tocTruncated ? '+' : '' }}）</span>
          <el-icon class="dv-toc-toggle" title="收起目录" @click="tocCollapsed = true">
            <DArrowLeft />
          </el-icon>
        </div>
        <div class="dv-toc-filter">
          <el-input v-model="tocQuery" size="small" placeholder="筛选目录" clearable>
            <template #prefix><el-icon :size="13"><Search /></el-icon></template>
          </el-input>
        </div>
        <div ref="tocListEl" class="dv-toc-list">
          <div
            v-for="(t, i) in visibleToc"
            :key="i"
            class="dv-toc-item"
            :class="{ active: isActive(t) }"
            :style="{ paddingLeft: `${10 + t.indent * 14}px` }"
            :title="t.label"
            :data-href="t.href || ''"
            :data-page="t.page ?? ''"
            :data-id="t.id || ''"
            @click="jumpTo(t)"
          >
            <span class="dv-toc-label">{{ t.label }}</span>
            <span v-if="t.page" class="dv-toc-page">{{ t.page }}</span>
          </div>
          <div v-if="!visibleToc.length" class="dv-toc-empty">没有匹配的目录项</div>
          <div v-if="tocTruncated" class="dv-toc-note">
            目录过长，仅显示前 {{ toc.length }} 条
          </div>
        </div>
      </aside>
      <div
        class="dv-main"
        :class="{ 'no-toc': !toc.length || tocCollapsed }"
        @mouseup="captureSelection"
        @keyup="captureSelection"
      >
        <el-icon
          v-if="toc.length && tocCollapsed"
          class="dv-toc-expand"
          title="展开目录"
          @click="tocCollapsed = false"
        >
          <List />
        </el-icon>
        <el-empty v-if="remoteError" :description="remoteError" />
        <component
          v-else-if="viewerReady"
          :is="viewerComp"
          :key="viewerKey"
          ref="viewerRef"
          :relative-path="relativePath"
          :src-url="srcUrl"
          v-bind="viewerExtraProps"
          @ready="onReady"
          @error="onError"
          @position="onPosition"
          @active-change="onActiveChange"
          @selection="onEpubSelection"
        />
        <!-- 划选操作条：解释 / 翻译 / 总结（直接带原文进对话） -->
        <div v-if="selection.text" class="dv-selection-bar">
          <span class="dv-selection-preview">{{ selectionPreview }}</span>
          <el-button size="small" type="primary" @click="askSelection('explain')">
            解释
          </el-button>
          <el-button size="small" @click="askSelection('translate')">翻译</el-button>
          <el-button size="small" @click="askSelection('summarize')">总结</el-button>
          <el-icon class="dv-selection-close" title="取消" @click="clearSelection">
            <Close />
          </el-icon>
        </div>
      </div>
    </div>
  </el-drawer>

  <!-- 收起后的悬浮入口：右侧书图标，点击重新展开（阅读位置保留） -->
  <teleport to="body">
    <button
      v-if="collapsed"
      type="button"
      class="dv-float-open"
      title="展开文档阅读器"
      aria-label="展开文档阅读器"
      @click="expand"
    >
      <el-icon :size="18"><Reading /></el-icon>
    </button>
  </teleport>
</template>

<script setup>
// 文档查看器统一入口（知识库页 / 聊天引用共用）：
// - 按扩展名分发：pdf→pdf.js，epub→epub.js，docx→docx-preview，其余→文本查看器；
// - 目录侧栏统一渲染（各查看器提供 getToc/jumpTo）；
// - 定位优先级：引用定位（page/anchorText）→ 上次记住的位置；
// - 位置记忆按相对路径存 localStorage，文档 mtime 变化即失效。
import {
  computed,
  defineAsyncComponent,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from 'vue'
import { Close, DArrowLeft, DArrowRight, FullScreen, List, Reading, Search } from '@element-plus/icons-vue'
import { fetchDocumentFileBlob, fetchDocumentFileBlobUrl, listDocuments } from '../api'
import { revealFile } from '../composables/useDesktopFiles'
import TextViewer from './viewer/TextViewer.vue'
import ImageViewer from './viewer/ImageViewer.vue'
import { epubHrefKey } from './viewer/epubHref'
import { createPositionSaver, loadPosition } from './viewer/positionMemory'
import { decodeText, dirName, toBytes } from './viewer/localSource'

// 重型渲染器（pdf.js / epub.js / docx-preview）按需异步加载
const DocxViewer = defineAsyncComponent(() => import('./viewer/DocxViewer.vue'))
const EpubViewer = defineAsyncComponent(() => import('./viewer/EpubViewer.vue'))
const PdfViewer = defineAsyncComponent(() => import('./viewer/PdfViewer.vue'))

const emit = defineEmits(['ask-selection'])

const visible = ref(false)
// 收起 ≠ 关闭：收起保留组件与阅读位置，右侧悬浮书图标可再展开；X 才是真关闭
const collapsed = ref(false)
const destroyOnClose = ref(true)
const relativePath = ref('')
const locator = ref(null)
const mtime = ref('')
const toc = ref([])
const tocTruncated = ref(false)
const tocCollapsed = ref(false)
const tocQuery = ref('')
const tocListEl = ref(null)
const viewerRef = ref(null)
const activeId = ref('')
const activeInfo = ref(null)
// 本地文件模式（桌面壳文件链接预览）：不经后端接口，直接用 IPC 读到的字节
const localMode = ref(false)
const localKind = ref('')
const localBaseDir = ref('')
const localPreviewData = ref(null)
const localSrcData = ref(null)
const localObjectUrl = ref('')
// C3：全局 API Token 下 pdf.js / docx-preview / epub.js 直链拿不到鉴权头会 401，
// 知识库文档改走带鉴权的 axios 取 blob（pdf/docx 用 object URL，epub 用原始字节）
const remoteObjectUrl = ref('')
const remoteEpubData = ref(null)
const remoteReady = ref(false)
const remoteError = ref('')
// 组件实例 key：知识库文档=相对路径；本地文件每次打开独立 key，保证重新挂载
const viewerKey = ref('')
let localSeq = 0
const WIDE_KEY = 'rag_reader_wide'
const wide = ref(false)
try {
  wide.value = localStorage.getItem(WIDE_KEY) === '1'
} catch {
  // 存储不可用：保持默认 70%
}
const drawerSize = computed(() => (wide.value ? '100%' : '70%'))
const visibleToc = computed(() => {
  const q = tocQuery.value.trim().toLowerCase()
  if (!q) return toc.value
  return toc.value.filter((entry) => String(entry.label || '').toLowerCase().includes(q))
})
const selection = ref({ text: '', context: '', page: null })
const selectionPreview = computed(() => {
  const text = String(selection.value.text || '').replace(/\s+/g, ' ').trim()
  return text.length > 90 ? `${text.slice(0, 90)}…` : text
})

/** DOM 查看器（文本/DOCX/PDF 文本层）的选区：取原文 + 所在段落 + 页码 */
function captureSelection(event) {
  if (event?.target?.closest?.('.dv-selection-bar')) return
  const sel = window.getSelection()
  const text = sel?.toString().trim() || ''
  if (text.length < 2) return
  const anchor = sel.anchorNode
  const el = anchor?.nodeType === 3 ? anchor.parentElement : anchor
  if (!el?.closest) return
  const pageEl = el.closest('.pv-page')
  const page = pageEl ? Number(pageEl.dataset.page) : null
  let context = text
  if (!pageEl) {
    // 文本/DOCX：取最近块级容器的完整段落，帮助模型解决指代
    const block = el.closest(
      'p, li, blockquote, pre, h1, h2, h3, h4, h5, h6, .doc-section',
    )
    context = String(block?.innerText || text).trim().slice(0, 1500)
  }
  selection.value = { text: text.slice(0, 4000), context, page }
}

/** EPUB 在 iframe 内渲染，父页面拿不到选区，由 EpubViewer 转发 */
function onEpubSelection(payload) {
  if (!payload?.text) return
  selection.value = {
    text: String(payload.text).slice(0, 4000),
    context: String(payload.context || payload.text).slice(0, 1500),
    page: null,
  }
}

function askSelection(intent) {
  if (!selection.value.text) return
  emit('ask-selection', {
    ...selection.value,
    source: relativePath.value,
    intent,
  })
  clearSelection()
}

function clearSelection() {
  selection.value = { text: '', context: '', page: null }
  try {
    window.getSelection()?.removeAllRanges()
  } catch {
    /* ignore */
  }
}

let saver = null
let mtimeWaiter = null
let openSeq = 0
// 初始加载/位置恢复完成前不写位置记忆：查看器加载期间会先上报"书的开头"，
// 若此时 saver 已经入队，慢加载（大 EPUB/取目录超时）会把记住的阅读位置覆盖掉
let restorePending = false

// 文档列表缓存（拿 mtime 用，60s TTL）
let docListCache = { at: 0, list: [] }

const baseName = computed(() => {
  const path = String(relativePath.value || '')
  return path.split(/[\\/]/).filter(Boolean).pop() || ''
})

const title = computed(() => `📄 ${baseName.value || '文档查看'}`)

const suffix = computed(() => {
  const name = baseName.value
  const idx = name.lastIndexOf('.')
  return idx >= 0 ? name.slice(idx).toLowerCase() : ''
})

const viewerComp = computed(() => {
  if (localMode.value && localKind.value === 'image') return ImageViewer
  if (suffix.value === '.pdf') return PdfViewer
  if (suffix.value === '.epub') return EpubViewer
  if (suffix.value === '.docx') return DocxViewer
  return TextViewer
})

const viewerReady = computed(() => localMode.value || remoteReady.value)

const srcUrl = computed(() => {
  if (localMode.value) return localObjectUrl.value
  return remoteObjectUrl.value || ''
})

// 只有 PDF 用 mtime 做页尺寸缓存键；本地文本传预处理数据；本地/远端 EPUB 传原始字节
const viewerExtraProps = computed(() => {
  if (localMode.value) {
    if (suffix.value === '.pdf') return { mtime: mtime.value }
    if (suffix.value === '.epub') return { srcData: localSrcData.value }
    if (localKind.value === 'markdown' || localKind.value === 'text') {
      return { previewData: localPreviewData.value, baseDir: localBaseDir.value }
    }
    if (localKind.value === 'image') return { alt: baseName.value }
    return {}
  }
  if (suffix.value === '.pdf') return { mtime: mtime.value }
  if (suffix.value === '.epub') return { srcData: remoteEpubData.value }
  return {}
})

async function fetchMtime(path) {
  try {
    if (Date.now() - docListCache.at > 60_000) {
      docListCache.list = await listDocuments()
      docListCache.at = Date.now()
    }
    const row = docListCache.list.find((d) => d.relative_path === path)
    return row?.modified || ''
  } catch {
    return ''
  }
}

function revokeLocalObjectUrl() {
  if (!localObjectUrl.value) return
  try {
    URL.revokeObjectURL(localObjectUrl.value)
  } catch {
    // 已失效的 URL 忽略
  }
  localObjectUrl.value = ''
}

function revokeRemoteObjectUrl() {
  if (!remoteObjectUrl.value) return
  try {
    URL.revokeObjectURL(remoteObjectUrl.value)
  } catch {
    // 已失效的 URL 忽略
  }
  remoteObjectUrl.value = ''
}

function clearRemoteSource() {
  revokeRemoteObjectUrl()
  remoteEpubData.value = null
  remoteError.value = ''
  remoteReady.value = false
}

/** 按扩展名准备查看器数据源：pdf/docx 取 blob 转 object URL，epub 取原始字节，文本由 TextViewer 自行拉预览 */
async function loadRemoteSource(path, seq) {
  const name = String(path || '').split(/[\\/]/).filter(Boolean).pop() || ''
  const idx = name.lastIndexOf('.')
  const ext = idx >= 0 ? name.slice(idx).toLowerCase() : ''
  if (ext !== '.pdf' && ext !== '.docx' && ext !== '.epub') {
    remoteReady.value = true
    return
  }
  try {
    if (ext === '.epub') {
      const blob = await fetchDocumentFileBlob(path)
      if (seq !== openSeq || localMode.value || relativePath.value !== path) return
      remoteEpubData.value = await blob.arrayBuffer()
    } else {
      const url = await fetchDocumentFileBlobUrl(path)
      if (seq !== openSeq || localMode.value || relativePath.value !== path) {
        URL.revokeObjectURL(url)
        return
      }
      remoteObjectUrl.value = url
    }
    remoteReady.value = true
  } catch (e) {
    if (seq !== openSeq || localMode.value || relativePath.value !== path) return
    remoteError.value = e?.message || '文档加载失败'
    remoteReady.value = true
  }
}

function revealLocal() {
  if (!relativePath.value) return
  revealFile(relativePath.value, localBaseDir.value)
}

// 对外入口：打开知识库文档；locator = { page?, anchorText? }（引用定位，优先于记忆位置）
function open(path, loc = null) {
  const reuseViewer =
    Boolean(viewerRef.value) && !localMode.value && loadedPath === path
  revokeLocalObjectUrl()
  if (!reuseViewer) clearRemoteSource()
  localMode.value = false
  localKind.value = ''
  localBaseDir.value = ''
  localPreviewData.value = null
  localSrcData.value = null
  relativePath.value = path
  viewerKey.value = path
  locator.value = loc || null
  mtime.value = ''
  lastPosition = null
  restorePending = !reuseViewer
  // 同步丢掉上一文档的 saver：新文档 mtime 异步返回前，旧 saver 会把新文档
  // 的位置写进旧文档的 localStorage 键
  saver = null
  clearSelection()
  toc.value = []
  tocTruncated.value = false
  tocQuery.value = ''
  activeId.value = ''
  activeInfo.value = null
  tocCollapsed.value = false
  posSuppressUntil = 0
  collapsed.value = false
  destroyOnClose.value = true
  visible.value = true
  const seq = ++openSeq
  if (!reuseViewer) loadRemoteSource(path, seq)
  mtimeWaiter = fetchMtime(path).then((m) => {
    if (seq !== openSeq) return m
    mtime.value = m
    saver = createPositionSaver(path, m)
    return m
  })
  // 同一文档已挂载（收起后从对话再点引用、或查看器开着又点了同书另一条引用）：
  // 组件 key 不变不会重新挂载，`ready` 不再触发，onReady 里的定位逻辑也就不会执行。
  // 这里显式补一次「引用定位」，否则页面停在原处、看起来就是跳错页。
  if (loc && reuseViewer) {
    const viewer = viewerRef.value
    nextTick(async () => {
      if (mtimeWaiter) await mtimeWaiter
      if (relativePath.value !== path || viewerRef.value !== viewer) return
      await applyLocatorOrMemory(viewer, path)
    })
  }
}

// 对外入口：打开桌面壳的本地文件（file = { path, name, kind, mtime, mime, data }）。
// 与知识库文档共用同一套目录 / 位置记忆 / 收起展开 / 全屏 / 划选提问。
function openLocal(file, baseDir = '') {
  if (!file) return
  const path = String(file.path || '')
  if (!path) return
  const kind = String(file.kind || '')
  const bytes = toBytes(file.data)
  revokeLocalObjectUrl()
  // 取消可能还在进行的知识库 mtime / blob 请求（seq 校验会让旧回调失效）
  openSeq += 1
  clearRemoteSource()
  localMode.value = true
  localKind.value = kind
  localBaseDir.value = dirName(path) || String(baseDir || '')
  localPreviewData.value = null
  localSrcData.value = null
  relativePath.value = path
  viewerKey.value = `local:${path}:${++localSeq}`
  locator.value = null
  mtime.value = String(file.mtime || '')
  lastPosition = null
  restorePending = true
  saver = createPositionSaver(path, mtime.value)
  mtimeWaiter = Promise.resolve(mtime.value)
  loadedPath = ''
  clearSelection()
  toc.value = []
  tocTruncated.value = false
  tocQuery.value = ''
  activeId.value = ''
  activeInfo.value = null
  tocCollapsed.value = false
  posSuppressUntil = 0
  collapsed.value = false
  destroyOnClose.value = true
  if (kind === 'markdown' || kind === 'text') {
    const content = decodeText(bytes)
    localPreviewData.value = {
      name: baseName.value,
      relative_path: path,
      suffix: suffix.value,
      kind,
      content,
      char_count: content.length,
      truncated: false,
    }
  } else if (kind === 'epub') {
    // EPUB 交给 epub.js 原始字节（blob URL 没有 .epub 后缀会被当成目录取文件）
    localSrcData.value = bytes
  } else if (kind === 'pdf' || kind === 'docx' || kind === 'image') {
    const type =
      file.mime ||
      (kind === 'pdf'
        ? 'application/pdf'
        : kind === 'docx'
          ? 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
          : 'application/octet-stream')
    localObjectUrl.value = URL.createObjectURL(new Blob([bytes], { type }))
  }
  visible.value = true
}

/** 收起：只隐藏抽屉，保留查看器实例与滚动位置（不销毁） */
function collapse() {
  if (!visible.value) return
  collapsed.value = true
  destroyOnClose.value = false
  visible.value = false
}

function expand() {
  if (!relativePath.value) return
  collapsed.value = false
  destroyOnClose.value = true
  visible.value = true
  // 展开瞬间快照位置：抽屉复排/观察器回调期间 lastPosition 可能被重新上报，
  // 若第二次校正再读它，会把用户从中途又往前带一页
  const pos = lastPosition ? { ...lastPosition } : null
  if (!pos) return
  nextTick(() => viewerRef.value?.applyPosition?.(pos))
  // 抽屉展开动画结束后再校正一次（隐藏期间 scrollTop 被浏览器重置）
  setTimeout(() => {
    if (!visible.value || collapsed.value) return
    viewerRef.value?.applyPosition?.(pos)
  }, 260)
}

async function onReady() {
  const path = relativePath.value
  const viewer = viewerRef.value
  if (!viewer) return
  if (mtimeWaiter) await mtimeWaiter
  // 异步加载期间用户可能已切换到另一本文档：旧查看器的 TOC/定位不能写进新文档
  if (path !== relativePath.value || viewerRef.value !== viewer) return
  try {
    // PDF 返回 { entries, truncated }（超长书签截断）；其余查看器仍是数组
    const result = await viewer.getToc?.()
    if (path !== relativePath.value || viewerRef.value !== viewer) return
    if (Array.isArray(result)) {
      toc.value = result
      tocTruncated.value = false
    } else {
      toc.value = result?.entries || []
      tocTruncated.value = Boolean(result?.truncated)
    }
  } catch {
    if (path !== relativePath.value || viewerRef.value !== viewer) return
    toc.value = []
    tocTruncated.value = false
  }
  // 目录侧栏渲染会挤窄主区（如 236px），内容随之整版重排——
  // 必须在侧栏生效后再做 rect 定位，否则定位目标按满宽布局计算、整体偏移
  await nextTick()
  if (path !== relativePath.value || viewerRef.value !== viewer) return
  loadedPath = path
  try {
    await applyLocatorOrMemory(viewer, path)
  } finally {
    if (path === relativePath.value && viewerRef.value === viewer) {
      restorePending = false
    }
  }
}

// 已挂载的查看器实例路径：用于判断 open() 是否走的「同一文档复用实例」分支
let loadedPath = ''

/**
 * 引用定位优先；没有定位目标或定位失败才回退阅读记忆。
 * 引用点击永远落在引用页——阅读记忆只服务「从知识库打开 / 悬浮书图标」这类
 * 无定位入口（此前同一引用再次打开会优先记忆位置，表现为“点引用却跳错页”）。
 */
async function applyLocatorOrMemory(viewer, path = relativePath.value) {
  if (!viewer) return false
  const remembered = loadPosition(path, mtime.value)
  const hasLocator = Boolean(locator.value)
  // 引用定位会在 applyLocator 内部同步 emit position（如 PDF 的 goToPage
  // 一进来就上报），抑制窗口必须在调用前打开——否则 saver 已经排队把
  // 引用页写进阅读记忆，等 applyLocator 返回再设抑制已经来不及
  if (hasLocator) posSuppressUntil = Date.now() + 1600
  let located = false
  if (hasLocator) {
    try {
      located = await viewer.applyLocator?.(locator.value)
    } catch {
      located = false
    }
    if (!located) posSuppressUntil = 0
  }
  if (!located && remembered) await viewer.applyPosition?.(remembered)
  return located
}

let posSuppressUntil = 0

function onError(message) {
  // 各查看器内部已展示错误，这里仅保留钩子便于日后上报
  void message
}

function onPosition(pos) {
  if (pos) lastPosition = pos
  if (restorePending) return
  if (Date.now() < posSuppressUntil) return
  saver?.push(pos)
}

// 收起展开时浏览器会重置隐藏元素的 scrollTop：记住最后一次位置，展开后回放
let lastPosition = null

function onActiveChange(payload) {
  if (typeof payload === 'string') activeId.value = payload
  else activeInfo.value = payload || null
}

function hrefKey(href) {
  // EPUB 的 href 可能带 #锚点、重复扩展名（Volume01.xhtml.xhtml）或层级差异，
  // 按归一化后的文件名比较
  return epubHrefKey(href)
}

function isActive(entry) {
  if (entry.id) return entry.id === activeId.value
  if (entry.href && activeInfo.value?.href) {
    // EPUB 的 href 可能带 #锚点、目录与 spine 的相对路径层级也可能不同，按文件名比较
    return hrefKey(entry.href) === hrefKey(activeInfo.value.href)
  }
  if (entry.page && activeInfo.value?.page) return entry.page === activeInfo.value.page
  return false
}

// 当前章节/页码变化时，把高亮目录项滚进可视区（长目录不手动找）
watch([activeId, activeInfo], async () => {
  await nextTick()
  const el = tocListEl.value?.querySelector('.dv-toc-item.active')
  el?.scrollIntoView({ block: 'nearest' })
})

function toggleWide() {
  wide.value = !wide.value
  try {
    localStorage.setItem(WIDE_KEY, wide.value ? '1' : '0')
  } catch {
    // 存储不可用只影响下次默认宽度
  }
}

function onKeydown(event) {
  if (!visible.value) return
  const target = event.target
  const tag = String(target?.tagName || '').toLowerCase()
  if (['input', 'textarea', 'select'].includes(tag) || target?.isContentEditable) return
  if (event.key === 'Escape') {
    // Esc：先取消划选，再收起（保留了「关闭」入口给右上角 X）
    if (selection.value.text) {
      clearSelection()
    } else {
      collapse()
    }
    event.preventDefault()
    return
  }
  if (event.key === 'ArrowLeft') {
    viewerRef.value?.prev?.()
    event.preventDefault()
  } else if (event.key === 'ArrowRight') {
    viewerRef.value?.next?.()
    event.preventDefault()
  }
}

/** 点遮罩 = 收起（不是关闭）；真正关闭只走右上角 X 或 close() */
function onMaskClick(event) {
  if (!visible.value) return
  if (event.target?.classList?.contains('doc-viewer-mask')) collapse()
}

function jumpTo(entry) {
  viewerRef.value?.jumpTo?.(entry)
}

function onClosed() {
  saver?.flush()
  clearSelection()
  if (!collapsed.value) {
    lastPosition = null
    revokeLocalObjectUrl()
    clearRemoteSource()
    if (localMode.value) {
      localPreviewData.value = null
      localSrcData.value = null
    }
  }
}

function close() {
  collapsed.value = false
  destroyOnClose.value = true
  visible.value = false
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  document.addEventListener('click', onMaskClick)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  document.removeEventListener('click', onMaskClick)
  revokeLocalObjectUrl()
  clearRemoteSource()
})

defineExpose({ open, openLocal, close, collapse, expand })
</script>

<style scoped>
.dv-header {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding-right: 32px;
}

.dv-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--font-lg);
  font-weight: 600;
  color: var(--text-1);
}

.dv-header-flex {
  flex: 1;
}

.dv-wide-btn {
  flex: none;
}

.dv-reveal-btn {
  flex: none;
}

/* 收起后的右侧悬浮书图标：贴着窗口右缘，点击重新展开阅读器 */
.dv-float-open {
  position: fixed;
  right: 0;
  top: 42%;
  transform: translateY(-50%);
  z-index: 2000;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 64px;
  padding: 0;
  border: 1px solid var(--border);
  border-right: none;
  border-radius: var(--radius-md) 0 0 var(--radius-md);
  background: var(--bg-card);
  color: var(--text-2);
  box-shadow: var(--shadow-soft);
  cursor: pointer;
  transition: color 0.15s, background 0.15s, width 0.15s;
}

.dv-float-open:hover {
  color: var(--primary-text);
  background: var(--bg-hover);
  width: 36px;
}

.dv-layout {
  display: flex;
  height: 100%;
  min-height: 0;
}

.dv-toc {
  width: 236px;
  flex: none;
  border-right: 1px solid var(--border);
  background: var(--bg-panel);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.dv-toc-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  font-size: var(--font-sm);
  font-weight: 600;
  color: var(--text-1);
  border-bottom: 1px solid var(--border);
  flex: none;
}

.dv-toc-toggle,
.dv-toc-expand {
  cursor: pointer;
  color: var(--text-3);
}

.dv-toc-toggle:hover,
.dv-toc-expand:hover {
  color: var(--primary-text);
}

.dv-toc-list {
  flex: 1;
  overflow-y: auto;
  padding: 8px 0 24px;
}

.dv-toc-filter {
  padding: 8px 10px 6px;
  border-bottom: 1px solid var(--border);
  flex: none;
}

.dv-toc-empty {
  padding: 12px;
  font-size: var(--font-xs);
  color: var(--text-3);
  text-align: center;
}

.dv-toc-note {
  padding: 10px 12px 14px;
  font-size: var(--font-2xs);
  color: var(--text-3);
  text-align: center;
  border-top: 1px dashed var(--border);
  margin-top: 6px;
}

.dv-toc-item {
  padding: 6px 10px;
  padding-right: 8px;
  font-size: var(--font-sm);
  line-height: 1.5;
  color: var(--text-2);
  cursor: pointer;
  white-space: nowrap;
  overflow: hidden;
  border-left: 2px solid transparent;
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.dv-toc-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.dv-toc-page {
  margin-left: auto;
  flex: none;
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.dv-toc-item:hover {
  color: var(--primary-text);
  background: var(--bg-hover);
}

.dv-toc-item.active {
  color: var(--primary-text);
  border-left-color: var(--primary);
  background: var(--primary-soft, rgba(22, 119, 255, 0.08));
}

.dv-main {
  flex: 1;
  min-width: 0;
  position: relative;
  background: var(--bg-chat);
}

html.dark .dv-main {
  background: var(--bg-chat);
}

.dv-toc-expand {
  position: absolute;
  left: 12px;
  top: 12px;
  z-index: 5;
  padding: 5px;
  border-radius: var(--radius-sm);
  color: var(--text-2);
  background: var(--bg-card);
  border: 1px solid var(--border);
  box-shadow: var(--shadow-soft, 0 2px 10px rgba(31, 35, 41, 0.05));
}

.dv-selection-bar {
  position: absolute;
  right: 16px;
  top: 12px;
  z-index: 6;
  display: flex;
  align-items: center;
  gap: 8px;
  max-width: min(680px, calc(100% - 32px));
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-card);
  border: 1px solid var(--border);
  box-shadow: var(--shadow-soft, 0 2px 10px rgba(31, 35, 41, 0.05));
}

.dv-selection-preview {
  max-width: 280px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--font-xs);
  color: var(--text-3);
}

.dv-selection-close {
  flex-shrink: 0;
  cursor: pointer;
  color: var(--text-3);
}

.dv-selection-close:hover {
  color: var(--danger-text);
}
</style>

<style>
/* 抽屉（teleport 到 body，scoped 够不着）：滚动交给各查看器自己管理 */
.doc-viewer-drawer .el-drawer__body {
  padding: 0;
  overflow: hidden;
}

/* 引用定位覆盖层（textSearch.js highlightTextRange 动态创建）：
   在命中的引用片段上画逐行高亮框，脉冲两次后淡出，提示用户看哪里 */
.cite-focus-layer {
  position: absolute;
  inset: 0;
  z-index: 4;
  pointer-events: none;
  transition: opacity 0.45s ease;
}

.cite-focus-layer.cite-focus-out {
  opacity: 0;
}

.cite-focus-box {
  position: absolute;
  border-radius: 3px;
  background-color: rgba(255, 205, 64, 0.36);
  box-shadow:
    0 0 0 2px rgba(255, 179, 0, 0.8),
    0 0 12px rgba(255, 193, 7, 0.35);
  animation: cite-focus-pulse 0.9s ease-in-out 2;
}

@keyframes cite-focus-pulse {
  0%,
  100% {
    background-color: rgba(255, 205, 64, 0.34);
    box-shadow:
      0 0 0 2px rgba(255, 179, 0, 0.7),
      0 0 10px rgba(255, 193, 7, 0.3);
  }
  50% {
    background-color: rgba(255, 205, 64, 0.6);
    box-shadow:
      0 0 0 3px rgba(255, 153, 0, 0.95),
      0 0 20px rgba(255, 193, 7, 0.6);
  }
}
</style>

