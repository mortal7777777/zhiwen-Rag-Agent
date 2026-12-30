<template>
  <div class="sources">
    <button
      type="button"
      class="sources-head"
      :aria-expanded="open ? 'true' : 'false'"
      @click="emit('update:open', !open)"
    >
      <el-icon :size="13"><Link /></el-icon>
      引用来源（{{ sources.length }}）
      <el-icon :size="12" class="arrow" :class="{ open }">
        <ArrowDown />
      </el-icon>
    </button>
    <div v-if="open" class="sources-body">
      <div
        v-for="(src, i) in sources"
        :key="i"
        class="source-item"
        @contextmenu.prevent.stop="openSourceMenu($event, src)"
      >
        <template v-if="src.type === 'web'">
          <div class="source-meta">
            <span class="source-no">{{ src.index || i + 1 }}</span>
            <span class="source-tag web">联网</span>
            <span
              v-if="src.credibility"
              :class="['source-cred', src.credibility]"
              :title="src.credibility_reason || ''"
            >
              {{ credLabel(src.credibility) }}
            </span>
            <span v-if="src.domain" class="source-domain">{{ src.domain }}</span>
            <span v-if="src.published_at || src.freshness" class="source-date">
              {{ src.published_at || src.freshness }}
            </span>
            <span v-if="src.corroborated" class="source-tag corroborated">多源印证</span>
            <span v-else-if="src.verification_note" class="source-note">
              {{ src.verification_note }}
            </span>
            <span class="source-title">{{ src.title || src.url }}</span>
          </div>
          <template v-if="isFoldedWeb(src) && src.content">
            <button type="button" class="source-expand" @click.stop="toggleFolded(i)">
              {{ foldedOpen.has(i) ? '收起摘要' : '展开摘要（低/未知可信度默认折叠）' }}
            </button>
            <div v-if="foldedOpen.has(i)" class="source-content">{{ src.content }}</div>
          </template>
          <div v-else class="source-content">{{ src.content }}</div>
          <a
            v-if="src.url"
            :href="src.url"
            target="_blank"
            rel="noopener noreferrer"
            class="source-link"
            @click.stop
          >
            打开链接 ↗
          </a>
        </template>
        <template v-else>
          <div class="source-meta">
            <span class="source-no">{{ src.index || i + 1 }}</span>
            <span class="source-tag">知识库</span>
            <span v-if="src.score" class="source-score">相关度 {{ src.score }}</span>
            <span v-if="src.source" class="source-name">{{ src.source }}</span>
            <span v-if="src.pages?.length > 1">｜第 {{ src.pages[0] }}–{{ src.pages[src.pages.length - 1] }} 页</span>
            <span v-else-if="src.page != null">｜第 {{ src.page }} 页</span>
          </div>
          <div v-if="src.images?.length" class="source-images">
            <img
              v-for="img in src.images"
              v-show="imageUrl(img)"
              :key="img.id || img.path"
              :src="imageUrl(img)"
              class="source-image"
              loading="lazy"
              alt="OCR 图片块"
              @click.stop="emit('open-doc', src)"
            />
          </div>
          <div v-if="src.highlight?.length" class="source-content source-highlight">
            <template v-for="(frag, fi) in src.highlight" :key="fi">
              <span v-if="fi" class="highlight-gap"> … </span>
              <template
                v-for="(seg, si) in parseHighlight(frag)"
                :key="`${fi}-${si}`"
              >
                <mark v-if="seg.hit">{{ seg.text }}</mark>
                <span v-else>{{ seg.text }}</span>
              </template>
            </template>
          </div>
          <div v-else class="source-content">{{ src.content }}</div>
          <a class="source-link" @click.prevent="emit('open-doc', src)">
            查看原文 {{ src.pages?.length > 1 ? `· 第 ${src.pages[0]}–${src.pages[src.pages.length - 1]} 页` : (src.page != null ? `· 第 ${src.page} 页` : '') }} ↗
          </a>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup>
