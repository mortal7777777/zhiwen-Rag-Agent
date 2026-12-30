<template>
  <!-- locale 从全局 app.use(ElementPlus) 迁来（按需引入后组件级配置） -->
  <el-config-provider :locale="zhCn">
    <div class="app-shell">
    <!-- 桌面客户端：隐藏式标题栏下的品牌条（原生窗口按钮叠加在右侧） -->
    <header v-if="isDesktopShell" class="desktop-titlebar" aria-label="应用标题栏">
      <span class="dtb-mark">知</span>
      <span class="dtb-name">知问 ZhiWen</span>
    </header>
    <!-- 窄屏移动壳：顶栏 + 抽屉导航（仅 ≤768px 显示） -->
    <header class="mobile-topbar" aria-label="移动端导航栏">
      <button
        type="button"
        class="mobile-nav-toggle"
        aria-label="打开导航菜单"
        aria-controls="app-nav-aside"
        :aria-expanded="mobileNavOpen ? 'true' : 'false'"
        @click="mobileNavOpen = !mobileNavOpen"
      >
        <el-icon :size="18">
          <Fold v-if="mobileNavOpen" />
          <Expand v-else />
        </el-icon>
      </button>
      <span class="mobile-topbar-brand">知问智库</span>
      <button
        type="button"
        class="mobile-topbar-settings"
        aria-label="打开设置"
        title="设置"
        @click="settingsVisible = true"
      >
        <el-icon :size="18"><Setting /></el-icon>
      </button>
    </header>
    <div
      v-if="mobileNavOpen"
      class="mobile-nav-backdrop"
      @click="mobileNavOpen = false"
    ></div>
    <!-- 启动状态横幅：核心已可用，OpenSearch / 知识库仍在后台启动时提示进度 -->
    <div
      v-if="startupBanner.visible"
      class="startup-banner"
      :class="`is-${startupBanner.tone}`"
      role="status"
      aria-live="polite"
    >
      <span v-if="startupBanner.busy" class="startup-spinner" aria-hidden="true"></span>
      <el-icon v-else :size="15"><WarningFilled /></el-icon>
      <span class="startup-banner-text">{{ startupBanner.text }}</span>
      <button
        v-if="!startupBanner.busy"
        type="button"
        class="startup-banner-close"
        aria-label="关闭提示"
        @click="dismissStartupBanner"
      >
        ×
      </button>
    </div>
    <el-container class="app-container">
    <!-- 左侧全局导航（可折叠） -->
    <!-- 收起态的左边缘感应条：鼠标移上来把整列悬浮出来 -->
    <div class="aside-peek" aria-hidden="true" @mouseenter="onPeekEnter"></div>
    <el-aside
      id="app-nav-aside"
      width="212px"
      :class="['app-aside', { 'mobile-open': mobileNavOpen }]"
      :inert="isMobile && !mobileNavOpen ? '' : undefined"
      @mouseleave="onAsideLeave"
      @click="onMobileAsideClick"
    >
      <button type="button" class="logo" aria-label="回到知问首页" @click="$router.push('/')">
        <div class="logo-mark">
          <el-icon :size="20"><component :is="logoIcon" /></el-icon>
        </div>
        <transition name="fade">
          <span v-if="!navCollapsed" class="logo-text">知问智库</span>
        </transition>
      </button>

      <!-- 不用 el-menu 的 collapse：折叠只改侧栏宽度（即时），菜单 DOM/内宽保持
           不变并由侧栏裁切——避免每次展开/收起整棵菜单重渲染（约 100ms 长任务）。
           收起态靠 title 提供原生悬浮提示。 -->
      <!-- 图标随布局切换（见 NAV_ICONS）：导轨偏线性、浮岛偏方块、顶栏偏实心 -->
      <el-menu :default-active="$route.path" router class="app-menu">
        <el-menu-item
          v-for="item in navRoutes"
          :key="item.path"
          :index="item.path"
          :title="navCollapsed || layoutMode === 'rail' ? item.title : undefined"
        >
          <el-icon :size="18"><component :is="navIcons[item.key]" /></el-icon>
          <template #title><span class="menu-title">{{ item.label }}</span></template>
        </el-menu-item>
      </el-menu>

      <!-- 单列布局（Claude/Hermes）：会话列表由 ChatView 传送进来，与导航同列 -->
      <!-- 插槽常驻：打开"合并"时 Teleport 的目标必须已经在 DOM 里，
           否则同一次更新里创建目标 + 传送会失败，会话列表要手动刷新才出现 -->
      <div
        id="nav-session-slot"
        class="nav-session-slot"
        :class="{ 'is-off': !singleColumn }"
      ></div>

      <div class="aside-footer">
        <el-tooltip :show-after="1000" content="设置" placement="right" :hide-after="800">
          <button
            type="button"
            class="collapse-btn"
            aria-label="打开设置"
            @click="settingsVisible = true"
          >
            <el-icon :size="18"><Setting /></el-icon>
          </button>
        </el-tooltip>
        <!-- 非对话页没有 chat-header，把 固定/收起 侧栏 放到设置旁边 -->
        <el-tooltip :show-after="1000"
          v-if="!isChatRoute"
          :content="sidebarCollapsed ? '固定侧栏' : '收起侧栏'"
          placement="right"
          :hide-after="800"
        >
          <button
            type="button"
            class="collapse-btn sidebar-pin"
            :class="{ floating: sidebarCollapsed }"
            :aria-label="sidebarCollapsed ? '固定侧栏' : '收起侧栏'"
            @click="toggleSidebarCollapsed"
          >
            <el-icon :size="18">
              <Expand v-if="sidebarCollapsed" />
              <Fold v-else />
            </el-icon>
          </button>
        </el-tooltip>
      </div>
    </el-aside>

    <!-- 拖动调宽：写 --nav-width，各布局用各自 min/max 限幅。
         导轨/顶栏布局的导航宽度由 CSS 固定（76px / 60px），拖拽条只会多出一条
         无效竖线，直接不渲染。 -->
    <ResizeHandle
      v-if="layoutMode !== 'rail' && layoutMode !== 'topbar'"
      var-name="--nav-width"
      :min="navWidthMin"
      :max="navWidthMax"
      store-key="rag_nav_width"
      label="拖动调整侧栏宽度"
    />

    <el-main class="app-main">
      <router-view v-slot="{ Component }">
        <transition name="page" mode="out-in">
          <keep-alive :include="keepAliveViews">
            <component :is="Component" />
          </keep-alive>
        </transition>
      </router-view>
    </el-main>

    <!-- 文档查看器：全应用唯一实例（跨路由共享 → 悬浮书图标永远指向最后打开的书） -->
    <DocumentViewer ref="docViewerRef" @ask-selection="onViewerAskSelection" />

    <!-- 桌面端本地文件预览：全局唯一实例，供正文文件引用使用 -->
    <DesktopFilePreview />

    <!-- ================= 设置：居中圆角卡片 + 背景模糊 ================= -->
    <el-dialog
      v-model="settingsVisible"
      class="settings-dialog"
      modal-class="settings-modal"
      width="min(940px, calc(100vw - 32px))"
      align-center
      :show-close="false"
      :before-close="handleSettingsBeforeClose"
      append-to-body
    >
      <div class="settings-card">
        <!-- 顶部横向导航 -->
        <header class="settings-topbar">
          <div class="settings-brand">
            <div class="brand-mark">
              <el-icon :size="16"><Setting /></el-icon>
            </div>
            <span class="brand-title">设置</span>
            <span class="settings-env-badge" :title="settingsEnvTitle">
              {{ isDesktopShell ? '桌面端' : '网页版' }}
            </span>
          </div>
          <nav class="settings-tabs">
            <button
              v-for="item in visibleNavItems"
              :key="item.key"
              type="button"
              :class="['settings-tab', { active: activeTab === item.key }]"
              :aria-current="activeTab === item.key ? 'true' : null"
              :aria-label="isDirtyTab(item.key) ? `${item.label}（有未保存修改）` : undefined"
              @click="activeTab = item.key"
            >
              <el-tooltip :show-after="1000" :content="item.desc" placement="bottom" :offset="6" :hide-after="800">
                <span class="settings-tab-inner">
                  <el-icon :size="15"><component :is="item.icon" /></el-icon>
                  <span>{{ item.label }}</span>
                  <span
                    v-if="isDirtyTab(item.key)"
                    class="settings-tab-dot"
                    aria-hidden="true"
                  ></span>
                </span>
              </el-tooltip>
            </button>
          </nav>
          <el-button
            circle
            text
            class="settings-close"
            aria-label="关闭设置"
            title="关闭设置"
            @click="requestCloseSettings"
          >
            <el-icon :size="16"><Close /></el-icon>
          </el-button>

          <!-- 搜索：放在导航列最下方 -->
          <div class="settings-toolbar">
          <div class="settings-search-wrap">
            <el-input
              v-model="settingsSearch"
              size="small"
              clearable
              :prefix-icon="Search"
              class="settings-search-input"
              placeholder="搜索设置项（温度 / OCR / 白名单）"
              title="搜索设置项（如：温度 / OCR / 白名单）"
              aria-label="搜索设置项"
              @focus="onSettingsSearchFocus"
              @input="runSettingsSearch"
              @clear="runSettingsSearch"
              @keydown.enter.prevent="pickSettingsMatch(settingsMatches[0])"
              @keydown.esc.stop="closeSettingsSearch"
            />
            <div
              v-if="settingsSearchFocused && settingsSearch.trim()"
              class="settings-search-results"
              role="listbox"
              aria-label="设置搜索结果"
            >
              <button
                v-for="match in settingsMatches"
                :key="match.id"
                type="button"
                class="settings-search-hit"
                @mousedown.prevent="pickSettingsMatch(match)"
              >
                <span class="settings-search-pane">{{ match.paneLabel }}</span>
                <span class="settings-search-label">{{ match.label }}</span>
                <span class="settings-search-snippet">{{ truncateSnippet(match.text, settingsSearch) }}</span>
              </button>
              <div v-if="!settingsMatches.length" class="settings-search-empty">
                没有匹配的设置项（试试更短的关键词）
              </div>
            </div>
          </div>
          </div>
        </header>

        <!-- 右侧内容 -->
        <main ref="settingsContentRef" class="settings-content">
          <!-- ============ 外观 ============ -->
          <AppearancePane v-show="activeTab === 'appearance'" data-pane="appearance" />

          <!-- ============ 模型与供应商 ============ -->
          <ModelSettingsPane v-show="activeTab === 'models'" data-pane="models" />

          <!-- ============ 技能 ============ -->
          <SkillsPane v-show="activeTab === 'skills'" data-pane="skills" />

          <!-- ============ 工具与审批（含审批与安全、联网搜索子页签） ============ -->
          <ToolsPane v-show="activeTab === 'tools'" data-pane="tools" />

          <!-- ============ 知识库（随知识库扩展启用；检索参数 / 嵌入重排 / 文档解析） ============ -->
          <KnowledgePane v-if="kbCapabilityOn" v-show="activeTab === 'knowledge'" data-pane="knowledge" />

          <!-- ============ 上下文与记忆 ============ -->
          <MemoryPane v-show="activeTab === 'memory'" data-pane="memory" />

          <!-- ============ 扩展 ============ -->
          <ExtensionsPane v-show="activeTab === 'extensions'" data-pane="extensions" />

          <!-- ============ 系统与维护 ============ -->
          <MaintenancePane v-show="activeTab === 'maintenance'" data-pane="maintenance" />

          <!-- ============ 应用设置（桌面客户端专属） ============ -->
          <DesktopPane v-show="activeTab === 'desktop'" data-pane="desktop" />
        </main>

        <!-- 未保存修改仅在关闭设置（含刷新/关闭页面）时提醒，不再常驻底栏；
             共享表单只给实际改动字段所在页签亮圆点 -->
      </div>
    </el-dialog>

    <!-- 更新后首次启动 What's New（C1） -->
    <WhatsNewDialog v-model="whatsNewOpen" :entry="whatsNewEntry" @dismiss="dismissWhatsNew" />
    <ContextMenu />
    </el-container>
    </div>
  </el-config-provider>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { seedChat } from './composables/useChatSeed'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import {
  Aim,
  Brush,
  ChatDotRound,
  ChatDotSquare,
  ChatLineRound,
  ChatRound,
  Close,
  Collection,
  Comment,
  Compass,
  Connection,
  Cpu,
  DataAnalysis,
  DataBoard,
  DataLine,
  Document,
  Edit,
  EditPen,
  Expand,
  Files,
  Fold,
  Folder,
  FolderAdd,
  FolderOpened,
  Grid,
  Histogram,
  MagicStick,
  Management,
  Memo,
  Monitor,
  MessageBox,
  Notebook,
  Operation,
  PieChart,
  Search,
  Setting,
  Star,
  Sunny,
  Tickets,
  TrendCharts,
  WarningFilled,
} from '@element-plus/icons-vue'

