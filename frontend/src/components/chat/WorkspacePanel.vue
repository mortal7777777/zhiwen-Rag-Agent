<template>
  <aside ref="panelEl" class="chat-inspector" aria-label="会话面板">
    <header class="inspector-head">
      <span class="inspector-title">{{ detailRun ? '工具详情' : '会话面板' }}</span>
      <span v-if="!detailRun" class="inspector-meta">{{ messageCount }} 条消息</span>
    </header>

    <!-- 详情模式：点击聊天或工具轨迹里的条目后，整块面板让给完整内容 -->
    <div v-if="detailRun" class="inspector-body">
      <div class="inspector-scroll">
        <InspectorToolDetail :run="detailRun" @back="emit('close-detail')" />
      </div>
    </div>

    <template v-else>
      <section class="inspector-summary">
        <button
          type="button"
          class="inspector-ws"
          title="点击切换工作区；右键重命名 / 复制路径 / 在资源管理器中打开"
          @click="emit('change-workspace')"
          @contextmenu.prevent.stop="openWorkspaceMenu"
        >
          <el-icon class="inspector-ws-icon" :size="13"><FolderOpened /></el-icon>
          <span class="inspector-ws-name">{{ workspaceName }}</span>
          <span v-if="workspace" class="inspector-ws-path" :title="workspace">{{ workspace }}</span>
        </button>
        <!-- 工作区信任：未信任只读/逐次确认，且 Git 信息与撤销改动不可用 -->
        <div v-if="workspace && !workspaceTrustKnown" class="inspector-git">
          <span class="git-muted">读取工作区状态…</span>
        </div>
        <div v-else-if="workspace && !workspaceTrusted" class="inspector-trust">
          <span class="inspector-trust-text">
            尚未信任该工作区：Agent 仅可只读，写文件与命令需逐次确认；Git 信息与撤销改动不可用。
          </span>
          <el-button
            size="small"
            type="primary"
            plain
            @click="emit('trust-workspace', workspace)"
          >
            信任此工作区
          </el-button>
        </div>
        <!-- 项目分支：工作区（project_dir）的 Git 分支 / 脏状态 / 最近提交 -->
        <div
          v-else-if="workspace"
          class="inspector-git"
          :title="gitTooltip || undefined"
        >
          <template v-if="gitLoading && !gitInfo">
            <span class="git-muted">读取项目分支…</span>
          </template>
          <template v-else-if="gitError">
            <span class="git-muted git-warn">{{ gitError }}</span>
          </template>
          <template v-else-if="gitInfo">
            <template v-if="gitInfo.is_git">
              <el-icon class="git-icon" :size="12"><Share /></el-icon>
              <span class="git-branch">{{ gitBranchText }}</span>
              <span v-if="gitInfo.detached" class="git-tag">detached</span>
              <span v-if="gitDirtyTotal" class="git-dirty">● {{ gitDirtyTotal }} 处改动</span>
              <span v-else class="git-clean">干净</span>
              <span v-if="gitAhead || gitBehind" class="git-sync">
                ↑{{ gitAhead }} ↓{{ gitBehind }}
              </span>
              <span v-if="gitInfo.commit" class="git-commit">{{ gitInfo.commit }}</span>
            </template>
            <span v-else-if="gitInfo.exists === false" class="git-muted git-warn">
              工作区目录不存在
            </span>
            <span v-else class="git-muted">非 Git 仓库</span>
          </template>
        </div>
        <div class="inspector-tags">
          <el-tag size="small" effect="plain">{{ templateName }}</el-tag>
          <el-tag v-if="promptTag" size="small" :type="promptTag.type">
            {{ promptTag.text }}
          </el-tag>
          <el-tag
            v-if="session?.forked_from_conversation_id"
            size="small"
            type="info"
            effect="plain"
          >
            分支会话
          </el-tag>
          <el-tag
            v-if="session?.handoff_kind === 'task'"
            size="small"
            type="info"
            effect="plain"
          >
            交接子会话
          </el-tag>
        </div>
      </section>

      <!-- 分区折叠：空分区不出现；运行中出现数据时自动展开 -->
      <div class="inspector-body">
        <div class="inspector-scroll">
          <InspectorSection
            title="上下文"
            :icon="Histogram"
            :open="open.context"
            data-section="context"
            @toggle="toggleSection('context')"
          >
            <InspectorContext
              :stats="stats"
              :loading="contextLoading"
              :error="contextError"
              :compacting="compacting"
              :auto-compact-saving="autoCompactSaving"
              :context-window-saving="contextWindowSaving"
              :running="running"
              @refresh="emit('refresh-context')"
              @compact="emit('compact')"
              @auto-compact="emit('auto-compact', $event)"
              @context-window="emit('context-window', $event)"
            />
          </InspectorSection>

          <InspectorSection
            v-if="planCount"
            title="计划与任务"
            :icon="List"
            :count="planCount"
            :live="running && (plan.length > 0 || todos.length > 0)"
            :open="open.plan"
            @toggle="toggleSection('plan')"
          >
            <InspectorPlan
              :plan="plan"
              :todos="todos"
              :plan-done="planDone"
              :plan-total="planTotal"
              :running="running"
              :history-plan="historyPlan"
            />
          </InspectorSection>

          <InspectorSection
            v-if="toolRuns.length"
            title="工具轨迹"
            :icon="Tools"
            :count="toolRuns.length"
            :live="running"
            :open="open.tools"
            @toggle="toggleSection('tools')"
          >
            <InspectorTools
              :messages="messages"
              :running="running"
              @open-detail="emit('open-detail', $event)"
            />
          </InspectorSection>

          <InspectorSection
            v-if="subagents.length"
            title="子代理运行"
            :icon="Connection"
            :count="subagents.length"
            :live="running"
            :open="open.subagents"
            @toggle="toggleSection('subagents')"
          >
            <InspectorSubagents :messages="messages" :run-id="runId" :running="running" />
          </InspectorSection>

          <InspectorSection
            v-if="artifacts.length"
            title="输出产物"
            :icon="Document"
            :count="artifacts.length"
            :open="open.outputs"
            @toggle="toggleSection('outputs')"
          >
            <InspectorOutputs :messages="messages" :workspace="workspace" />
          </InspectorSection>

          <InspectorSection
            v-if="changes.length"
            title="文件变更"
            :icon="EditPen"
            :count="changes.length"
            :open="open.changes"
            @toggle="toggleSection('changes')"
          >
            <InspectorChanges
              :messages="messages"
              :workspace="workspace"
              @undone="emit('changes-undone', $event)"
            />
          </InspectorSection>
        </div>
      </div>
    </template>
  </aside>
