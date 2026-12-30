<template>
  <aside :class="['session-panel', { collapsed }]">
    <div class="session-head">
      <el-button
        v-if="!collapsed"
        type="primary"
        class="new-chat-btn"
        :disabled="loading"
        :title="loading ? '生成中，完成后可新建对话' : '新建对话（Ctrl+N）'"
        @click="emit('new-chat')"
      >
        <el-icon><Plus /></el-icon>
        新建对话
      </el-button>
      <el-tooltip
        v-else
        :show-after="1000"
        :content="loading ? '生成中，完成后可新建对话' : '新建会话（Ctrl+N）'"
        placement="right"
        :hide-after="800"
      >
        <el-button
          circle
          type="primary"
          plain
          class="new-chat-btn-mini"
          :disabled="loading"
          @click="emit('new-chat')"
        >
          <el-icon><Plus /></el-icon>
        </el-button>
      </el-tooltip>
      <!-- 会话搜索（P3·⑥）：标题子串过滤，置顶组同样参与 -->
      <el-input
        v-if="!collapsed"
        v-model="searchQuery"
        size="small"
        clearable
        placeholder="搜索会话或消息"
        :prefix-icon="Search"
        class="session-search"
        @keydown.esc="searchQuery = ''"
      />
      <!-- 注意力筛选：全部 / 运行中 / 等待确认（含未读完成），与搜索、置顶、工作区分组共存 -->
      <div v-if="!collapsed" class="session-filters" role="group" aria-label="筛选会话">
        <button
          v-for="chip in filterChips"
          :key="chip.key"
          type="button"
          :class="['session-filter-chip', `filter-${chip.key}`, { active: filter === chip.key }]"
          :aria-pressed="filter === chip.key ? 'true' : 'false'"
          :title="chip.key === 'waiting' ? '等待确认或未读的已完成 / 失败会话' : chip.label"
          @click="filter = chip.key"
        >
          <span v-if="chip.key !== 'all'" class="filter-dot" aria-hidden="true"></span>
          {{ chip.label }}
          <span v-if="chip.count" class="filter-count">{{ chip.count }}</span>
        </button>
      </div>
      <!-- 排序 + 批量 + 已归档入口（B3·会话管理） -->
      <div v-if="!collapsed" class="session-toolbar">
        <el-select
          v-model="sort"
          size="small"
          class="session-sort-select"
          aria-label="会话排序"
          title="排序方式"
        >
          <el-option
            v-for="opt in SESSION_SORT_OPTIONS"
            :key="opt.key"
            :label="opt.label"
            :value="opt.key"
          />
        </el-select>
        <button
          type="button"
          :class="['session-tool-btn', { active: batchMode }]"
          :aria-pressed="batchMode ? 'true' : 'false'"
          title="多选会话后批量归档或删除"
          @click="toggleBatchMode"
        >
          {{ batchMode ? '退出批量' : '批量' }}
        </button>
        <button
          type="button"
          :class="['session-tool-btn', { active: view === 'archived' }]"
          :aria-pressed="view === 'archived' ? 'true' : 'false'"
          title="已归档会话（软隐藏，可恢复）"
          @click="openArchived"
        >
          已归档<span v-if="archivedSessions.length" class="tool-count">{{ archivedSessions.length }}</span>
        </button>
      </div>
    </div>

    <template v-if="!collapsed">
      <!-- 批量操作条（当前筛选下多选；删除会二次确认） -->
      <div v-if="batchMode && view === 'list' && !searchActive" class="session-batch-bar">
        <button type="button" class="session-tool-btn" @click="toggleSelectAll">
          {{ allFilteredSelected ? '取消全选' : '全选' }}
        </button>
        <span class="batch-count">已选 {{ selectedIds.size }}</span>
        <span class="batch-spacer"></span>
        <button
          type="button"
          class="session-batch-btn"
          :disabled="!selectedIds.size"
          @click="runBatch('archive')"
        >
          归档
        </button>
        <button
          type="button"
          class="session-batch-btn danger"
          :disabled="!selectedIds.size"
          @click="runBatch('delete')"
        >
          删除
        </button>
      </div>

      <!-- 已归档视图：软隐藏的会话可恢复或删除 -->
      <template v-if="view === 'archived'">
        <div class="archive-head">
          <button type="button" class="archive-back" @click="closeArchived">
            <el-icon :size="12"><Back /></el-icon>
            返回会话
          </button>
          <span class="archive-count">{{ archivedSessions.length }} 个</span>
        </div>
        <div v-if="archivedLoading && !archivedSessions.length" class="search-hint">正在加载已归档会话…</div>
        <div v-else-if="!archivedSessions.length" class="session-empty archive-empty">
          <el-icon :size="22"><Box /></el-icon>
          <p>暂无已归档会话</p>
          <span>会话上点「归档」即可软隐藏，随时可在这里恢复</span>
        </div>
        <div v-else class="session-list archive-list">
          <div
            v-for="item in archivedSessions"
            :key="`archived:${item.id}`"
            class="session-item archived-item"
            @contextmenu.prevent.stop="openArchivedMenu($event, item)"
          >
            <div class="session-info">
              <span class="session-title">{{ item.title }}</span>
              <span v-if="item.message_count" class="session-count">{{ item.message_count }}</span>
            </div>
            <div class="archived-actions">
              <button
                type="button"
                class="archived-btn"
                title="恢复到会话列表并切换过去"
                @click="emit('unarchive', item)"
              >
                恢复
              </button>
              <button
                type="button"
                class="archived-btn danger"
                title="永久删除该会话"
                @click="confirmArchivedDelete(item)"
              >
                删除
              </button>
            </div>
          </div>
        </div>
      </template>

      <!-- 后端搜索：标题 / 工作区 / 消息正文，带命中片段 -->
      <template v-else-if="searchActive">
        <div class="search-summary">
          <span class="search-summary-query">“{{ searchQuery.trim() }}”</span>
          <span v-if="!searchLoading">{{ searchResults.length }} 个会话</span>
        </div>
        <div v-if="searchLoading" class="search-hint">正在搜索会话与消息…</div>
        <div v-else-if="!filteredSearchResults.length" class="session-empty search-empty">
          <el-icon :size="22"><Search /></el-icon>
          <p>{{ searchResults.length ? '当前筛选下没有匹配的会话' : '没有匹配的会话' }}</p>
          <span v-if="filter !== 'all'">试试切换上方筛选或「全部」</span>
          <span v-else>试试标题、工作区名或消息里的关键词</span>
        </div>
        <div v-else class="session-list">
          <div
            v-for="item in filteredSearchResults"
            :key="`search:${item.id}`"
            class="session-item search-hit"
            role="button"
            tabindex="0"
            :title="item.title"
            @click="emit('switch', item)"
            @keydown.enter.prevent="emit('switch', item)"
            @keydown.space.prevent="emit('switch', item)"
            @contextmenu.prevent.stop="openSessionMenu($event, item)"
          >
            <div class="search-hit-body">
              <span class="session-title">
                <span
                  v-for="(seg, i) in highlightSegments(item.title, searchQuery)"
                  :key="i"
                  :class="{ hit: seg.hit }"
                >{{ seg.text }}</span>
              </span>
              <span v-if="item.snippet" class="search-snippet">
                <span
                  v-for="(seg, i) in highlightSegments(item.snippet, searchQuery)"
                  :key="i"
                  :class="{ hit: seg.hit }"
                >{{ seg.text }}</span>
              </span>
              <span class="search-meta">
                {{ workspaceName(item.project_dir) }}
                <template v-if="item.match_count"> · 正文命中 {{ item.match_count }} 处</template>
                <template v-else> · 标题或工作区命中</template>
                <template v-if="item.handoff_kind === 'task'">
                  · 交接自 #{{ item.parent_conversation_id ?? '?' }}
                </template>
                <template v-else-if="item.forked_from_conversation_id">
                  · 分支自「{{ forkSourceTitle(item) || '来源会话已删除' }}」
                </template>
              </span>
            </div>
            <SessionStatusBadge
              :session="item"
              :dot="dotForSession(item)"
              :status="statuses[item.id]"
              :active="item.id === activeId"
              @submitted="emit('resumed', $event)"
              @refresh="emit('resumed', $event)"
            />
          </div>
        </div>
      </template>

      <template v-else>
        <div v-if="!sessions.length" class="session-empty">
          <el-icon :size="26"><ChatDotRound /></el-icon>
          <p>暂无历史会话</p>
          <span>点击上方「新建对话」开始提问</span>
        </div>
        <div v-else-if="filter !== 'all' && !filteredSessions.length" class="session-empty filter-empty">
          <p>当前筛选下没有会话</p>
          <span>{{ filter === 'running' ? '没有正在生成的会话' : '没有等待确认或未读的会话' }}</span>
          <button type="button" class="filter-reset" @click="filter = 'all'">查看全部</button>
        </div>
        <div v-else class="session-list">
          <template v-for="row in rows" :key="row.key">
            <div
              v-if="row.type === 'label'"
              :class="['session-group-label', { 'in-workspace': row.indent }]"
            >
              {{ row.text }}
            </div>
            <!-- div + role/tabindex：内部有新建/折叠子按钮，button 不能嵌套 button -->
            <div
              v-else-if="row.type === 'ws'"
              :class="['workspace-group-head', { 'drop-target': dragOverWsKey === row.key }]"
              role="button"
              tabindex="0"
              :title="row.path ? `工作区：${row.path}（右键管理 / 拖入会话移动分组）` : '未设置工作目录的会话'"
              :aria-expanded="!row.collapsed"
              @click="toggleWorkspace(row.wsKey)"
              @keydown.enter.prevent="toggleWorkspace(row.wsKey)"
              @keydown.space.prevent="toggleWorkspace(row.wsKey)"
              @contextmenu.prevent.stop="openWorkspaceMenu($event, row)"
              @dragover="onWorkspaceDragOver($event, row)"
              @dragleave="onWorkspaceDragLeave($event, row)"
              @drop="onWorkspaceDrop($event, row)"
            >
              <el-icon class="ws-chevron" :class="{ collapsed: row.collapsed }" :size="12">
                <ArrowDown />
              </el-icon>
              <el-icon class="ws-folder" :size="13"><FolderOpened /></el-icon>
              <span class="ws-name">{{ row.name }}</span>
              <span class="ws-count">{{ row.count }}</span>
              <button
                type="button"
                class="ws-new-chat"
                :disabled="loading"
                :title="loading ? '生成中，完成后可新建' : `在「${row.name}」工作区新建对话`"
                :aria-label="`在「${row.name}」工作区新建对话`"
                @click.stop="emit('new-chat-in-workspace', row.path)"
                @keydown.enter.stop.prevent="emit('new-chat-in-workspace', row.path)"
                @keydown.space.stop.prevent="emit('new-chat-in-workspace', row.path)"
              >
                <el-icon :size="12"><Plus /></el-icon>
              </button>
            </div>
            <!-- div + role/tabindex：内部还有重命名/删除/置顶子按钮，button 不能嵌套 button -->
            <div
              v-else
              :class="['session-item', { active: row.session.id === activeId, 'in-workspace': row.indent, 'is-child': row.depth > 0, 'batch-selecting': batchMode, 'is-selected': batchMode && selectedIds.has(row.session.id), 'is-dragging': draggingSessionId === row.session.id }]"
              :style="row.depth ? { paddingLeft: `${10 + row.depth * 14}px` } : null"
              role="button"
              tabindex="0"
              :title="row.session.title"
              :aria-current="row.session.id === activeId ? 'true' : null"
              :draggable="!batchMode"
              @click="onRowClick(row.session)"
              @keydown.enter.prevent="onRowClick(row.session)"
              @keydown.space.prevent="onRowClick(row.session)"
              @contextmenu.prevent.stop="openSessionMenu($event, row.session)"
              @dragstart="onSessionDragStart($event, row.session)"
              @dragend="onSessionDragEnd"
            >
              <button
                v-if="batchMode"
                type="button"
                class="batch-check"
                :class="{ checked: selectedIds.has(row.session.id) }"
                :aria-label="selectedIds.has(row.session.id) ? `取消选择「${row.session.title}」` : `选择「${row.session.title}」`"
                :aria-pressed="selectedIds.has(row.session.id) ? 'true' : 'false'"
                @click.stop="toggleSelect(row.session.id)"
                @keydown.enter.stop.prevent="toggleSelect(row.session.id)"
                @keydown.space.stop.prevent="toggleSelect(row.session.id)"
              >
                <el-icon v-if="selectedIds.has(row.session.id)" :size="11"><Check /></el-icon>
              </button>
              <div class="session-info">
                <!-- 会话树折叠：有子会话的父行给 chevron；叶子留同宽占位保持对齐 -->
                <button
                  v-if="row.childCount"
                  type="button"
                  class="tree-toggle"
                  :class="{ collapsed: row.collapsed }"
                  :aria-expanded="row.collapsed ? 'false' : 'true'"
                  :aria-label="row.collapsed ? `展开 ${row.childCount} 个子会话` : '收起子会话'"
                  :title="row.collapsed ? `展开 ${row.childCount} 个子会话` : '收起子会话'"
                  @click.stop="toggleTree(row.session.id)"
                  @keydown.enter.stop.prevent="toggleTree(row.session.id)"
                  @keydown.space.stop.prevent="toggleTree(row.session.id)"
                >
                  <el-icon :size="11"><ArrowDown /></el-icon>
                </button>
                <span v-else class="tree-toggle-spacer" aria-hidden="true"></span>
                <el-icon v-if="row.session.pinned" class="pin-mark" :size="12">
                  <StarFilled />
                </el-icon>
                <el-tooltip
                  v-if="row.session.handoff_kind === 'task'"
                  :show-after="800"
                  :content="handoffTooltip(row.session)"
                  placement="top"
                  :hide-after="600"
                >
                  <span class="handoff-mark">{{ handoffLabel(row.session) }}</span>
                </el-tooltip>
                <el-tooltip
                  v-else-if="row.session.forked_from_conversation_id"
                  :show-after="800"
                  :content="forkTooltip(row.session)"
                  placement="top"
                  :hide-after="600"
                >
                  <el-icon class="fork-mark" :size="12"><Share /></el-icon>
                </el-tooltip>
                <span class="session-title">{{ row.session.title }}</span>
                <span v-if="row.session.message_count" class="session-count">
                  {{ row.session.message_count }}
                </span>
                <SessionStatusBadge
                  :session="row.session"
                  :dot="row.dot"
                  :status="row.statusEntry"
                  :active="row.session.id === activeId"
                  @submitted="emit('resumed', $event)"
                  @refresh="emit('resumed', $event)"
                />
              </div>
              <div v-if="!batchMode" class="session-actions" @click.stop>
                <button
                  type="button"
                  class="session-action"
                  :title="row.session.pinned ? '取消置顶' : '置顶'"
                  :aria-label="row.session.pinned ? '取消置顶' : '置顶会话'"
                  @click="emit('pin', row.session)"
                >
                  <el-icon>
                    <StarFilled v-if="row.session.pinned" />
                    <Star v-else />
                  </el-icon>
                </button>
                <button
                  type="button"
                  class="session-action"
                  title="重命名"
                  aria-label="重命名会话"
                  @click="emit('rename', row.session)"
                >
                  <el-icon><EditPen /></el-icon>
                </button>
                <button
                  type="button"
                  class="session-action"
                  title="归档（软隐藏，可在「已归档」恢复）"
                  aria-label="归档会话"
                  @click="emit('archive', row.session)"
                >
                  <el-icon><Box /></el-icon>
                </button>
                <button
                  type="button"
                  class="session-action"
                  title="删除"
                  aria-label="删除会话"
                  @click="emit('delete', row.session)"
                >
                  <el-icon><Delete /></el-icon>
                </button>
              </div>
            </div>
          </template>
          <div
            v-if="draggingSessionId != null"
            :class="['ws-default-drop', { active: dragOverDefault }]"
            @dragover="onDefaultDragOver"
            @dragleave="onDefaultDragLeave"
            @drop="onDefaultDrop($event)"
          >
            拖到这里移出工作区（默认工作区）
          </div>
        </div>
      </template>
    </template>

    <div class="session-foot">
      <el-tooltip :show-after="1000"
        :content="collapsed ? '展开会话列表' : '收起会话列表'"
        placement="right"
       :hide-after="800">
        <button
          type="button"
          class="panel-toggle"
          :aria-label="collapsed ? '展开会话列表' : '收起会话列表'"
          @click="emit('update:collapsed', !collapsed)"
        >
          <el-icon :size="17">
            <Expand v-if="collapsed" />
            <Fold v-else />
          </el-icon>
        </button>
      </el-tooltip>
    </div>
  </aside>