// 桌面客户端（preload-main 注入 window.zhiwenShell）：渲染品牌标题条
const isDesktopShell = typeof window !== 'undefined' && !!window.zhiwenShell
import { getSettings } from './api'
import AppearancePane from './components/settings/AppearancePane.vue'
import DocumentViewer from './components/DocumentViewer.vue'
import DesktopFilePreview from './components/DesktopFilePreview.vue'
import WhatsNewDialog from './components/WhatsNewDialog.vue'
import changelogRaw from '../../CHANGELOG.md?raw'
import {
  markWhatsNewSeen,
  normalizeVersion,
  resolveWhatsNewEntry,
  shouldShowWhatsNew,
} from './utils/whatsNew.js'
import { desktopShell } from './utils/desktopShell.js'
import { settingsTabHasDirtyField } from './utils/settingsDirty.js'
import client from './api/client.js'
import KnowledgePane from './components/settings/KnowledgePane.vue'
import MemoryPane from './components/settings/MemoryPane.vue'
import ContextMenu from './components/ContextMenu.vue'
import MaintenancePane from './components/settings/MaintenancePane.vue'
import DesktopPane from './components/settings/DesktopPane.vue'
import ToolsPane from './components/settings/ToolsPane.vue'
import ModelSettingsPane from './components/settings/ModelSettingsPane.vue'
import SkillsPane from './components/settings/SkillsPane.vue'
import ResizeHandle from './components/ResizeHandle.vue'
import { useRoute, useRouter } from 'vue-router'
import ExtensionsPane from './components/settings/ExtensionsPane.vue'
import { useAppearance } from './composables/useAppearance'
import { useSettingsForm } from './composables/useSettingsForm'
import { useMcpServers } from './composables/useMcpServers'
import { useModelSettings } from './composables/useModelSettings'
import { useSkillsAdmin } from './composables/useSkillsAdmin'
import { capabilityEnabled } from './composables/useCapabilities'
import {
  collectDomSections,
  findSettingsMatches,
  truncateSnippet,
} from './utils/settingsSearch.js'
import {
  dismissStartupBanner,
  startStartupStatusPolling,
  startupBanner,
  stopStartupStatusPolling,
} from './composables/useStartupStatus'