</template>

<script setup>
/**
 * 右侧会话面板：Claude 桌面端式分区折叠。
 * 上下文常驻；计划/工具/子代理/产出/变更按数据是否出现动态显示，
 * 运行中出现新数据时自动展开；点击分区头展开/收起并记忆状态。
 * 详情模式展示单个工具调用的完整内容（由 ChatView 选中条目进入）。
 */
import { computed, nextTick, reactive, ref, watch } from 'vue'
import {
  Connection,
  Document,
  EditPen,
  FolderOpened,
  Histogram,
  List,
  Share,
  Tools,
} from '@element-plus/icons-vue'
import InspectorChanges from './inspector/InspectorChanges.vue'
import InspectorContext from './inspector/InspectorContext.vue'
import InspectorOutputs from './inspector/InspectorOutputs.vue'
import InspectorPlan from './inspector/InspectorPlan.vue'
import InspectorSection from './inspector/InspectorSection.vue'
import InspectorSubagents from './inspector/InspectorSubagents.vue'
import InspectorToolDetail from './inspector/InspectorToolDetail.vue'
import InspectorTools from './inspector/InspectorTools.vue'
import { copyText, openContextMenu } from '../../utils/contextMenu.js'
import { openDirectoryInExplorer } from '../../composables/useDesktopFiles.js'
import {
  deriveArtifacts,
  deriveChanges,
  deriveSubagents,
  flattenToolRuns,
  normalizeRunEntry,
} from '../../composables/useInspectorModel'
import { listRuns } from '../../api'