</template>

<script setup>
/**
 * 左侧会话列表（从 ChatView 抽出，2026-10-09 物理拆分）。
 *
 * 纯展示 + 五个事件：`new-chat` / `switch(session)` / `rename(session)` /
 * `delete(session)` / `update:collapsed`（折叠态归父组件持有，`v-model:collapsed`
 * 绑定；页头也有一处折叠按钮，共用同一状态）。
 *
 * 布局契约：本组件根元素即原先的 `<aside class="session-panel">`；父组件
 * `.chat-page`（flex 容器）作用到组件根上不受影响（Vue 作用域样式对子组件
 * 根节点有效），`.session-panel` / `.session-panel.collapsed` 等样式随组件走。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { copyText, openContextMenu } from '../../utils/contextMenu.js'
import {
  workspaceNameFor,
  workspaceNamesState,
  workspaceTrustedState,
} from '../../composables/useWorkspaceNames.js'
import { openDirectoryInExplorer } from '../../composables/useDesktopFiles.js'
import {
  ArrowDown,
  Back,
  Box,
  ChatDotRound,
  Check,
  Delete,
  EditPen,
  Expand,
  Fold,
  FolderOpened,
  Plus,
  Search,
  Share,
  Star,
  StarFilled,
} from '@element-plus/icons-vue'

import SessionStatusBadge from './SessionStatusBadge.vue'
import { dotFor } from '../../utils/sessionStatus.js'
import {
  SESSION_FILTERS,
  filterSessionTree,
  matchesSessionFilter,
  sessionFilterCounts,
} from '../../utils/sessionFilters.js'
import {
  SESSION_SORT_OPTIONS,
  readSessionSort,
  splitUrgentFamilies,
  writeSessionSort,
} from '../../utils/sessionSort.js'

const props = defineProps({
  sessions: { type: Array, required: true },
  activeId: { type: [Number, String], default: null },
  collapsed: { type: Boolean, default: false },
  loading: { type: Boolean, default: false },
  /** 当前选中的会话是否正在流式输出（全局 loading 可能属于后台会话） */
  activeRunning: { type: Boolean, default: false },
  groupByWorkspace: { type: Boolean, default: false },
  searchResults: { type: Array, default: () => [] },
  searchLoading: { type: Boolean, default: false },
  statuses: { type: Object, default: () => ({}) },
  lastSeen: { type: Object, default: () => ({}) },
  activeWaitingKind: { type: String, default: '' },
  /** 已归档会话（软隐藏，可恢复；由父组件加载） */
  archivedSessions: { type: Array, default: () => [] },
  archivedLoading: { type: Boolean, default: false },
})
const emit = defineEmits([
  'new-chat',
  'new-chat-in-workspace',
  'switch',
  'rename',
  'rename-workspace',
  'trust-workspace',
  'untrust-workspace',
  'move-session',
  'delete',
  'pin',
  'archive',
  'unarchive',
  'batch',
  'load-archived',
  'update:collapsed',
  'search',
  'resumed',
])