// 导航恒为"图标 + 文字"：窄屏/悬浮态都靠整列收起（sidebarCollapsed）处理，
// 不再有"只留图标"的中间态（它和整列收起两个图标挨在一起，视觉重复且容易误判）
const navCollapsed = ref(false)
const settingsVisible = ref(false)
const activeTab = ref('appearance')

// ---------------- 设置搜索 ----------------
const settingsContentRef = ref(null)
const settingsSearch = ref('')
const settingsSearchFocused = ref(false)
const settingsMatches = ref([])
const searchElementMap = new Map()

function runSettingsSearch() {
  const query = settingsSearch.value.trim()
  searchElementMap.clear()
  if (!query || !settingsContentRef.value) {
    settingsMatches.value = []
    return
  }
  const paneLabels = Object.fromEntries(navItems.map((item) => [item.key, item.label]))
  const sections = collectDomSections(settingsContentRef.value, paneLabels)
  for (const section of sections) {
    if (section.el) searchElementMap.set(section.id, section.el)
  }
  settingsMatches.value = findSettingsMatches(sections, query)
}

function onSettingsSearchFocus() {
  settingsSearchFocused.value = true
  // 面板 v-show 渲染完成后补跑一次（首次打开设置时 DOM 可能刚挂载）
  nextTick(() => {
    if (settingsSearch.value.trim()) runSettingsSearch()
  })
}