const props = defineProps({
  session: { type: Object, default: null },
  workspace: { type: String, default: '' },
  workspaceName: { type: String, default: '默认工作区' },
  workspaceTrusted: { type: Boolean, default: true },
  workspaceTrustKnown: { type: Boolean, default: true },
  workspaceTrustRequired: { type: Boolean, default: true },
  templateName: { type: String, default: '默认模板' },
  promptTag: { type: Object, default: null },
  messageCount: { type: Number, default: 0 },
  messages: { type: Array, default: () => [] },
  activeId: { type: [Number, String], default: null },
  loading: { type: Boolean, default: false },
  plan: { type: Array, default: () => [] },
  todos: { type: Array, default: () => [] },
  planDone: { type: Number, default: null },
  planTotal: { type: Number, default: null },
  running: { type: Boolean, default: false },
  // 当前流式运行 id（子代理卡片取消按钮用）
  runId: { type: String, default: '' },
  stats: { type: Object, default: null },
  contextLoading: { type: Boolean, default: false },
  contextError: { type: String, default: '' },
  compacting: { type: Boolean, default: false },
  autoCompactSaving: { type: Boolean, default: false },
  contextWindowSaving: { type: Boolean, default: false },
  // 工作区 Git 信息（由 ChatView 的 useWorkspaceInfo 注入）
  gitInfo: { type: Object, default: null },
  gitLoading: { type: Boolean, default: false },
  gitError: { type: String, default: '' },
  detail: { type: Object, default: null },
})
const emit = defineEmits([
  'change-workspace',
  'rename-workspace',
  'trust-workspace',
  'untrust-workspace',
  'refresh-context',
  'compact',
  'auto-compact',
  'context-window',
  'open-detail',
  'close-detail',
  'changes-undone',
])

const panelEl = ref(null)

const SECTIONS_KEY = 'rag_inspector_sections'
const SECTION_KEYS = ['context', 'plan', 'tools', 'subagents', 'outputs', 'changes']
const SECTION_DEFAULTS = {
  context: true,
  plan: true,
  tools: true,
  subagents: false,
  outputs: false,
  changes: true,
}

function readSections() {
  try {
    const saved = JSON.parse(localStorage.getItem(SECTIONS_KEY) || '{}')
    const out = {}
    for (const key of SECTION_KEYS) {
      if (typeof saved[key] === 'boolean') out[key] = saved[key]
    }
    return out
  } catch {
    return {}
  }
}

const open = reactive({ ...SECTION_DEFAULTS, ...readSections() })

function persistSections() {
  try {
    localStorage.setItem(SECTIONS_KEY, JSON.stringify({ ...open }))
  } catch {
    // ignore
  }
}

function toggleSection(key) {
  if (!(key in open)) return
  open[key] = !open[key]
  persistSections()
}

/** 供 ChatView 打开指定分区（如计划/上下文）；scroll=true 时滚到该分区。 */
function openSection(key, { scroll = false } = {}) {
  if (!(key in open)) return
  open[key] = true
  persistSections()
  if (!scroll) return
  nextTick(() => {
    try {
      panelEl.value
        ?.querySelector(`[data-section="${key}"]`)
        ?.scrollIntoView({ block: 'start', behavior: 'smooth' })
    } catch {
      // 滚动失败不影响展开
    }
  })
}

const detailRun = computed(() => (props.detail ? normalizeRunEntry(props.detail) : null))

// ---------------- 项目分支（Git 信息展示） ----------------
/** 工作区右键菜单：重命名正式名称 / 复制名称路径 / 在资源管理器中打开 / 切换 */
function openWorkspaceMenu(event) {
  const path = String(props.workspace || '').trim()
  const name = String(props.workspaceName || '').trim() || '默认工作区'
  const items = []
  if (path) {
    items.push(
      { label: '重命名工作区…', action: () => emit('rename-workspace', path) },
      { label: '复制工作区名称', action: () => copyText(name, '已复制名称') },
      { label: '复制工作区路径', action: () => copyText(path, '已复制路径') },
    )
    if (props.workspaceTrustRequired && props.workspaceTrustKnown) {
      if (!props.workspaceTrusted) {
        items.push({ label: '信任此工作区', action: () => emit('trust-workspace', path) })
      } else {
        items.push({
          label: '撤销工作区信任…',
          action: () => emit('untrust-workspace', path),
        })
      }
    }
    items.push(
      { divider: true },
      { label: '在资源管理器中打开', action: () => openDirectoryInExplorer(path) },
    )
  } else {
    items.push({ label: '复制工作区名称', action: () => copyText(name, '已复制名称') })
  }
  items.push(
    { divider: true },
    { label: '切换工作区…', action: () => emit('change-workspace') },
  )
  openContextMenu(event, items, { title: name })
}

