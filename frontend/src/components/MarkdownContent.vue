<template>
  <div
    v-if="plain"
    class="markdown-body plain-stream"
    v-text="content"
  ></div>
  <div
    v-else
    class="markdown-body"
    v-html="rendered"
    @click="onBodyClick"
    @keydown.enter="onBodyKeydown"
    @mouseover="onBodyMouseOver"
    @mouseout="onBodyMouseOut"
    @contextmenu="onBodyContextMenu"
  ></div>
  <!-- 来源角标 [n] 悬浮预览（C2）：fixed 定位挂到 body；鼠标可移入框内，
       框内「查看原文」直接打开阅读器，点角标本身仍由父组件定位来源列表 -->
  <Teleport to="body">
    <div
      v-if="citePreview"
      class="cite-preview"
      :style="citePreview.style"
      role="tooltip"
      @mouseenter="cancelCiteHide"
      @mouseleave="scheduleCiteHide"
    >
      <div class="cite-preview-head">
        <span v-if="citePreview.index != null" class="cite-preview-no">[{{ citePreview.index }}]</span>
        <span class="cite-preview-kind">{{ citePreview.kindLabel }}</span>
        <span class="cite-preview-title">{{ citePreview.title }}</span>
      </div>
      <div v-if="citePreview.pageText" class="cite-preview-page">{{ citePreview.pageText }}</div>
      <div v-if="citePreview.snippet" class="cite-preview-snippet">{{ citePreview.snippet }}</div>
      <div v-if="citePreview.url" class="cite-preview-url">{{ citePreview.url }}</div>
      <div class="cite-preview-foot">
        <a
          v-if="citePreview.kind === 'web' && citePreview.url"
          class="cite-preview-open"
          :href="citePreview.url"
          target="_blank"
          rel="noopener noreferrer"
          @click="onPreviewLinkClick"
        >
          查看原文 ↗
        </a>
        <button
          v-else
          type="button"
          class="cite-preview-open"
          @click="openCiteSource"
        >
          查看原文
        </button>
        <span class="cite-preview-hint">点击编号 [{{ citePreview.index ?? 'n' }}] 定位来源列表</span>
      </div>
    </div>
  </Teleport>
</template>

<script setup>
import { onBeforeUnmount, onMounted, shallowRef, watch } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { executeTool } from '../api'
import { prepareMarkdownSource } from '../utils/citations'
import {
  baseName,
  copyText,
  joinDisplayPath,
  openContextMenu,
} from '../utils/contextMenu.js'
import { buildCitationPreview, findCitationSource } from '../utils/citationPreview.js'
import {
  fileKind,
  isLocalFileHref,
  isPreviewable,
  normalizeFileHref,
  splitPlainFilePaths,
} from '../utils/fileLinks'
import { desktopAvailable, openFile, revealFile } from '../composables/useDesktopFiles'
import { runAssistantCommand, terminalSupported } from '../composables/useTerminal'
import { highlightCodeHtml, normalizeLanguage } from '../utils/codeHighlight.js'

const props = defineProps({
  content: { type: String, default: '' },
  plain: { type: Boolean, default: false },
  // 会话工作区（绝对路径）；为空时主进程回退到 projectRoot。
  baseDir: { type: String, default: '' },
  // 本轮来源列表：引用角标 [n] 悬浮时显示来源标题/页码/片段；框内「查看原文」发 open-source 由父组件打开阅读器
  sources: { type: Array, default: () => [] },
})
const emit = defineEmits(['open-source'])

marked.setOptions({ gfm: true, breaks: true })

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

// 自定义代码块渲染：直接生成"语言标签 + 复制 + 在终端执行（仅 shell 类语言）"的悬浮头部，
// 由 marked renderer 产出，避免 v-html 整体替换导致 DOM 注入丢失。
// 非 shell 代码块（python 示例/JSON/SQL 等）不显示执行按钮——它们不是
// 可直接执行的命令，点了只会让 bash 报错。
const SHELL_LANGS = new Set([
  'bash', 'sh', 'shell', 'zsh', 'cmd', 'bat', 'powershell', 'ps1',
  'console', 'terminal',
])
const FILE_REF_TITLE = '点击预览；Alt+点击在文件夹中显示'

function fileRefAttrs(path) {
  return (
    `data-file-path="${escapeHtml(path)}" ` +
    `data-file-kind="${escapeHtml(fileKind(path))}" ` +
    `title="${FILE_REF_TITLE}"`
  )
}