function closeSettingsSearch() {
  settingsSearchFocused.value = false
}

// ---------------- 更新后 What's New（C1） ----------------
// 版本号必须取实际运行版本：桌面端 app.getVersion()；网页版 /api/health.version。
// 之前固定取 CHANGELOG 最新段（1.0.0），桌面 0.3.x 也会显示「v1.0.0 已更新」。
const whatsNewEntry = ref(null)
const whatsNewOpen = ref(false)
let whatsNewVersion = ''
async function resolveAppVersion() {
  try {
    const desktopVersion = await desktopShell.getAppVersion()
    if (desktopVersion) return normalizeVersion(desktopVersion)
  } catch {
    // 忽略，回退后端版本
  }
  try {
    const res = await client.get('/health', { timeout: 8000 })
    return normalizeVersion(res?.data?.version || '')
  } catch {
    return ''
  }
}
async function initWhatsNew() {
  const version = await resolveAppVersion()
  const entry = resolveWhatsNewEntry(changelogRaw, version)
  if (!entry) return
  whatsNewEntry.value = entry
  whatsNewVersion = normalizeVersion(version || entry.version)
  if (whatsNewVersion && shouldShowWhatsNew(whatsNewVersion)) {
    whatsNewOpen.value = true
    markWhatsNewSeen(whatsNewVersion)
  }
}
function openWhatsNew() {
  if (whatsNewEntry.value) whatsNewOpen.value = true
}
function dismissWhatsNew() {
  if (whatsNewVersion) markWhatsNewSeen(whatsNewVersion)
}

function pickSettingsMatch(match) {
  if (!match) return
  openSettingsTab(match.pane, match.subtab || '')
  const el = searchElementMap.get(match.id)
  settingsMatches.value = []
  settingsSearchFocused.value = false
  if (!el) return
  nextTick(() => {
    el.scrollIntoView({ behavior: 'smooth', block: 'center' })
    el.classList.add('settings-hit-flash')
    setTimeout(() => el.classList.remove('settings-hit-flash'), 1800)
  })
}