// 会话搜索：输入防抖后交给父组件查后端（标题/工作区/消息正文）
const searchQuery = ref('')
const searchActive = computed(() => !!searchQuery.value.trim())
// 注意力筛选：all（全部）/ running（运行中）/ waiting（等待确认，含未读）
const filter = ref('all')
let searchTimer = null

// ---- B3 会话管理：排序 / 批量选择 / 已归档视图 ----
const view = ref('list')
const sort = ref(readSessionSort())
const batchMode = ref(false)
const selectedIds = ref(new Set())
watch(sort, (value) => {
  writeSessionSort(value)
})

function toggleBatchMode() {
  batchMode.value = !batchMode.value
  selectedIds.value = new Set()
  if (batchMode.value) view.value = 'list'
}

function toggleSelect(id) {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = next
}

function toggleSelectAll() {
  const all = filteredSessions.value.map((s) => s.id)
  const allSelected =
    all.length > 0 && all.every((id) => selectedIds.value.has(id))
  selectedIds.value = allSelected ? new Set() : new Set(all)
}

const allFilteredSelected = computed(() => {
  const all = filteredSessions.value.map((s) => s.id)
  return all.length > 0 && all.every((id) => selectedIds.value.has(id))
})

watch(
  () => props.sessions,
  (list) => {
    if (!selectedIds.value.size) return
    const ids = new Set((list || []).map((s) => s.id))
    const kept = [...selectedIds.value].filter((id) => ids.has(id))
    if (kept.length !== selectedIds.value.size) selectedIds.value = new Set(kept)
  },
)

function onRowClick(session) {
  if (batchMode.value) {
    toggleSelect(session.id)
    return
  }
  emit('switch', session)
}