const git = computed(() => props.gitInfo || null)
const gitBranchText = computed(() => {
  const info = git.value
  if (!info) return ''
  if (info.branch) return info.branch
  if (info.detached) return info.commit ? `detached @ ${info.commit}` : 'detached'
  return 'HEAD'
})
const gitDirtyTotal = computed(() => Number(git.value?.dirty?.total || 0))
const gitAhead = computed(() => Number(git.value?.ahead || 0))
const gitBehind = computed(() => Number(git.value?.behind || 0))
const gitTooltip = computed(() => {
  const info = git.value
  if (!info?.is_git) return ''
  const parts = []
  if (info.branch) {
    parts.push(`分支 ${info.branch}${info.detached ? '（detached HEAD）' : ''}`)
  } else if (info.detached) {
    parts.push('detached HEAD')
  }
  if (info.root) parts.push(`仓库 ${info.root}`)
  if (info.upstream) {
    const ab =
      gitAhead.value || gitBehind.value
        ? `（领先 ${gitAhead.value}，落后 ${gitBehind.value}）`
        : ''
    parts.push(`上游 ${info.upstream}${ab}`)
  }
  const dirty = info.dirty || {}
  if (dirty.total) {
    parts.push(
      `已暂存 ${dirty.staged || 0} · 未暂存 ${dirty.unstaged || 0} · 未跟踪 ${dirty.untracked || 0}` +
        (dirty.unmerged ? ` · 冲突 ${dirty.unmerged}` : ''),
    )
  } else {
    parts.push('工作区干净')
  }
  if (info.commit) {
    const at = String(info.commit_at || '').slice(0, 16).replace('T', ' ')
    parts.push(
      `最近提交 ${info.commit}${info.commit_subject ? ` ${info.commit_subject}` : ''}${
        at ? `（${at}）` : ''
      }`,
    )
  }
  return parts.join(' · ')
})

const toolRuns = computed(() => flattenToolRuns(props.messages))
const subagents = computed(() => deriveSubagents(props.messages))
const artifacts = computed(() => deriveArtifacts(props.messages))
const changes = computed(() => deriveChanges(props.messages))

// 历史计划从最近一次运行记录读取（流式期间优先用实时 plan）
const historyPlan = ref([])
let planReqId = 0

async function loadHistoryPlan(id) {
  const reqId = ++planReqId
  try {
    const runs = await listRuns({ conversation_id: id, limit: 1 })
    // 拉取期间可能已切走会话/又跑完一轮：旧响应不能落到当前会话上
    if (reqId !== planReqId || props.activeId !== id) return
    const plan = Array.isArray(runs) && Array.isArray(runs[0]?.plan) ? runs[0].plan : []
    historyPlan.value = plan
  } catch {
    if (reqId === planReqId && props.activeId === id) historyPlan.value = []
  }
}

watch(
  () => props.activeId,
  (id) => {
    historyPlan.value = []
    if (id == null) {
      planReqId += 1
      return
    }
    loadHistoryPlan(id)
  },
  { immediate: true },
)

// 一轮跑完（运行态 true→false）后补拉最新运行计划：旧实现只看 activeId，
// 同一会话新跑出的计划一直显示上一次的。
watch(
  () => props.running,
  (now, prev) => {
    if (prev && !now && props.activeId != null) loadHistoryPlan(props.activeId)
  },
)

const planCount = computed(() => {
  const steps = props.plan.length ? props.plan : historyPlan.value
  return props.todos.length || steps.length
})

const available = computed(() => ({
  context: true,
  plan: planCount.value > 0,
  tools: toolRuns.value.length > 0,
  subagents: subagents.value.length > 0,
  outputs: artifacts.value.length > 0,
  changes: changes.value.length > 0,
}))
let prevAvailable = { ...available.value }

// 只在运行中出现新数据时自动展开：加载历史/切会话不覆盖用户的折叠状态
watch(
  available,
  (now) => {
    if (props.running) {
      for (const key of SECTION_KEYS) {
        if (key !== 'context' && now[key] && !prevAvailable[key]) open[key] = true
      }
    }
    prevAvailable = { ...now }
  },
  { deep: true },
)

watch(
  () => props.activeId,
  () => {
    prevAvailable = { ...available.value }
  },
)

defineExpose({ openSection })
</script>