// ---------------- 窄屏（≤768px）抽屉导航 ----------------
const mobileNavOpen = ref(false)
const isMobile = ref(false)
let mobileMq = null

function syncMobileState(matches) {
  isMobile.value = matches
  if (!matches) mobileNavOpen.value = false
}

function onMobileMqChange(event) {
  syncMobileState(event.matches)
}

function syncMobileOnResize() {
  if (mobileMq) syncMobileState(mobileMq.matches)
}

/** 点抽屉里的导航/会话/新建对话/设置后自动收起抽屉 */
function onMobileAsideClick(event) {
  if (!mobileNavOpen.value) return
  const target = event?.target instanceof Element ? event.target : null
  if (
    target?.closest(
      '.el-menu-item, .session-item, .logo, .new-chat-btn, .new-chat-btn-mini, .ws-new-chat, .aside-footer .collapse-btn',
    )
  ) {
    mobileNavOpen.value = false
  }
}

// 设置页签（2026-12-21 按能力与部署形态重排）：
// - 桌面端专属：desktop（应用设置，浏览器环境隐藏）
// - 能力门控：knowledge（知识库设置，仅知识库扩展启用时显示）
// - 其余页签两端一致：模型 / 技能 / 工具与审批（内含审批、联网搜索）/ 记忆 / 扩展 / 系统与维护
const navItems = [
  { key: 'appearance', label: '外观', desc: '主题与内容布局', icon: Brush },
  { key: 'models', label: '模型', desc: '对话 / 视觉 / 子代理模型 + 供应商', icon: Cpu },
  { key: 'skills', label: '技能', desc: '本机 Skills 管理 / 索引与沙箱', icon: MagicStick },
  { key: 'tools', label: '工具与审批', desc: '受控执行 / 审批与安全 / 联网搜索 / 预算 / MCP', icon: Connection },
  {
    key: 'knowledge',
    label: '知识库',
    desc: '检索参数 / 嵌入与重排模型 / 文档解析',
    icon: Collection,
    requiresCapability: 'knowledge_base',
  },
  { key: 'memory', label: '认知与学习', desc: '学习与复盘 / 认知库索引 / 技能消化 / 上下文窗口', icon: Memo },
  { key: 'extensions', label: '扩展', desc: '按需启用知识库 / OCR 等能力', icon: Grid },
  { key: 'maintenance', label: '系统与维护', desc: '运行自检 / 存储占用 / 保留策略 / 访问令牌', icon: DataBoard },
  { key: 'desktop', label: '应用设置', desc: '桌面客户端：版本更新 / 启动项 / 快捷键与全局热键 / 通知 / 本机后端', icon: Monitor },
]

const kbCapabilityOn = computed(() => capabilityEnabled('knowledge_base'))

// 按部署形态（桌面壳 / 网页服务器）与扩展能力过滤页签：
// - 浏览器访问（网页服务器版）没有桌面壳能力 → 隐藏「应用设置」
// - 知识库扩展未启用 → 隐藏「知识库」（其设置页不挂载，搜索也不会命中）
const visibleNavItems = computed(() =>
  navItems.filter((item) => {
    if (item.key === 'desktop' && !isDesktopShell) return false
    if (item.requiresCapability && !capabilityEnabled(item.requiresCapability)) return false
    return true
  })
)
watch(kbCapabilityOn, (enabled) => {
  if (!enabled && activeTab.value === 'knowledge') activeTab.value = 'appearance'
})

// 顶部部署形态徽标（与设置页能力差异对应）
const settingsEnvTitle = isDesktopShell
  ? '桌面客户端：本机后端或远程服务器连接，含托盘 / 热键 / 本地终端 / 自动更新等桌面能力'
  : '网页服务器版：浏览器访问，不含桌面托盘 / 热键 / 本机终端等桌面壳能力'


// ---------------- 外观 ----------------
// 主题/内容宽度/界面风格的状态与即时应用抽到 composables/useAppearance.js
// （设置页外观面板经 provide/inject 共用同一实例）。
const appearance = useAppearance()
provide('settingsAppearance', appearance)
// 模板里要用布局值：顶层解构 ref，模板自动解包（对象内的 ref 不会）
const layoutMode = appearance.layoutMode