async function runBatch(action) {
  const ids = [...selectedIds.value]
  if (!ids.length) return
  if (action === 'delete') {
    try {
      await ElMessageBox.confirm(
        `删除选中的 ${ids.length} 个会话将停止其终端/后台进程并永久删除全部对话记录（正在生成回答的会话会被跳过），确定继续吗？`,
        '批量删除会话',
        { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
  }
  emit('batch', action, ids)
  selectedIds.value = new Set()
  batchMode.value = false
}

function openArchived() {
  view.value = 'archived'
  batchMode.value = false
  selectedIds.value = new Set()
  if (searchQuery.value) searchQuery.value = ''
  emit('load-archived')
}

function closeArchived() {
  view.value = 'list'
}

async function confirmArchivedDelete(item) {
  try {
    await ElMessageBox.confirm(
      `确定删除已归档会话「${item.title}」吗？其全部对话记录将被永久删除。`,
      '删除已归档会话',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  emit('batch', 'delete', [item.id])
}

watch(searchQuery, (value) => {
  if (searchTimer) clearTimeout(searchTimer)
  if (String(value || '').trim()) {
    if (view.value === 'archived') view.value = 'list'
  }
  const query = value.trim()
  if (!query) {
    emit('search', '')
    return
  }
  searchTimer = setTimeout(() => emit('search', query), 250)
})

// 选中会话/新建对话后回到正常列表
watch(
  () => props.activeId,
  () => {
    if (searchQuery.value) searchQuery.value = ''
  },
)

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer)
})

/** 关键词命中分段（大小写不敏感），模板逐段渲染，避免 v-html。 */
function highlightSegments(text, query) {
  const source = String(text || '')
  const needle = String(query || '').trim().toLowerCase()
  if (!needle) return [{ text: source, hit: false }]
  const lower = source.toLowerCase()
  const out = []
  let from = 0
  let index = lower.indexOf(needle)
  while (index >= 0) {
    if (index > from) out.push({ text: source.slice(from, index), hit: false })
    out.push({ text: source.slice(index, index + needle.length), hit: true })
    from = index + needle.length
    index = lower.indexOf(needle, from)
  }
  if (from < source.length) out.push({ text: source.slice(from), hit: false })
  return out
}

const WS_COLLAPSED_KEY = 'rag_ws_collapsed'
const DEFAULT_WS_KEY = '__default__'
const BUCKET_LABELS = ['今天', '昨天', '7 天内', '更早']

function loadCollapsedWorkspaces() {
  try {
    const raw = JSON.parse(localStorage.getItem(WS_COLLAPSED_KEY) || '[]')
    return new Set(Array.isArray(raw) ? raw.map(String) : [])
  } catch {
    return new Set()
  }
}

const collapsedWorkspaces = ref(loadCollapsedWorkspaces())

function toggleWorkspace(key) {
  const next = new Set(collapsedWorkspaces.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  collapsedWorkspaces.value = next
  try {
    localStorage.setItem(WS_COLLAPSED_KEY, JSON.stringify([...next]))
  } catch {
    // ignore
  }
}

function workspaceKey(path) {
  return path ? String(path) : DEFAULT_WS_KEY
}

/** 工作区显示名：用户设置的正式名称 → 目录 basename → 默认工作区 */
function workspaceName(path) {
  return workspaceNameFor(path)
}

/** 可用工作区目标（当前会话列表 + 后端登记/信任的工作区），供右键移动菜单与拖拽使用 */
const workspaceTargets = computed(() => {
  const seen = new Map()
  for (const s of props.sessions || []) {
    const path = String(s.project_dir || '').trim()
    if (!path || seen.has(path)) continue
    seen.set(path, { path, name: workspaceNameFor(path) })
  }
  for (const item of workspaceNamesState.items || []) {
    const path = String(item?.path || '').trim()
    if (!path || seen.has(path)) continue
    seen.set(path, { path, name: workspaceNameFor(path) })
  }
  return [...seen.values()]
})

// ---------------- 拖拽分组（把会话拖到工作区分组 / 默认工作区） ----------------
const draggingSessionId = ref(null)
const dragOverWsKey = ref('')
const dragOverDefault = ref(false)

function clearDragState() {
  draggingSessionId.value = null
  dragOverWsKey.value = ''
  dragOverDefault.value = false
}

function findSession(id) {
  return (props.sessions || []).find((s) => s.id === id) || null
}

function onSessionDragStart(event, session) {
  if (batchMode.value || !session) {
    event.preventDefault()
    return
  }
  draggingSessionId.value = session.id
  try {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', `session:${session.id}`)
  } catch {
    // ignore
  }
}

function onSessionDragEnd() {
  clearDragState()
}

function onWorkspaceDragOver(event, row) {
  if (draggingSessionId.value == null) return
  event.preventDefault()
  try {
    event.dataTransfer.dropEffect = 'move'
  } catch {
    // ignore
  }
  dragOverWsKey.value = row.key
  dragOverDefault.value = false
}

function onWorkspaceDragLeave(event, row) {
  if (dragOverWsKey.value !== row.key) return
  const next = event.relatedTarget
  if (next && event.currentTarget?.contains?.(next)) return
  dragOverWsKey.value = ''
}

function onWorkspaceDrop(event, row) {
  if (draggingSessionId.value == null) return
  event.preventDefault()
  const session = findSession(draggingSessionId.value)
  const target = String(row.path || '').trim()
  clearDragState()
  if (!session) return
  if (String(session.project_dir || '').trim() === target) return
  emit('move-session', session, target)
}

function onDefaultDragOver(event) {
  if (draggingSessionId.value == null) return
  event.preventDefault()
  try {
    event.dataTransfer.dropEffect = 'move'
  } catch {
    // ignore
  }
  dragOverDefault.value = true
  dragOverWsKey.value = ''
}

function onDefaultDragLeave(event) {
  const next = event.relatedTarget
  if (next && event.currentTarget?.contains?.(next)) return
  dragOverDefault.value = false
}

function onDefaultDrop(event) {
  if (draggingSessionId.value == null) return
  event.preventDefault()
  const session = findSession(draggingSessionId.value)
  clearDragState()
  if (!session) return
  if (!String(session.project_dir || '').trim()) return
  emit('move-session', session, '')
}

// ---------------- 右键菜单（会话 / 工作区 / 已归档） ----------------
function sessionMenuItems(session) {
  if (!session) return []
  const title = String(session.title || '')
  const current = String(session.project_dir || '').trim()
  const items = [
    { label: session.pinned ? '取消置顶' : '置顶会话', action: () => emit('pin', session) },
    { label: '重命名…', action: () => emit('rename', session) },
    { label: '复制标题', action: () => copyText(title, '已复制标题') },
  ]
  if (props.groupByWorkspace) {
    items.push({ divider: true }, { heading: '移动到工作区' })
    for (const target of workspaceTargets.value) {
      if (target.path === current) continue
      items.push({
        label: target.name,
        hint: target.path === current ? '当前' : '',
        action: () => emit('move-session', session, target.path),
      })
    }
    if (current) {
      items.push({ label: '默认工作区（移出）', action: () => emit('move-session', session, '') })
    } else if (!workspaceTargets.value.length) {
      items.push({ label: '暂无其他工作区', disabled: true })
    }
  }
  items.push(
    { divider: true },
    { label: '归档会话（可恢复）', action: () => emit('archive', session) },
    { label: '删除会话', danger: true, action: () => emit('delete', session) },
  )
  return items
}

function openSessionMenu(event, session) {
  openContextMenu(event, sessionMenuItems(session), { title: session?.title || '会话' })
}

function openWorkspaceMenu(event, row) {
  const path = String(row.path || '').trim()
  const name = row.name || workspaceNameFor(path)
  const items = [
    {
      label: path ? '在此工作区新建对话' : '在默认工作区新建对话',
      disabled: props.loading,
      action: () => emit('new-chat-in-workspace', path),
    },
    { label: row.collapsed ? '展开分组' : '折叠分组', action: () => toggleWorkspace(row.wsKey) },
    { divider: true },
    { label: '复制工作区名称', action: () => copyText(name, '已复制名称') },
  ]
  if (path) {
    items.push(
      { label: '重命名工作区…', action: () => emit('rename-workspace', path) },
      { label: '复制工作区路径', action: () => copyText(path, '已复制路径') },
    )
    const trustState = workspaceTrustedState(path)
    if (workspaceNamesState.strictMode && trustState.known) {
      if (!trustState.trusted) {
        items.push({ label: '信任此工作区', action: () => emit('trust-workspace', path) })
      } else {
        items.push({ label: '撤销工作区信任…', action: () => emit('untrust-workspace', path) })
      }
    }
    items.push(
      { divider: true },
      { label: '在资源管理器中打开', action: () => openDirectoryInExplorer(path) },
    )
  }
  openContextMenu(event, items, { title: name })
}

function openArchivedMenu(event, item) {
  if (!item) return
  openContextMenu(
    event,
    [
      { label: '恢复会话', action: () => emit('unarchive', item) },
      { label: '复制标题', action: () => copyText(item.title || '', '已复制标题') },
      { divider: true },
      { label: '永久删除', danger: true, action: () => confirmArchivedDelete(item) },
    ],
    { title: item.title || '已归档会话' },
  )
}
/** fork 来源会话标题（源已被删除时返回空串） */
function forkSourceTitle(session) {
  const origin = session?.forked_from_conversation_id
  if (!origin) return ''
  return props.sessions.find((s) => s.id === origin)?.title || ''
}

function forkTooltip(session) {
  const title = forkSourceTitle(session)
  return title ? `分支自「${title}」` : '分支会话（来源会话已删除或不可见）'
}

const HANDOFF_STATUS_LABELS = {
  queued: '排队中',
  running: '运行中',
  waiting_approval: '等待审批',
  done: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

/** 交接子会话徽标文案（父会话号；父被删后 id 仍保留） */
function handoffLabel(session) {
  const parent = session?.parent_conversation_id
  return parent ? `交接自 #${parent}` : '交接任务'
}

function handoffTooltip(session) {
  const parent = session?.parent_conversation_id
  const status = HANDOFF_STATUS_LABELS[session?.handoff_status] || ''
  let base = '交接子会话（来源会话已删除或不可见）'
  if (parent) {
    const exists = props.sessions.some((s) => s.id === parent)
    base = exists
      ? `交接自父会话 #${parent}`
      : `交接自 #${parent}（来源会话已删除或不可见）`
  }
  return status ? `${base} · ${status}` : base
}

function sessionTime(session) {
  const t = session.updated_at ? new Date(session.updated_at) : null
  return t && !Number.isNaN(t.getTime()) ? t : null
}

function timeStarts() {
  const now = new Date()
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  const startYesterday = new Date(startToday)
  startYesterday.setDate(startToday.getDate() - 1)
  const start7 = new Date(startToday)
  start7.setDate(startToday.getDate() - 7)
  return [startToday, startYesterday, start7]
}

function bucketIndex(session, starts) {
  const t = sessionTime(session)
  if (!t) return 3
  if (t >= starts[0]) return 0
  if (t >= starts[1]) return 1
  if (t >= starts[2]) return 2
  return 3
}

function latestTime(items) {
  return items.reduce((max, s) => {
    const t = sessionTime(s)
    return t && t.getTime() > max ? t.getTime() : max
  }, 0)
}

function sessionRow(
  key,
  session,
  { depth = 0, childCount = 0, collapsed = false, indent = false } = {},
) {
  return {
    type: 'session',
    key,
    session,
    indent,
    depth,
    childCount,
    collapsed,
    dot: dotForSession(session),
    statusEntry: props.statuses[session.id] || null,
  }
}

/** 会话行状态灯：当前会话用即时 props，其他会话用轮询 map / handoff 兜底。 */
function dotForSession(session) {
  return dotFor(props.statuses[session.id], {
    active: session.id === props.activeId,
    loading: session.id === props.activeId ? props.activeRunning : false,
    activeWaitingKind:
      session.id === props.activeId ? props.activeWaitingKind : '',
    lastSeen: props.lastSeen[session.id],
    handoffStatus: session.handoff_status || '',
    handoffUpdatedAt: session.updated_at,
  })
}

const TREE_COLLAPSED_KEY = 'rag_tree_collapsed'

function loadCollapsedTrees() {
  try {
    const raw = JSON.parse(localStorage.getItem(TREE_COLLAPSED_KEY) || '[]')
    return new Set(
      Array.isArray(raw) ? raw.map(Number).filter(Number.isFinite) : [],
    )
  } catch {
    return new Set()
  }
}

// 会话树折叠态（按父会话 id 记忆）：默认展开，新交接的子会话直接可见
const collapsedTrees = ref(loadCollapsedTrees())

function toggleTree(id) {
  const next = new Set(collapsedTrees.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  collapsedTrees.value = next
  try {
    localStorage.setItem(TREE_COLLAPSED_KEY, JSON.stringify([...next]))
  } catch {
    // ignore
  }
}

function sessionCreatedMs(session) {
  const t = session.created_at ? new Date(session.created_at) : null
  return t && !Number.isNaN(t.getTime()) ? t.getTime() : 0
}

/**
 * 会话树：父子链来自 parent_conversation_id（fork 与交接共用 parent 字段）。
 * 父不在列表（已删除 / 超出列表上限）的当根；脏数据成环时断边，避免会话
 * 从列表里消失。兄弟按创建时间正序——子会话跟着父会话走，不参与时间排序。
 */
function buildSessionTree(list) {
  const byId = new Map(list.map((s) => [s.id, s]))
  const children = new Map()
  const roots = []
  for (const session of list) {
    const parentId = session.parent_conversation_id
    if (parentId == null || parentId === session.id || !byId.has(parentId)) {
      roots.push(session)
      continue
    }
    if (!children.has(parentId)) children.set(parentId, [])
    children.get(parentId).push(session)
  }
  for (const items of children.values()) {
    items.sort(
      (a, b) => sessionCreatedMs(a) - sessionCreatedMs(b) || a.id - b.id,
    )
  }
  const reached = new Set()
  const walk = (id) => {
    if (reached.has(id)) return
    reached.add(id)
    for (const child of children.get(id) || []) walk(child.id)
  }
  roots.forEach((root) => walk(root.id))
  const stranded = list.filter((s) => !reached.has(s.id))
  if (stranded.length) {
    const cut = new Set(stranded.map((s) => s.id))
    for (const [parentId, items] of children) {
      children.set(
        parentId,
        items.filter((item) => !cut.has(item.id)),
      )
    }
    roots.push(...stranded)
  }
  return { roots, children }
}

function collectFamily(root, children) {
  const members = []
  const stack = [root]
  const seen = new Set()
  while (stack.length) {
    const session = stack.pop()
    if (!session || seen.has(session.id)) continue
    seen.add(session.id)
    members.push(session)
    for (const child of children.get(session.id) || []) stack.push(child)
  }
  return members
}

function countDescendants(id, children) {
  let total = 0
  const stack = [...(children.get(id) || [])]
  const seen = new Set()
  while (stack.length) {
    const session = stack.pop()
    if (!session || seen.has(session.id)) continue
    seen.add(session.id)
    total += 1
    for (const child of children.get(session.id) || []) stack.push(child)
  }
  return total
}

/** 筛选 chips 与计数（基于完整会话列表，不受当前筛选影响）。 */
const filterChips = computed(() => {
  const counts = sessionFilterCounts(props.sessions, (session) => dotForSession(session))
  return SESSION_FILTERS.map((item) => ({ ...item, count: counts[item.key] || 0 }))
})

/** 筛选后的会话列表（保留命中项的祖先/后代，维持会话树结构）。 */
const filteredSessions = computed(() => {
  if (filter.value === 'all') return props.sessions
  return filterSessionTree(props.sessions, (session) =>
    matchesSessionFilter(dotForSession(session), filter.value),
  )
})

/** 搜索结果同样受筛选 chips 约束。 */
const filteredSearchResults = computed(() => {
  if (filter.value === 'all') return props.searchResults
  return (props.searchResults || []).filter((item) =>
    matchesSessionFilter(dotForSession(item), filter.value),
  )
})

/** 会话树家族：根 + 全部后代（置顶与工作区分组都按根归组）。 */
const families = computed(() => {
  const { roots, children } = buildSessionTree(filteredSessions.value)
  return roots.map((root) => ({
    root,
    children,
    members: collectFamily(root, children),
  }))
})

/**
 * 扁平行渲染：label（分组/时间桶标题）/ ws（工作区头）/ session。
 * 会话树：一族 = 父行 + 紧随其后的子会话（按创建序）；家族在列表中的位置
 * 由根会话自己的更新时间决定，子会话的更新不把家族拉走。家族内任一成员
 * 置顶 → 整族进置顶组；工作区/时间桶分组逻辑与旧版一致（只看根会话）。
 * 会话项标记只写一份（子组件会破坏 scoped 样式，见组件说明）。
 */
const rows = computed(() => {
  const starts = timeStarts()
  const out = []

  const pinnedFamilies = []
  const restFamilies = []
  for (const family of families.value) {
    if (family.members.some((s) => s.pinned)) pinnedFamilies.push(family)
    else restFamilies.push(family)
  }

  function pushChildren(items, depth, prefix, children, indent) {
    for (const session of items) {
      const collapsed = collapsedTrees.value.has(session.id)
      out.push(
        sessionRow(`${prefix}:${session.id}`, session, {
          depth,
          childCount: countDescendants(session.id, children),
          collapsed,
          indent,
        }),
      )
      if (collapsed) continue
      pushChildren(
        children.get(session.id) || [],
        depth + 1,
        prefix,
        children,
        indent,
      )
    }
  }

  function pushFamily(family, prefix, indent = false) {
    const collapsed = collapsedTrees.value.has(family.root.id)
    out.push(
      sessionRow(`${prefix}:${family.root.id}`, family.root, {
        childCount: countDescendants(family.root.id, family.children),
        collapsed,
        indent,
      }),
    )
    if (collapsed) return
    pushChildren(
      family.children.get(family.root.id) || [],
      1,
      prefix,
      family.children,
      indent,
    )
  }

  if (pinnedFamilies.length) {
    out.push({ type: 'label', key: 'pin', text: '置顶' })
    pinnedFamilies
      .slice()
      .sort((a, b) => latestTime([b.root]) - latestTime([a.root]))
      .forEach((family) => pushFamily(family, 'pin'))
  }

  function pushBuckets(items, prefix, indent = false) {
    const buckets = [[], [], [], []]
    items.forEach((family) => buckets[bucketIndex(family.root, starts)].push(family))
    buckets.forEach((bucket, i) => {
      if (!bucket.length) return
      out.push({ type: 'label', key: `${prefix}:b${i}`, text: BUCKET_LABELS[i], indent })
      bucket.forEach((family) => pushFamily(family, `${prefix}:b${i}`, indent))
    })
  }

  // 排序：attention 模式下把等待确认/运行中的家族提到最前（与置顶、工作区分组、筛选共存）
  function splitUrgent(families) {
    return splitUrgentFamilies(families, {
      mode: sort.value,
      getMembers: (family) => family.members,
      dotFor: dotForSession,
      latestTime: (family) => latestTime([family.root]),
    })
  }

  function pushUrgent(urgent, prefix, indent = false) {
    if (!urgent.length) return
    out.push({
      type: 'label',
      key: `${prefix}:urgent`,
      text: '等待 / 运行中',
      indent,
    })
    urgent.forEach((family) => pushFamily(family, `${prefix}:urgent`, indent))
  }

  if (!props.groupByWorkspace) {
    const { urgent, rest } = splitUrgent(restFamilies)
    pushUrgent(urgent, 'time')
    pushBuckets(rest, 'time')
    return out
  }

  const byWorkspace = new Map()
  restFamilies.forEach((family) => {
    const key = workspaceKey(family.root.project_dir)
    if (!byWorkspace.has(key)) {
      byWorkspace.set(key, {
        key,
        path: family.root.project_dir || '',
        families: [],
      })
    }
    byWorkspace.get(key).families.push(family)
  })
  const groups = [...byWorkspace.values()].sort(
    (a, b) =>
      latestTime(b.families.map((f) => f.root)) -
        latestTime(a.families.map((f) => f.root)) ||
      a.key.localeCompare(b.key),
  )
  groups.forEach((group) => {
    const expanded = !collapsedWorkspaces.value.has(group.key)
    out.push({
      type: 'ws',
      key: `ws:${group.key}`,
      wsKey: group.key,
      name: workspaceName(group.path),
      path: group.path,
      // 工作区头计数含子会话：家数 ≠ 会话数，直接给会话总数更直观
      count: group.families.reduce((sum, family) => sum + family.members.length, 0),
      collapsed: !expanded,
    })
    if (expanded) {
      const { urgent, rest } = splitUrgent(group.families)
      pushUrgent(urgent, `ws:${group.key}`, true)
      pushBuckets(rest, `ws:${group.key}`, true)
    }
  })
  return out
})
</script>

<style scoped>
.session-panel {
  width: 248px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  background: var(--bg-panel);
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  overflow: hidden;
  transition: width 0.25s ease;
}

.session-panel.collapsed {
  width: 56px;
}

.session-head {
  padding: 14px;
  flex-shrink: 0;
}

.new-chat-btn {
  width: 100%;
  border-radius: var(--radius-md);
  /* 用 --primary-grad（两端都按"白字 ≥4.5"收过），别用 --primary→--primary-2：
     后者在浅色下最亮端 #4a94ff 白字只有 3.19 */
  background: var(--primary-grad);
  border: none;
  box-shadow: 0 4px 12px color-mix(in srgb, var(--primary) 25%, transparent);
}

/* 生成中保持禁用（全局 loading 未按会话隔离），但把 EP 的浅灰禁用态
   换成可读的卡片色，避免整行文字发灰看不清。
   theme.css 的禁用桥接选择器带 html 前缀，这里用 !important 才能盖住。
   （会话状态点已单独按 activeRunning 归属显示，不再借用全局 loading。） */
.new-chat-btn.is-disabled,
.new-chat-btn-mini.is-disabled {
  --el-button-disabled-bg-color: var(--bg-card-2) !important;
  --el-button-disabled-text-color: var(--text-2) !important;
  --el-button-disabled-border-color: var(--border) !important;
  background: var(--bg-card-2) !important;
  border: 1px solid var(--border) !important;
  color: var(--text-2) !important;
  opacity: 1;
  box-shadow: none;
}

.session-panel.collapsed .session-head {
  display: flex;
  justify-content: center;
  padding: 14px 0;
}

.session-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  color: var(--text-3);
  font-size: var(--font-sm);
  text-align: center;
  padding: 40px 16px;
}

.session-empty .el-icon {
  color: var(--text-3);
  opacity: 0.55;
  margin-bottom: 2px;
}

.session-empty p {
  margin: 0;
}

.session-empty span {
  font-size: var(--font-xs);
  color: var(--text-3);
  opacity: 0.8;
}

.session-list {
  flex: 1;
  overflow-y: auto;
  padding: 0 10px 10px;
}

/* 时间分组标题 */
.session-group-label {
  padding: 10px 10px 4px;
  font-size: var(--font-2xs);
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--text-3);
}

.session-group-label.in-workspace {
  padding-left: 24px;
}

/* 工作区分组头（可折叠） */
.workspace-group-head {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 8px 10px 4px;
  border: none;
  background: transparent;
  font: inherit;
  text-align: left;
  color: var(--text-2);
  cursor: pointer;
  border-radius: var(--radius-sm);
}

.workspace-group-head:hover {
  background: var(--bg-hover);
}

.workspace-group-head:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: -2px;
}

.ws-chevron {
  flex-shrink: 0;
  color: var(--text-3);
  transition: transform 0.15s ease;
}

.ws-chevron.collapsed {
  transform: rotate(-90deg);
}

.ws-folder {
  flex-shrink: 0;
  color: var(--text-3);
}

.ws-name {
  flex: 1;
  min-width: 0;
  font-size: var(--font-2xs);
  font-weight: 600;
  letter-spacing: 0.03em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ws-count {
  flex-shrink: 0;
  font-size: var(--font-2xs);
  color: var(--text-3);
  background: var(--bg-card-2);
  border-radius: var(--radius-pill);
  padding: 1px 6px;
}

/* 工作区头上的「在此工作区新建对话」 */
.ws-new-chat {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  padding: 0;
  border: none;
  border-radius: var(--radius-xs);
  background: transparent;
  color: var(--text-3);
  cursor: pointer;
  opacity: 0.65;
  transition: color 0.15s, background 0.15s, opacity 0.15s;
}

.ws-new-chat:hover:not(:disabled),
.ws-new-chat:focus-visible:not(:disabled) {
  color: var(--primary-text);
  background: var(--bg-card-2);
  opacity: 1;
  outline: none;
}

.ws-new-chat:disabled {
  opacity: 0.3;
  cursor: not-allowed;
}

.session-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  cursor: pointer;
  transition: background 0.15s;
  margin-bottom: 2px;
}

.session-item:hover {
  background: var(--bg-hover);
}

.session-item.active {
  background: var(--bg-active);
}

/* 选中项：左侧品牌渐变指示条（与全局导航选中态同一视觉语言） */
.session-item.active::before {
  content: '';
  position: absolute;
  left: 1px;
  top: 50%;
  transform: translateY(-50%);
  width: 3px;
  height: 16px;
  border-radius: var(--radius-pill);
  background: var(--primary-grad);
}

.session-info {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 6px;
}

/* 会话树折叠按钮：与叶子行的占位同宽，保证标题左缘对齐 */
.tree-toggle,
.tree-toggle-spacer {
  flex-shrink: 0;
  width: 14px;
  height: 14px;
}

.tree-toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: none;
  border-radius: var(--radius-xs);
  background: transparent;
  color: var(--text-3);
  cursor: pointer;
  transition: transform 0.15s ease, color 0.15s, background 0.15s;
}

.tree-toggle.collapsed {
  transform: rotate(-90deg);
}

.tree-toggle:hover,
.tree-toggle:focus-visible {
  color: var(--primary-text);
  background: var(--bg-hover);
  outline: none;
}

/* 子会话：缩进由行内 paddingLeft 控制，这里只做弱化的层级提示 */
.session-item.is-child .session-title {
  font-size: var(--font-xs);
}

.session-title {
  flex: 1;
  min-width: 0;
  font-size: var(--font-sm);
  color: var(--text-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.session-item.active .session-title {
  color: var(--primary-text);
  font-weight: 600;
}

.session-count {
  flex-shrink: 0;
  font-size: var(--font-2xs);
  color: var(--text-3);
  background: var(--bg-card-2);
  border-radius: var(--radius-pill);
  padding: 1px 6px;
}

.session-actions {
  flex-shrink: 0;
  gap: 2px;
  align-items: center;
}

/* 悬停/键盘聚焦时浮出（不挤压标题宽度）；触屏常显。
   用 opacity + pointer-events 而非 display:none，隐藏时按钮仍可被 Tab 聚焦，
   :focus-within 随即把它显示出来。 */
.session-item .session-actions {
  position: absolute;
  right: 6px;
  top: 50%;
  transform: translateY(-50%);
  display: flex;
  padding: 2px 2px 2px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-card-2);
  box-shadow: -8px 0 10px -6px var(--bg-card-2);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.15s;
}

.session-item:hover .session-actions,
.session-item:focus-within .session-actions {
  opacity: 1;
  pointer-events: auto;
}

.session-item:not(.active):hover .session-actions {
  background: var(--bg-hover);
  box-shadow: -8px 0 10px -6px var(--bg-hover);
}

.session-item.active .session-actions {
  background: var(--bg-active);
  box-shadow: -8px 0 10px -6px var(--bg-active);
}

@media (hover: none) {
  .session-item .session-actions {
    opacity: 1;
    pointer-events: auto;
    background: transparent;
    box-shadow: none;
  }

  .session-item .session-info {
    padding-right: 66px;
  }
}

.session-actions .session-action {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border: none;
  background: transparent;
  padding: 0;
  font: inherit;
  border-radius: var(--radius-xs);
  color: var(--text-3);
  cursor: pointer;
}

.session-actions .session-action:hover {
  color: var(--primary-text);
  background: var(--bg-hover);
}

.session-actions .session-action:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: -1px;
  color: var(--primary-text);
}

/* 键盘可达：会话项（div[role=button]）聚焦时给出可见提示 */
.session-item:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: -2px;
}