const codeRenderer = new marked.Renderer()
codeRenderer.code = (token) => {
  const info = String(token.lang || 'text').trim() || 'text'
  const lang = info.split(/\s+/)[0] || 'text'
  const language = normalizeLanguage(info)
  const text = token.text || ''
  const runBtn =
    SHELL_LANGS.has(lang.toLowerCase()) || SHELL_LANGS.has(language)
      ? '<button type="button" class="code-btn exec" data-code-run>在终端执行</button>'
      : ''
  return (
    '<div class="code-block">' +
    '<div class="code-head">' +
    `<span class="code-lang">${escapeHtml(lang)}</span>` +
    '<button type="button" class="code-btn" data-code-copy>复制</button>' +
    runBtn +
    '</div>' +
    `<pre><code class="language-${escapeHtml(lang)}">${highlightCodeHtml(text, language)}</code></pre>` +
    '</div>'
  )
}

// 行内代码中的本地文件路径：只加 data 属性，不改变复制语义。
codeRenderer.codespan = function (token) {
  const text = (token && token.text) || ''
  if (isLocalFileHref(text)) {
    const path = normalizeFileHref(text)
    return (
      `<code class="file-ref" ${fileRefAttrs(path)} role="button" tabindex="0">` +
      `${escapeHtml(text)}</code>`
    )
  }
  return `<code>${escapeHtml(text)}</code>`
}

// Markdown 链接：本地文件走文件引用，其余保持普通外链（DOMPurify 后续加 _blank）。
codeRenderer.link = function (token) {
  const href = (token && token.href) || ''
  const text = this.parser
    ? this.parser.parseInline(token.tokens || [])
    : escapeHtml((token && token.text) || href)
  if (isLocalFileHref(href)) {
    const path = normalizeFileHref(href)
    return `<a href="#" class="file-ref" ${fileRefAttrs(path)}>${text}</a>`
  }
  const title = token.title ? ` title="${escapeHtml(token.title)}"` : ''
  return `<a href="${escapeHtml(href)}"${title}>${text}</a>`
}

// 外部链接新窗口打开；文件引用不跳转，由事件委托处理。
DOMPurify.addHook('afterSanitizeAttributes', (node) => {
  if (node.tagName === 'A') {
    if (node.hasAttribute('data-file-path')) {
      node.removeAttribute('target')
      node.removeAttribute('rel')
      return
    }
    node.setAttribute('target', '_blank')
    node.setAttribute('rel', 'noopener noreferrer')
  }
})

const rendered = shallowRef('')
let renderTimer = null
let lastRender = 0

// 纯文本里的文件路径：在 DOMPurify 之后用 DOM 包装，避免拼接 HTML。
function linkifyPlainPaths(html) {
  if (!desktopAvailable()) return html
  const root = document.createElement('div')
  root.innerHTML = html
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const parent = node.parentElement
      if (!parent || parent.closest('a,code,pre,sup,script,style')) {
        return NodeFilter.FILTER_REJECT
      }
      return NodeFilter.FILTER_ACCEPT
    },
  })
  const nodes = []
  while (walker.nextNode()) nodes.push(walker.currentNode)
  for (const node of nodes) {
    const pieces = splitPlainFilePaths(node.nodeValue || '')
    if (!pieces.some((piece) => piece.path)) continue
    const fragment = document.createDocumentFragment()
    for (const piece of pieces) {
      if (piece.path) {
        const link = document.createElement('a')
        link.href = '#'
        link.className = 'file-ref'
        link.dataset.filePath = piece.path
        link.dataset.fileKind = fileKind(piece.path)
        link.title = FILE_REF_TITLE
        link.textContent = piece.path
        fragment.appendChild(link)
      } else {
        fragment.appendChild(document.createTextNode(piece.text))
      }
    }
    node.parentNode?.replaceChild(fragment, node)
  }
  return root.innerHTML
}

function renderNow() {
  // 引用角标 + 单波浪号转义（都在 Markdown 解析前完成，代码段不动）
  const withCites = prepareMarkdownSource(props.content)
  const raw = marked.parse(withCites, { renderer: codeRenderer })
  const sanitized = DOMPurify.sanitize(raw, { USE_PROFILES: { html: true } })
  rendered.value = linkifyPlainPaths(sanitized)
}