// 导航项：图标按布局取不同一套，视觉上能区分"我是哪种布局"。
// 可选扩展关闭时（知识库）对应导航项从 navRoutes 过滤掉，图标按 key 查表而非下标。
const ALL_NAV_ROUTES = [
  { key: 'chat', path: '/', label: '知问 ZhiWen', title: '知问 ZhiWen' },
  { key: 'knowledge', path: '/knowledge', label: '知识库', title: '知识库', requiresCapability: 'knowledge_base' },
  { key: 'runs', path: '/runs', label: '运行记录', title: '运行记录' },
  { key: 'prompts', path: '/prompts', label: '提示词', title: '提示词' },
]
const navRoutes = computed(() =>
  ALL_NAV_ROUTES.filter((item) => !item.requiresCapability || capabilityEnabled(item.requiresCapability)),
)
const NAV_ICONS = {
  standard: { chat: ChatDotRound, knowledge: FolderOpened, runs: DataAnalysis, prompts: Operation },
  rail: { chat: ChatLineRound, knowledge: Files, runs: TrendCharts, prompts: Notebook },
  island: { chat: ChatDotSquare, knowledge: Collection, runs: Histogram, prompts: EditPen },
  topbar: { chat: Comment, knowledge: Folder, runs: DataLine, prompts: Tickets },
  claude: { chat: ChatRound, knowledge: Document, runs: PieChart, prompts: Edit },
  hermes: { chat: MessageBox, knowledge: FolderAdd, runs: DataBoard, prompts: Management },
}
const navIcons = computed(() => NAV_ICONS[appearance.layoutMode.value] || NAV_ICONS.standard)
const LOGO_ICONS = {
  standard: MagicStick,
  rail: Grid,
  island: Aim,
  topbar: Compass,
  claude: Star,
  hermes: Sunny,
}
const logoIcon = computed(() => LOGO_ICONS[appearance.layoutMode.value] || MagicStick)
// 这几个布局宽度固定：导轨是常驻图标条，Claude/Hermes 是整幅侧栏——不再渲染收起按钮
const FIXED_WIDTH_LAYOUTS = ['rail', 'claude', 'hermes']
const canCollapse = computed(() => !FIXED_WIDTH_LAYOUTS.includes(layoutMode.value))
// Claude / Hermes：导航与会话列表同列（ChatView 把会话列表 teleport 进插槽）
const SINGLE_COLUMN_LAYOUTS = ['claude', 'hermes']
// 合并开关打开时，任何布局都走"导航 + 会话列表同列"（这才是"合并"的含义；
// 之前只对 claude/hermes 生效，其它布局下合并开关会把侧栏压成 64px 图标条而
// 会话列表仍在另一列 —— 于是"合并不了、图标点不到"）。
const singleColumn = computed(
  () => SINGLE_COLUMN_LAYOUTS.includes(layoutMode.value) || !!mergedSidebar.value,
)
const { sidebarCollapsed, mergedSidebar } = appearance

// 对话页的侧栏开关在 chat-header 里；其余页面放在设置图标旁
const appRoute = useRoute()
const router = useRouter()
const isChatRoute = computed(() => appRoute.path === '/' || appRoute.name === 'chat')

// 扩展被关闭时（包括在设置页刚切换完）立刻离开受控路由
watch(
  () => capabilityEnabled('knowledge_base'),
  (enabled) => {
    if (!enabled && (appRoute.path === '/knowledge' || appRoute.path.startsWith('/knowledge/'))) {
      router.replace('/')
    }
  },
)

watch(
  () => appRoute.fullPath,
  () => {
    mobileNavOpen.value = false
  },
)

// ---------------- 全局文档查看器（唯一实例，跨路由共享） ----------------
// 收起后的悬浮书图标永远指向"最后打开的书"；对话/知识库各自不再挂实例，
// 否则 keep-alive 下两个实例的悬浮按钮会叠在一起、点到旧的那本。
const docViewerRef = ref(null)
provide('docViewerApi', {
  open: (path, locator = null) => docViewerRef.value?.open?.(path, locator),
  openLocal: (file, baseDir = '') => docViewerRef.value?.openLocal?.(file, baseDir),
  close: () => docViewerRef.value?.close?.(),
})

/** 查看器划选后的「解释/翻译/总结」：统一带到对话页（引用原文 + 范围 + 预填问题） */
function onViewerAskSelection(payload) {
  if (!payload?.text) return
  const intents = {
    explain: '请解释这段内容',
    translate: '请翻译这段内容',
    summarize: '请总结这段内容',
  }
  // 桌面壳本地文件是绝对路径，不属于知识库文档范围：只带引用原文，不注入 kb_scope
  const isLocalSource = /^([a-zA-Z]:[\\/]|[\\/])/.test(String(payload.source || ''))
  seedChat({
    quote: {
      text: payload.text,
      context: payload.context || '',
      source: payload.source || '',
      page: payload.page ?? null,
    },
    scope:
      payload.source && !isLocalSource
        ? {
            type: 'doc',
            value: payload.source,
            label: payload.source.split('/').pop(),
          }
        : null,
    question: intents[payload.intent] || intents.explain,
  })
  docViewerRef.value?.close?.()
  router.push('/')
}