.session-foot {
  padding: 10px 14px;
  flex-shrink: 0;
  /* 收起态中间列表缺席（v-if），没有这条会把「展开」按钮顶在栏顶；
     展开态有 flex:1 的列表在前，margin-top:auto 不影响其仍沉底部 */
  margin-top: auto;
}

/* 会话搜索框：紧贴「新建对话」 */
.session-search {
  margin-top: 8px;
}

/* 注意力筛选 chips（全部 / 运行中 / 等待确认） */
.session-filters {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-top: 8px;
  flex-wrap: wrap;
}

.session-filter-chip {
  flex: 1 1 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 3px 6px;
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--text-3);
  font: inherit;
  font-size: var(--font-2xs);
  white-space: nowrap;
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s, color 0.15s;
}

.session-filter-chip:hover {
  border-color: color-mix(in srgb, var(--primary) 45%, var(--border));
  color: var(--text-2);
}

.session-filter-chip.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-text);
  font-weight: 600;
}

.filter-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: none;
  background: var(--text-3);
}

.session-filter-chip.filter-running .filter-dot {
  background: var(--primary);
}

.session-filter-chip.filter-waiting .filter-dot {
  background: var(--warning);
}

.session-filter-chip.filter-waiting:not(.active) {
  color: var(--warning-text);
  border-color: color-mix(in srgb, var(--warning) 40%, var(--border));
}