function activateFile(el, event) {
  const path = el.getAttribute('data-file-path') || ''
  if (!path) return
  const selection = window.getSelection()
  if (selection && selection.toString().trim()) return
  if (!desktopAvailable()) {
    ElMessage.info('本地文件链接仅桌面客户端支持')
    return
  }
  const kind = el.getAttribute('data-file-kind') || fileKind(path)
  if (event.altKey) {
    revealFile(path, props.baseDir)
    return
  }
  if (isPreviewable(kind)) {
    openFile(path, props.baseDir)
  } else {
    revealFile(path, props.baseDir)
  }
}

// 正文文件引用右键菜单：复制文件名/路径、预览打开、在文件夹中显示
function onBodyContextMenu(event) {
  const fileEl = event.target?.closest?.('[data-file-path]')
  if (!fileEl) return
  event.preventDefault()
  const path = fileEl.getAttribute('data-file-path') || ''
  if (!path) return
  const baseDir = String(props.baseDir || '').trim()
  const fileName = baseName(path) || path
  const items = [
    { label: '复制文件名', action: () => copyText(fileName, '已复制文件名') },
    { label: '复制路径', action: () => copyText(joinDisplayPath(baseDir, path), '已复制路径') },
  ]
  if (desktopAvailable()) {
    const kind = fileKind(path)
    items.push(
      { divider: true },
      {
        label: isPreviewable(kind) ? '打开 / 预览' : '在文件夹中显示',
        action: () => {
          if (isPreviewable(kind)) openFile(path, baseDir)
          else revealFile(path, baseDir)
        },
      },
      { label: '在资源管理器中显示', action: () => revealFile(path, baseDir) },
    )
  }
  openContextMenu(event, items, { title: fileName })
}

// 代码块纯文本：只取每行代码内容（行号是伪元素，不混入复制/执行内容）
function codeBlockText(block) {
  if (!block) return ''
  const lineEls = block.querySelectorAll('.code-line-text')
  if (lineEls.length) {
    return Array.from(lineEls, (el) => el.textContent || '').join('\n')
  }
  return block.querySelector('code')?.textContent || ''
}