/* 收起后的"悬浮展开"改由 JS 控制：
   CSS :hover 版本下，收起按钮就在侧栏内部，按下瞬间仍是 hover 态，
   侧栏立刻弹回来 —— 表现就是"点了没反应，图标/侧栏还在"。
   现在只有指针进入左侧感应条才展开，指针离开侧栏即关闭。 */
const peekOpen = ref(false)
let peekSuppressed = false

function syncPeek() {
  document.documentElement.dataset.sidebarPeek = peekOpen.value ? '1' : '0'
}

function onPeekEnter() {
  if (!sidebarCollapsed.value || peekSuppressed) return
  peekOpen.value = true
  syncPeek()
}

function onAsideLeave() {
  peekOpen.value = false
  peekSuppressed = false
  syncPeek()
}

function toggleSidebarCollapsed(event) {
  // 收起后按钮仍持有焦点会让侧栏停在原位，点完主动失焦
  if (event?.currentTarget instanceof HTMLElement) event.currentTarget.blur()
  if (!sidebarCollapsed.value) {
    peekOpen.value = false
    peekSuppressed = true
    syncPeek()
  }
  sidebarCollapsed.value = !sidebarCollapsed.value
  if (!sidebarCollapsed.value) {
    peekOpen.value = false
    peekSuppressed = false
    syncPeek()
  }
}

// 收起后：指针离开侧栏区域就解除压制；悬浮态下指针移出侧栏则收回
// （el-aside 的 mouseleave 在某些位移/过渡时不可靠，统一用文档级指针位置判断）
function onDocPointerMove(event) {
  const aside = document.querySelector('.app-aside')
  if (!aside) return
  const inside = aside.contains(event.target)
  if (peekSuppressed && !inside) peekSuppressed = false
  if (peekOpen.value && sidebarCollapsed.value) {
    const rect = aside.getBoundingClientRect()
    const inPeek = event.clientX <= 14
    if (!inside && !inPeek && event.clientX > rect.right) {
      peekOpen.value = false
      syncPeek()
    }
  }
}
// 拖动范围按布局给：导轨收得最窄，Hermes 最宽
const NAV_WIDTH_RANGE = {
  standard: [176, 340],
  rail: [56, 132],
  island: [176, 340],
  topbar: [56, 132],
  claude: [232, 400],
  hermes: [248, 420],
}
const navWidthMin = computed(() => (NAV_WIDTH_RANGE[layoutMode.value] || [176, 340])[0])
const navWidthMax = computed(() => (NAV_WIDTH_RANGE[layoutMode.value] || [176, 340])[1])

// 路由视图缓存：切回来不重新加载（数据由各视图 onActivated 静默刷新）
const keepAliveViews = ['ChatView', 'RunsView', 'KnowledgeView']

// ---------------- 模型与供应商 ----------------
// 模型与供应商域抽到 composables/useModelSettings.js（提供 settingsModel 域实例）
const settingsModel = useModelSettings(() => loadSettings())
provide('settingsModel', settingsModel)

// ---------------- 工具与集成（表单域） ----------------
// toolsForm / 保存 / 测试按钮抽到 composables/useSettingsForm.js
// （工具/审批/检索/记忆四页共用， provide 注入）
const settingsForm = useSettingsForm(() => loadSettings())
// 维护面板导入/恢复默认后刷新整份设置快照（含模型面板）
settingsForm.reloadSettings = loadSettings
provide('settingsForm', settingsForm)
// MCP 服务器管理抽到 composables/useMcpServers.js（工具面板经 inject 使用）
const settingsMcp = useMcpServers()
provide('settingsMcp', settingsMcp)
// 技能管理抽到 composables/useSkillsAdmin.js（技能面板经 inject 使用）
const settingsSkills = useSkillsAdmin()
provide('settingsSkills', settingsSkills)