.session-filter-chip.filter-waiting .filter-count {
  color: var(--warning-text);
}

.filter-count {
  font-variant-numeric: tabular-nums;
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.session-filter-chip.active .filter-count {
  color: inherit;
}

.filter-reset {
  margin-top: 4px;
  padding: 3px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--bg-card);
  color: var(--primary-text);
  font: inherit;
  font-size: var(--font-2xs);
  cursor: pointer;
}

.filter-reset:hover {
  border-color: var(--primary);
  background: var(--primary-soft);
}

.filter-empty {
  padding: 28px 16px;
}

/* 搜索结果：标题 + 命中片段 + 工作区/命中数 */
.search-summary {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px 2px;
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.search-summary-query {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-2);
  font-weight: 600;
}

.search-hint {
  padding: 10px;
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.search-empty {
  padding: 28px 16px;
}

.search-hit {
  align-items: flex-start;
}

/* 搜索行里的状态点与标题首行对齐（点由子组件渲染） */
.search-hit :deep(.session-status-dot) {
  margin-top: 4px;
}

.search-hit-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.search-hit .session-title {
  flex: none;
  width: 100%;
  white-space: normal;
  line-height: 1.45;
  word-break: break-word;
}

.search-snippet {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  font-size: var(--font-2xs);
  line-height: 1.5;
  color: var(--text-3);
  word-break: break-word;
}

.search-meta {
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.search-hit .hit {
  color: var(--primary-text);
  font-weight: 600;
  background: var(--primary-soft);
  border-radius: 2px;
}

/* 置顶标记：不 hover 也可见（操作区的星标按钮 hover 才出） */
.pin-mark {
  flex-shrink: 0;
  color: var(--warning-text);
}

/* fork 来源标记：提示"这条会话是从别的会话分支出来的" */
.fork-mark {
  flex-shrink: 0;
  color: var(--text-3);
}

/* 交接子会话标记：fork 用图标，交接用文字徽标（含父会话号，一眼可辨） */
.handoff-mark {
  flex-shrink: 0;
  max-width: 96px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 0 4px;
  border-radius: 3px;
  background: var(--bg-hover);
  color: var(--text-3);
  font-size: var(--font-2xs);
  line-height: 14px;
}

.panel-toggle {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 30px;
  border: none;
  background: transparent;
  padding: 0;
  font: inherit;
  border-radius: var(--radius-sm);
  color: var(--text-3);
  cursor: pointer;
  transition: background 0.15s;
}

.panel-toggle:hover {
  background: var(--bg-hover);
}

/* ==================== B3 会话管理：排序 / 批量 / 归档 ==================== */
.session-toolbar {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-top: 8px;
}

.session-sort-select {
  flex: 1 1 auto;
  min-width: 0;
}

.session-tool-btn {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 4px 7px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-2);
  font-size: var(--font-2xs);
  line-height: 1.2;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s, color 0.15s, border-color 0.15s;
}

.session-tool-btn:hover {
  background: var(--bg-hover);
  color: var(--primary-text);
}

.session-tool-btn.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-text);
  font-weight: 600;
}