// 事件委托：文件引用 / 复制 / 在终端执行（v-html 内容无法直接绑定 Vue 事件）
async function onBodyClick(event) {
  const fileEl = event.target.closest?.('[data-file-path]')
  if (fileEl) {
    event.preventDefault()
    activateFile(fileEl, event)
    return
  }
  const copyBtn = event.target.closest('[data-code-copy]')
  const runBtn = event.target.closest('[data-code-run]')
  if (copyBtn) {
    const block = copyBtn.closest('.code-block')
    const text = codeBlockText(block)
    try {
      await navigator.clipboard.writeText(text)
      copyBtn.textContent = '已复制'
      setTimeout(() => (copyBtn.textContent = '复制'), 1200)
    } catch {
      ElMessage.error('复制失败')
    }
  } else if (runBtn) {
    const block = runBtn.closest('.code-block')
    const text = codeBlockText(block)
    if (terminalSupported()) {
      const cwd = props.baseDir || ''
      try {
        await ElMessageBox.confirm(
          `将在桌面本地终端执行以下命令${cwd ? `（工作目录：${cwd}）` : ''}：\n\n${text.slice(0, 500)}`,
          '在终端执行',
          { type: 'warning', confirmButtonText: '运行', cancelButtonText: '取消' },
        )
      } catch {
        return
      }
      const result = await runAssistantCommand(text, { cwd })
      if (!result.ok) ElMessage.error(result.error || '终端启动失败')
      return
    }
    try {
      await ElMessageBox.confirm(
        `将在受控终端执行以下命令（需在设置中开启受控执行并配置白名单）：\n\n${text.slice(0, 500)}`,
        '终端执行确认',
        { type: 'warning', confirmButtonText: '执行', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
    try {
      const result = await executeTool({ type: 'command', command: text })
      if (result.error) {
        ElMessage.error(result.summary || result.error)
      } else {
        ElMessageBox.alert(
          result.output || '（无输出）',
          `执行结果（exit=${result.exit_code ?? '-'}）`,
          { confirmButtonText: '知道了' },
        )
      }
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '执行失败')
    }
  }
}

// 行内代码文件引用用 tabindex 支持键盘；普通链接交给原生 Enter→click。
function onBodyKeydown(event) {
  if (event.key !== 'Enter') return
  const fileEl = event.target.closest?.('[data-file-path]')
  if (!fileEl || fileEl.tagName === 'A') return
  event.preventDefault()
  activateFile(fileEl, event)
}

// ---- 来源角标 [n] 悬浮预览（C2） ----
// 预览框可交互：鼠标离开角标后延迟隐藏，移入框内时取消隐藏；框内「查看原文」直接打开阅读器。
const citePreview = shallowRef(null)
let citeAnchorEl = null
let citeShowTimer = null
let citeHideTimer = null

function cancelCiteShow() {
  if (citeShowTimer) {
    clearTimeout(citeShowTimer)
    citeShowTimer = null
  }
}

function cancelCiteHide() {
  if (citeHideTimer) {
    clearTimeout(citeHideTimer)
    citeHideTimer = null
  }
}

function hideCitePreview() {
  cancelCiteShow()
  cancelCiteHide()
  citeAnchorEl = null
  citePreview.value = null
}

// 留出从角标移到预览框（中间有 8px 间隙）的时间；框内 mouseenter 会取消
function scheduleCiteHide() {
  cancelCiteHide()
  citeHideTimer = setTimeout(() => {
    citeHideTimer = null
    citeAnchorEl = null
    citePreview.value = null
  }, 180)
}

function openCiteSource() {
  const source = citePreview.value?.source
  if (!source) return
  hideCitePreview()
  emit('open-source', source)
}

function onPreviewLinkClick() {
  // 等浏览器处理完 target=_blank 默认跳转后再收起预览
  setTimeout(hideCitePreview, 0)
}

function onBodyMouseOver(event) {
  const citeEl = event.target?.closest?.('[data-cite]')
  if (!citeEl) return
  const no = Number(citeEl.dataset?.cite)
  const source = findCitationSource(props.sources || [], no)
  const preview = buildCitationPreview(source, no)
  if (!preview) return
  cancelCiteHide()
  // 已为该角标展示中（从预览框移回角标）：保持现状，不重排不闪烁
  if (citePreview.value && citeAnchorEl === citeEl) return
  // 从别的角标切过来：先收起旧预览，避免悬停新角标时旧框仍停留
  if (citePreview.value && citeAnchorEl !== citeEl) {
    citeAnchorEl = null
    citePreview.value = null
  }
  cancelCiteShow()
  citeShowTimer = setTimeout(() => {
    citeShowTimer = null
    const rect = citeEl.getBoundingClientRect()
    const width = Math.min(320, Math.max(200, window.innerWidth - 16))
    const left = Math.max(8, Math.min(rect.left - 8, window.innerWidth - width - 8))
    const style = { width: `${width}px`, left: `${left}px` }
    if (rect.bottom + 240 > window.innerHeight) {
      style.bottom = `${Math.max(8, window.innerHeight - rect.top + 8)}px`
    } else {
      style.top = `${rect.bottom + 8}px`
    }
    citeAnchorEl = citeEl
    citePreview.value = { ...preview, source, style }
  }, 180)
}

function onBodyMouseOut(event) {
  const citeEl = event.target?.closest?.('[data-cite]')
  if (!citeEl) return
  if (event.relatedTarget && citeEl.contains(event.relatedTarget)) return
  // 正在悬停的预览框属于别的角标时直接收起；否则延迟，允许鼠标移入框内
  if (citeAnchorEl && citeAnchorEl !== citeEl) {
    hideCitePreview()
    return
  }
  scheduleCiteHide()
}

onMounted(() => {
  window.addEventListener('scroll', hideCitePreview, true)
})

// 流式输出时内容高频变化：用 60ms 节流渲染（至少每 60ms 出一次画面），
// 既避免每帧全量解析 Markdown 导致卡顿，也不会被"打字机连续更新"饿死
// （尾部防抖在连续更新时会被不断推迟，导致内容整段跳出来）。
watch(
  () => props.content,
  () => {
    hideCitePreview()
    if (props.plain) return
    const now = Date.now()
    const wait = 60 - (now - lastRender)
    if (wait <= 0) {
      if (renderTimer) {
        clearTimeout(renderTimer)
        renderTimer = null
      }
      renderNow()
      lastRender = Date.now()
    } else if (!renderTimer) {
      renderTimer = setTimeout(() => {
        renderTimer = null
        renderNow()
        lastRender = Date.now()
      }, wait)
    }
  },
  { immediate: true },
)

// 流式结束（plain=false）时内容可能没再变化，必须主动渲染一次，
// 否则正文会一直停留在空白（v-html 的 rendered 从未生成）
watch(
  () => props.plain,
  (plain) => {
    if (!plain) renderNow()
  },
)

onBeforeUnmount(() => {
  clearTimeout(renderTimer)
  cancelCiteShow()
  cancelCiteHide()
  window.removeEventListener('scroll', hideCitePreview, true)
})
</script>

<style>
.markdown-body {
  font-size: var(--font-base);
  line-height: 1.75;
  color: var(--text-1);
  word-break: break-word;
  min-width: 0;
  max-width: 100%;
}

/* 流式期间的轻量渲染：纯文本 + 保真换行，避免逐帧重解析 Markdown 导致闪烁/跳动 */
.markdown-body.plain-stream {
  white-space: pre-wrap;
  word-break: break-word;
  /* 与 markdown-body 完全一致，避免切换瞬间行高/字号变化造成跳动 */
  font-size: var(--font-base);
  line-height: 1.75;
}

.markdown-body > :first-child {
  margin-top: 0;
}

.markdown-body > :last-child {
  margin-bottom: 0;
}

.markdown-body h1,
.markdown-body h2,
.markdown-body h3,
.markdown-body h4 {
  margin: 18px 0 10px;
  font-weight: 600;
  line-height: 1.4;
}

.markdown-body h1 { font-size: var(--font-xl); }
.markdown-body h2 { font-size: var(--font-lg); }
.markdown-body h3 { font-size: var(--font-base); }

.markdown-body p {
  margin: 8px 0;
}

.markdown-body ul,
.markdown-body ol {
  padding-left: 1.6em;
  margin: 8px 0;
}

.markdown-body li {
  margin: 4px 0;
}

.markdown-body code {
  padding: 2px 6px;
  border-radius: var(--radius-xs);
  font-size: var(--font-sm);
  font-family: var(--font-mono);
  background: var(--bg-hover);
  color: #c7254e;
}

.code-block {
  position: relative;
  margin: 12px 0;
  border-radius: var(--radius-md);
  border: 1px solid var(--code-border);
  overflow: hidden;
  background: var(--code-bg);
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.18);
}

.code-head {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  z-index: 2;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  background: var(--code-head);
  border-bottom: 1px solid var(--code-border);
}

.code-lang {
  flex: 1;
  font-size: var(--font-2xs);
  color: var(--code-muted);
  text-transform: uppercase;
  letter-spacing: 0.4px;
}

.code-btn {
  border: 1px solid var(--code-border);
  background: transparent;
  color: var(--code-fg);
  font-size: var(--font-xs);
  padding: 2px 10px;
  border-radius: var(--radius-sm);
  cursor: pointer;
  transition: background-color 0.2s, color 0.2s, border-color 0.2s;
}

.code-btn:hover {
  background: color-mix(in srgb, var(--code-fg) 10%, transparent);
  color: var(--code-fg);
}

.code-btn.exec {
  color: var(--code-attr);
}

.code-btn.exec:hover {
  background: color-mix(in srgb, var(--code-attr) 16%, transparent);
  color: var(--code-attr);
}

.code-block pre {
  margin: 0;
  padding: 34px 0 10px;
  overflow: auto;
  background: transparent;
  color: var(--code-fg);
  border-radius: 0;
}

.code-block pre code {
  display: block;
  padding: 0;
  background: transparent;
  color: inherit;
  font-family: var(--font-mono);
  font-size: var(--font-sm);
  line-height: 1.6;
  tab-size: 2;
}

.code-line {
  display: flex;
  align-items: flex-start;
  width: max-content;
  min-width: 100%;
  min-height: 1.6em;
}

.code-line:hover {
  background: color-mix(in srgb, var(--code-fg) 6%, transparent);
}

.code-line::before {
  content: attr(data-line);
  flex: none;
  width: 44px;
  padding: 0 12px 0 8px;
  text-align: right;
  color: var(--code-gutter);
  font-variant-numeric: tabular-nums;
  pointer-events: none;
}

.code-line-text {
  flex: 1;
  min-width: 0;
  padding-right: 16px;
  white-space: pre;
}

.code-block .hl-kw { color: var(--code-kw); }
.code-block .hl-key { color: var(--code-key); }
.code-block .hl-str { color: var(--code-str); }
.code-block .hl-num { color: var(--code-num); }
.code-block .hl-com { color: var(--code-com); font-style: italic; }
.code-block .hl-fn { color: var(--code-fn); }
.code-block .hl-tag { color: var(--code-tag); }
.code-block .hl-attr { color: var(--code-attr); }
.code-block .hl-lit { color: var(--code-lit); }

.markdown-body blockquote {
  margin: 10px 0;
  padding: 8px 14px;
  border-left: 3px solid var(--primary);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
  background: var(--bg-card-2);
  color: var(--text-2);
}

.markdown-body table {
  /* 不要用 display:block 做横向滚动：那会破坏表格列宽算法，导致
     序号列和正文列被平均分配、长文本被裁切。表格保持 table 布局，
     由外层 markdown-body 承担横向溢出。 */
  display: table;
  width: 100%;
  max-width: 100%;
  table-layout: auto;
  border-collapse: collapse;
  margin: 12px 0;
  font-size: var(--font-sm);
}

.markdown-body th,
.markdown-body td {
  padding: 8px 12px;
  border: 1px solid var(--border-strong);
  text-align: left;
  vertical-align: top;
  white-space: normal;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.markdown-body th {
  /* 表头不折行：允许 everywhere 断词时表头会塌到单字宽（「序号」竖排） */
  white-space: nowrap;
  background: var(--bg-hover);
  font-weight: 600;
}

.markdown-body tbody tr:nth-child(even) {
  background: var(--bg-hover);
}

.markdown-body {
  overflow-x: auto;
}

.markdown-body a {
  color: var(--primary-text);
  text-decoration: none;
}

.markdown-body a:hover {
  text-decoration: underline;
}

/* 本地文件引用：正文链接/行内代码都可点击，Alt+点击在资源管理器中选中 */
.markdown-body .file-ref {
  color: var(--primary-text);
  text-decoration: underline dotted;
  text-underline-offset: 2px;
  cursor: pointer;
}

.markdown-body .file-ref:hover {
  background: var(--bg-hover);
}

.markdown-body code.file-ref {
  color: var(--primary-text);
  background: var(--bg-hover);
}

.markdown-body .file-ref:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 1px;
}

.markdown-body hr {
  border: none;
  border-top: 1px solid var(--border-strong);
  margin: 16px 0;
}

.markdown-body img {
  max-width: 100%;
  border-radius: var(--radius-sm);
}

.markdown-body strong {
  font-weight: 600;
}

.markdown-body sup.cite {
  display: inline-block;
  margin: 0 2px;
  padding: 0 4px;
  border-radius: var(--radius-xs);
  background: var(--bg-active);
  color: var(--primary-text);
  font-size: var(--font-2xs);
  line-height: 1.4;
  cursor: pointer;
  user-select: none;
}

.markdown-body sup.cite:hover {
  background: var(--primary);
  color: var(--text-on-brand);
}
/* 阅读排版（书斋暖读启用）：正文行高更松，标题宋体系 */
html[data-style='salon'] .markdown-body {
  font-size: var(--font-md);
  line-height: 1.9;
}

.markdown-body h1,
.markdown-body h2,
.markdown-body h3,
.markdown-body h4 {
  font-family: var(--font-display);
}

/* 来源角标 [n] 悬浮预览（C2）：fixed 挂 body，可移入框内操作按钮 */
.cite-preview {
  position: fixed;
  z-index: 2200;
  padding: 10px 12px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--bg-panel);
  box-shadow: var(--shadow-pop);
  color: var(--text-1);
  font-size: var(--font-xs);
  line-height: 1.6;
  pointer-events: auto;
}