// 跨组件打开设置指定页签（如 ChatView 的「管理供应商…」→ 模型面板）
// 兼容旧 key：approval → 工具与审批/审批与安全；search → 工具与审批/联网搜索；
// permissions / rules → 工具与审批/高级选项（原独立「权限与规则」页已并入设置）
const SETTINGS_TAB_ALIASES = {
  approval: { key: 'tools', tab: 'approval' },
  search: { key: 'tools', tab: 'websearch' },
  permissions: { key: 'tools', tab: 'advanced' },
  rules: { key: 'tools', tab: 'advanced' },
}
// 子页签跳转请求（ToolsPane / KnowledgePane 等监听后切换内部 SettingsSubnav）
const settingsSubTabRequest = ref({ pane: '', tab: '', seq: 0 })
provide('settingsSubTabRequest', settingsSubTabRequest)
function openSettingsTab(key = 'models', subTab = '') {
  const alias = SETTINGS_TAB_ALIASES[key]
  let targetKey = alias ? alias.key : key
  const targetTab = alias ? alias.tab : subTab
  if (targetKey === 'knowledge' && !capabilityEnabled('knowledge_base')) targetKey = 'extensions'
  if (targetKey === 'desktop' && !isDesktopShell) targetKey = 'appearance'
  activeTab.value = targetKey
  settingsVisible.value = true
  if (targetTab) {
    settingsSubTabRequest.value = {
      pane: targetKey,
      tab: targetTab,
      seq: settingsSubTabRequest.value.seq + 1,
    }
  }
}
provide('openSettingsTab', openSettingsTab)
// 设置面板的导航/关闭控制（维护面板体检修复项跳转用）
provide('settingsControls', {
  openTab: openSettingsTab,
  close: () => {
    requestCloseSettings()
  },
  openWhatsNew,
})
async function loadSettings() {
  try {
    const snapshot = await getSettings()
    settingsModel.applySnapshot(snapshot)
    settingsForm.applyEditable(snapshot.editable || {})
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '加载设置失败')
  }
}


watch(settingsVisible, (visible) => {
  if (visible) {
    loadSettings()
    settingsSkills.refreshSkills()
    settingsMcp.loadMcp()
  }
})

// ---------------- 设置弹窗未保存保护 ----------------
// 工具/审批/检索/记忆/技能/维护面板共用 toolsForm（单一 saveToolsSettings 提交整份表单）
const settingsDirty = computed(() => settingsForm.toolsDirty.value)

function isDirtyTab(key) {
  return settingsTabHasDirtyField(key, settingsForm.dirtyKeys?.value || [])
}

/** 刷新/关闭页面时仍有未保存设置：交给浏览器原生离开确认 */
function handleBeforeUnload(event) {
  if (!settingsVisible.value || !settingsDirty.value) return
  event.preventDefault()
  event.returnValue = ''
}

function confirmDiscardSettings() {
  return ElMessageBox.confirm(
    '有尚未保存的设置修改，关闭后将丢失。是否放弃这些修改？',
    '未保存的修改',
    {
      type: 'warning',
      confirmButtonText: '放弃修改',
      cancelButtonText: '继续编辑',
    },
  )
    .then(() => true)
    .catch(() => false)
}

/** 自定义关闭按钮：有未保存修改先确认，确认后回滚共享表单草稿再关闭 */
async function requestCloseSettings() {
  if (settingsDirty.value) {
    const ok = await confirmDiscardSettings()
    if (!ok) return
    settingsForm.resetToolsForm()
  }
  settingsVisible.value = false
}

/** el-dialog before-close（Esc / 点击遮罩）：与关闭按钮同一套未保存保护 */
async function handleSettingsBeforeClose(done) {
  if (settingsDirty.value) {
    const ok = await confirmDiscardSettings()
    if (!ok) return
    settingsForm.resetToolsForm()
  }
  done()
}

// 折叠状态持久化：仅记录用户显式切换（初始窄屏强制值不落盘，见 navCollapsed 声明）
watch(navCollapsed, (value) => {
  try {
    localStorage.setItem('rag_nav_collapsed', value ? '1' : '0')
  } catch {
    // ignore
  }
})

appearance.init()

onMounted(() => {
  initWhatsNew()
  startStartupStatusPolling()
  document.addEventListener('pointermove', onDocPointerMove)
  appearance.mount()
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', appearance.applyTheme)
  mobileMq = window.matchMedia('(max-width: 768px)')
  syncMobileState(mobileMq.matches)
  mobileMq.addEventListener('change', onMobileMqChange)
  window.addEventListener('resize', syncMobileOnResize)
  window.addEventListener('beforeunload', handleBeforeUnload)
})

onBeforeUnmount(() => {
  stopStartupStatusPolling()
  if (mobileMq) mobileMq.removeEventListener('change', onMobileMqChange)
  window.removeEventListener('resize', syncMobileOnResize)
  window.removeEventListener('beforeunload', handleBeforeUnload)
})
</script>

<!-- 全局（非 scoped）样式：拆到 styles/（P3·⑤），载入顺序即书写顺序 -->
<style src="./styles/app-nav.css"></style>
<style src="./styles/layout.css"></style>
<style src="./styles/view-variants.css"></style>
<style src="./styles/settings.css"></style>
<style src="./styles/inspector.css"></style>
<style src="./styles/style-signatures.css"></style>
<style src="./styles/desktop-shell.css"></style>
<style src="./styles/context-menu.css"></style>
<style src="./styles/mobile.css"></style>