.session-tool-btn:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.tool-count {
  padding: 0 4px;
  border-radius: var(--radius-pill);
  background: var(--bg-card-2);
  color: var(--text-3);
  font-size: var(--font-2xs);
}

.session-batch-bar {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px 8px;
  border-bottom: 1px dashed var(--border);
  font-size: var(--font-2xs);
  color: var(--text-2);
}

.batch-count {
  white-space: nowrap;
}

.batch-spacer {
  flex: 1 1 auto;
}

.session-batch-btn {
  flex-shrink: 0;
  padding: 4px 9px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-card-2);
  color: var(--text-1);
  font-size: var(--font-2xs);
  cursor: pointer;
}

.session-batch-btn:hover:not(:disabled) {
  border-color: var(--primary);
  color: var(--primary-text);
}

.session-batch-btn.danger {
  color: var(--danger-text);
  border-color: var(--danger-border);
}

.session-batch-btn.danger:hover:not(:disabled) {
  background: var(--danger-bg);
  border-color: var(--danger-border);
  color: var(--danger-text);
}

.session-batch-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.session-item.is-selected {
  background: var(--primary-soft);
}

.batch-check {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  padding: 0;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-xs);
  background: var(--bg-panel);
  color: var(--text-on-brand);
  cursor: pointer;
}