.cite-preview-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 4px;
}

.cite-preview-no {
  font-weight: 700;
  color: var(--primary-text);
}

.cite-preview-kind {
  flex-shrink: 0;
  padding: 0 5px;
  border-radius: var(--radius-xs);
  background: var(--primary-soft);
  color: var(--primary-text);
  font-size: var(--font-2xs);
}

.cite-preview-title {
  font-weight: 600;
  color: var(--text-1);
}

.cite-preview-page {
  margin-bottom: 2px;
  color: var(--text-2);
}

.cite-preview-snippet {
  color: var(--text-2);
  word-break: break-word;
}

.cite-preview-url {
  margin-top: 2px;
  color: var(--text-3);
  font-size: var(--font-2xs);
  word-break: break-all;
}

.cite-preview-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 8px;
  padding-top: 6px;
  border-top: 1px dashed var(--border);
}

.cite-preview-open {
  flex-shrink: 0;
  padding: 3px 10px;
  border: 1px solid var(--primary);
  border-radius: var(--radius-sm);
  background: var(--primary);
  color: var(--text-on-brand);
  font-size: var(--font-xs);
  line-height: 1.5;
  cursor: pointer;
  text-decoration: none;
  transition: opacity 0.15s;
}

.cite-preview-open:hover {
  opacity: 0.86;
  text-decoration: none;
}

.cite-preview-open:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 1px;
}

.cite-preview-hint {
  color: var(--text-3);
  font-size: var(--font-2xs);
  text-align: right;
}
</style>