/**
 * 引用来源列表（从 ChatView 抽出，2026-10-09 物理拆分）。
 *
 * 展开态 `open` 由父组件持有（`v-model:open` 绑定 msg._sourcesOpen）：
 * 拆分前就有多个写入点——消息归一化的默认值、正文明文引用 [n] 点击后
 * 自动展开（handleMessageClick），组件只发 update:open 不自己存状态。
 * 「查看原文」发 `open-doc`（父组件的 openSourceDoc → 文档查看器）。
 *
 * 契约（勿改）：
 * - `.source-item` 类名与 DOM 结构被父组件 handleMessageClick 的
 *   querySelectorAll + classList.add('flash') 依赖（引用跳转高亮），
 *   `.source-item.flash` 动画随组件走；
 * - 条目字段形态：非 web 为知识库来源（source/page/score/relative_path），
 *   web 为联网来源（title/url）。
 */
import { onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ArrowDown, Link } from '@element-plus/icons-vue'
import { parseHighlight } from '../../utils/highlight.js'
import { fetchImageBlobUrl } from '../../api/documents.js'
import { baseName, copyText, openContextMenu } from '../../utils/contextMenu.js'

const props = defineProps({
  sources: { type: Array, required: true },
  open: { type: Boolean, default: false },
})
const emit = defineEmits(['update:open', 'open-doc'])

// 低/未知可信度联网来源默认折叠摘要（按列表下标记录）
const foldedOpen = ref(new Set())

// C3：全局 API Token 下 <img src="/api/images?..."> 拿不到 Authorization 头会 401，
// 改为带鉴权 axios 取 blob + object URL（切换来源/卸载时回收）。
const imageBlobUrls = reactive({})
const createdObjectUrls = new Set()
let imageLoadSeq = 0

function collectImagePaths() {
  const out = []
  for (const src of props.sources || []) {
    for (const img of src?.images || []) {
      if (img?.path && !out.includes(img.path)) out.push(img.path)
    }
  }
  return out
}

async function loadImageBlobs() {
  const seq = ++imageLoadSeq
  const paths = collectImagePaths()
  for (const path of paths) {
    if (imageBlobUrls[path]) continue
    try {
      const url = await fetchImageBlobUrl(path)
      if (seq !== imageLoadSeq) {
        URL.revokeObjectURL(url)
        continue
      }
      imageBlobUrls[path] = url
      createdObjectUrls.add(url)
    } catch {
      if (seq === imageLoadSeq) imageBlobUrls[path] = ''
    }
  }
  // 清理已不在当前来源里的旧图 URL
  const wanted = new Set(paths)
  for (const path of Object.keys(imageBlobUrls)) {
    if (!wanted.has(path)) {
      const url = imageBlobUrls[path]
      if (url) {
        URL.revokeObjectURL(url)
        createdObjectUrls.delete(url)
      }
      delete imageBlobUrls[path]
    }
  }
}

watch(
  () => collectImagePaths().join('|'),
  () => {
    loadImageBlobs()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  imageLoadSeq += 1
  for (const url of createdObjectUrls) {
    try {
      URL.revokeObjectURL(url)
    } catch {
      // 忽略
    }
  }
  createdObjectUrls.clear()
})

function credLabel(cred) {
  return (
    {
      high: '高可信',
      medium: '中可信',
      low: '低可信',
      unknown: '未知来源',
    }[cred] || cred
  )
}

function isFoldedWeb(src) {
  return ['low', 'unknown'].includes(src?.credibility)
}

function toggleFolded(i) {
  const next = new Set(foldedOpen.value)
  if (next.has(i)) next.delete(i)
  else next.add(i)
  foldedOpen.value = next
}

function imageUrl(img) {
  return img?.path ? imageBlobUrls[img.path] || '' : ''
}

/** 来源条目右键菜单：复制文档名/路径/链接，或打开原文 */
function openSourceMenu(event, src) {
  if (!src) return
  if (src.type === 'web') {
    const title = String(src.title || src.url || '联网来源')
    const items = [
      { label: '复制标题', action: () => copyText(title, '已复制标题') },
    ]
    if (src.url) {
      items.push({ label: '复制链接', action: () => copyText(src.url, '已复制链接') })
    }
    openContextMenu(event, items, { title: title.slice(0, 60) })
    return
  }
  const path = String(src.relative_path || src.path || src.source || '').trim()
  const name = baseName(path) || String(src.source || '引用来源')
  const items = [
    { label: '复制来源名称', action: () => copyText(name, '已复制名称') },
  ]
  if (path) {
    items.push({ label: '复制相对路径', action: () => copyText(path, '已复制路径') })
  }
  items.push(
    { divider: true },
    { label: '查看原文', action: () => emit('open-doc', src) },
  )
  openContextMenu(event, items, { title: name.slice(0, 60) })
}
</script>