.batch-check.checked {
  border-color: var(--primary);
  background: var(--primary-grad);
}

.batch-check:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.session-item.batch-selecting .session-info {
  padding-right: 0;
}

.archive-head {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 14px 8px;
}

.archive-back {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 6px;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-2);
  font-size: var(--font-xs);
  cursor: pointer;
}

.archive-back:hover {
  background: var(--bg-hover);
  color: var(--primary-text);
}

.archive-back:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.archive-count {
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.session-item.archived-item {
  cursor: default;
  background: var(--bg-card-2);
}

.session-item.archived-item .session-title {
  color: var(--text-2);
}

.archived-actions {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 4px;
}

.archived-btn {
  padding: 2px 6px;
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  background: var(--bg-panel);
  color: var(--text-2);
  font-size: var(--font-2xs);
  cursor: pointer;
}

.archived-btn:hover {
  border-color: var(--primary);
  color: var(--primary-text);
}

.archived-btn.danger:hover {
  border-color: var(--danger-border);
  background: var(--danger-bg);
  color: var(--danger-text);
}

.archived-btn:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

/* 响应式（随侧栏一起搬来；1024px 断点的 .chat-header 规则留在 ChatView） */
@media (max-width: 1440px) {
  .session-panel {
    width: 208px;
  }
}

@media (max-width: 1024px) {
  /* 会话栏改抽屉：展开时浮层覆盖，收起时保持 56px 竖条 */
  .session-panel:not(.collapsed) {
    position: fixed;
    left: 12px;
    top: 12px;
    bottom: 12px;
    z-index: var(--z-overlay);
    width: 258px;
    box-shadow: var(--shadow-modal);
  }
}

/* 右键/拖拽分组增强 */
.workspace-group-head.drop-target {
  border-color: var(--primary);
  background: var(--bg-active);
  color: var(--primary-text);
}

.session-item.is-dragging {
  opacity: 0.45;
}

.ws-default-drop {
  margin: 6px 10px 10px;
  padding: 8px 10px;
  border: 1px dashed var(--border);
  border-radius: var(--radius-sm);
  color: var(--text-3);
  font-size: var(--font-2xs);
  text-align: center;
}

.ws-default-drop.active {
  border-color: var(--primary);
  background: var(--bg-active);
  color: var(--primary-text);
}
</style>