<style scoped>
.sources {
  margin-top: 8px;
  border-radius: var(--radius-md);
  background: var(--bg-card-2);
  border: 1px solid var(--border);
  overflow: hidden;
}

.sources-head {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 9px 14px;
  border: none;
  background: transparent;
  font: inherit;
  font-size: var(--font-sm);
  text-align: left;
  color: var(--text-2);
  cursor: pointer;
  user-select: none;
}

.sources-head:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: -2px;
}

.sources-head .el-icon:first-child {
  color: var(--primary-text);
}

.sources-head .arrow {
  margin-left: auto;
  color: var(--text-3);
  transition: transform 0.2s;
}

.sources-head .arrow.open {
  transform: rotate(180deg);
}

.source-images {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 6px 0;
}
.source-image {
  max-width: 160px;
  max-height: 120px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
  cursor: zoom-in;
  object-fit: contain;
  background: var(--el-fill-color-lighter);
}
.sources-body {
  padding: 0 14px 10px;
}

.source-item {
  padding: 10px 0;
  border-top: 1px dashed var(--border);
}

.source-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--text-3);
  font-size: var(--font-xs);
  margin-bottom: 5px;
  flex-wrap: wrap;
}

.source-score {
  color: var(--primary-text);
  background: var(--bg-active);
  padding: 1px 8px;
  border-radius: var(--radius-sm);
}

.source-tag {
  color: var(--text-2);
  background: var(--bg-hover);
  padding: 1px 8px;
  border-radius: var(--radius-sm);
  font-size: var(--font-2xs);
}

.source-tag.web {
  color: var(--web-tag-text);
  background: var(--web-tag-bg);
}

.source-cred {
  padding: 1px 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  font-size: var(--font-2xs);
  background: var(--bg-card-2);
}

.source-cred.high {
  color: var(--success-text);
  border-color: color-mix(in srgb, var(--el-color-success) 45%, var(--border));
}

.source-cred.medium {
  color: var(--primary-text);
  border-color: color-mix(in srgb, var(--el-color-primary) 45%, var(--border));
}

.source-cred.low {
  color: var(--danger-text);
  border-color: color-mix(in srgb, var(--el-color-danger) 45%, var(--border));
}

.source-cred.unknown {
  color: var(--warning-text);
  border-color: color-mix(in srgb, var(--el-color-warning) 45%, var(--border));
}

.source-domain,
.source-date {
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.source-tag.corroborated {
  color: var(--success-text);
  background: color-mix(in srgb, var(--el-color-success) 14%, transparent);
}

.source-note {
  font-size: var(--font-2xs);
  color: var(--warning-text);
}

.source-expand {
  display: inline-block;
  margin: 2px 0 4px;
  padding: 0;
  border: none;
  background: transparent;
  color: var(--primary-text);
  font-size: var(--font-xs);
  cursor: pointer;
}

.source-expand:hover {
  text-decoration: underline;
}

.source-title {
  font-weight: 600;
  color: var(--text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: min(420px, 100%);
}

.source-link {
  display: inline-block;
  margin-top: 6px;
  font-size: var(--font-sm);
  color: var(--primary-text);
  text-decoration: none;
}

.source-link:hover {
  text-decoration: underline;
}

.source-no {
  width: 20px;
  height: 20px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-sm);
  background: var(--primary);
  color: var(--text-on-brand);
  font-size: var(--font-2xs);
  font-weight: 600;
}

.source-item.flash {
  animation: flash-bg 1.6s ease;
}

@keyframes flash-bg {
  0%,
  40% {
    background: var(--bg-active);
    border-radius: var(--radius-sm);
  }
  100% {
    background: transparent;
  }
}

.source-content {
  font-size: var(--font-sm);
  color: var(--text-2);
  line-height: 1.7;
  max-height: 130px;
  overflow-y: auto;
}

.source-highlight mark {
  background: var(--bg-active);
  color: var(--text-1);
  padding: 0 1px;
  border-radius: var(--radius-sm);
}

.source-highlight .highlight-gap {
  color: var(--text-2);
}
</style>
