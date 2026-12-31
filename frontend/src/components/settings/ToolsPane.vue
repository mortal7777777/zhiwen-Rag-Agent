<template>
  <div class="settings-pane">
    <div class="pane-head">
      <div class="pane-title">工具与审批</div>
      <div class="pane-sub">受控执行 · 审批与安全 · 联网搜索 · 预算与稳定性 · MCP · 高级选项</div>
    </div>

    <SettingsSubnav
      v-model="activeToolTab"
      :tabs="toolTabs"
      storage-key="rag_tool_settings_tab"
      label="工具设置分组"
    />

    <div class="settings-section" v-show="activeToolTab === 'execution'" data-subtab="execution">
      <div class="section-head">
        <span class="settings-label">受控执行工具</span>
        <el-switch v-model="toolsForm.advanced_tools_enabled" size="small" />
      </div>
      <div class="provider-hint">
        读取类操作（列目录 / 读文件 / 搜索）自动执行；写入、编辑、删除、
        执行命令等敏感操作在「审批」页配置确认策略。文件与命令工具的默认工作根
        是会话工作区（对话页「工作区」选择）；下方可设置覆盖所有会话的全局根目录。
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">全局工作区根目录</span>
          <DirPicker
            v-model="toolsForm.tool_workspace"
            placeholder="留空 = 跟随会话工作区"
          />
          <el-button
            v-if="toolsForm.tool_workspace"
            size="small"
            text
            @click="toolsForm.tool_workspace = ''"
          >
            使用默认
          </el-button>
        </div>
        <div class="generic-row">
          <span class="generic-label"></span>
          <span class="generic-hint">
            设置后所有会话的文件/命令工具都被限制在该目录；留空时按会话工作区执行，
            未绑定工作区的会话使用后端项目根目录。
          </span>
        </div>
        <div class="generic-row">
          <span class="generic-label">子代理并行</span>
          <el-switch v-model="toolsForm.agent_subagents_enabled" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">会话交接（handoff_task）</span>
          <el-switch v-model="toolsForm.handoff_enabled" size="small" />
          <span class="generic-hint">允许模型把独立任务交给后台子会话，完成后取回结论；关闭后只拦新发起</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">每父会话并发交接上限</span>
          <el-input-number
            v-model="toolsForm.handoff_max_children"
            :min="1"
            :max="10"
            size="small"
          />
          <span class="generic-hint">单个会话同时进行中的交接子会话数</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">每根会话活跃交接总数上限</span>
          <el-input-number
            v-model="toolsForm.handoff_max_active_root"
            :min="1"
            :max="50"
            size="small"
          />
          <span class="generic-hint">含交接子会话再向下派生的整棵会话树</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">计划模式（模型自主出计划）</span>
          <el-switch v-model="toolsForm.plan_mode_allowed" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">子代理最大轮数</span>
          <el-input-number
            v-model="toolsForm.agent_subagent_max_rounds"
            :min="1"
            :max="5"
            size="small"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">子代理调用总上限</span>
          <el-input-number
            v-model="toolsForm.agent_subagent_max_llm_calls"
            :min="1"
            :max="200"
            size="small"
          />
          <span class="generic-hint">单次运行内所有并行子代理共享的 LLM 调用次数</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">写后验证命令</span>
          <el-input
            v-model="toolsForm.verify_command"
            placeholder="如 pytest（留空=按文件类型自动检测）"
            size="small"
            class="generic-select"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">类型自动验证</span>
          <el-switch v-model="toolsForm.verify_auto_detect" size="small" />
          <span class="generic-hint">.py→py_compile / .js→node --check / JSON/YAML 语法</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">验证重试上限</span>
          <el-input-number
            v-model="toolsForm.verify_max_retries"
            :min="0"
            :max="5"
            size="small"
          />
        </div>
      </div>
      <div class="provider-hint">
        “子代理并行”把计划里的工具型步骤派给独立上下文的子代理同时执行；
        子代理的敏感操作会交回主代理执行（由主代理发起确认）。
        写后自动验证在每次写文件后按类型跑语法/测试校验，失败自动重试。
      </div>
      <div class="tools-test-row">
        <el-button size="small" @click="testTool('file')">测试：列出工作区</el-button>
        <el-button size="small" @click="testTool('command')">测试：执行命令</el-button>
      </div>
    </div>

    <div class="settings-section" v-show="activeToolTab === 'budget'" data-subtab="budget">
      <div class="section-head">
        <span class="settings-label">预算与稳定性</span>
      </div>
      <div class="provider-hint">
        工具调用预算默认 0 表示不限制（两档任一为 0 即不限制；仅当两档都填正整数时取较大值），
        仍受连续失败上限、卡死看门狗与手动停止约束；填正整数可显式收紧，用尽会强制收尾
        （回复“继续”可接着做）。失败不占预算，只有连续失败超上限才收尾。看门狗用于兜底流式卡死。
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">普通轮次工具预算</span>
          <el-input-number v-model="toolsForm.agent_max_iterations" :min="0" :max="200" size="small" />
          <span class="generic-hint">0=不限制（默认）；任一档为 0 时项目任务同样不限制</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">项目任务工具预算</span>
          <el-input-number v-model="toolsForm.agent_task_max_iterations" :min="0" :max="500" size="small" />
          <span class="generic-hint">0=不限制（默认）；两档都为正时取较大值</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">检索次数上限（普通）</span>
          <el-input-number v-model="toolsForm.agent_search_max_calls" :min="0" :max="100" size="small" />
          <span class="generic-hint">只统计知识库检索 + 联网搜索；0=不限制；派发 research 子代理时每个子任务另加 4 次</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">检索次数上限（任务）</span>
          <el-input-number v-model="toolsForm.agent_task_search_max_calls" :min="0" :max="200" size="small" />
          <span class="generic-hint">任务态取两档较大值；超限返回提示、不记失败</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">连续失败上限（普通）</span>
          <el-input-number v-model="toolsForm.agent_max_failures" :min="1" :max="50" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">连续失败上限（任务）</span>
          <el-input-number v-model="toolsForm.agent_task_max_failures" :min="1" :max="100" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">单轮最多派发轮数</span>
          <el-input-number v-model="toolsForm.agent_max_dispatch_rounds" :min="1" :max="10" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">流式卡死看门狗（秒）</span>
          <el-input-number v-model="toolsForm.agent_llm_stall_timeout_s" :min="10" :max="1800" :step="10" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">任务态自动识别</span>
          <el-switch v-model="toolsForm.task_mode_detect" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">展示思考过程</span>
          <el-switch v-model="toolsForm.reasoning_summary_enabled" size="small" />
        </div>
      </div>
    </div>

    <div class="settings-section" v-show="activeToolTab === 'mcp'" data-subtab="mcp">
      <div class="section-head">
        <span class="settings-label">MCP 服务器</span>
        <el-switch v-model="toolsForm.mcp_enabled" size="small" />
        <el-button size="small" type="primary" plain @click="openMcpDialog()">
          <el-icon :size="13"><Plus /></el-icon>
          添加服务器
        </el-button>
        <el-dropdown trigger="click" @command="onMcpMenu">
          <el-button size="small" text>
            更多
            <el-icon class="el-icon--right" :size="12"><ArrowDown /></el-icon>
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="refresh">刷新列表</el-dropdown-item>
              <el-dropdown-item command="connect-all">全部启动</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>
      <div class="provider-hint">
        MCP 工具会自动注册为 Agent 可用工具（stdio 本地进程 / HTTP 远程）。
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">MCP 单次输出上限（字符）</span>
          <el-input-number
            v-model="toolsForm.mcp_output_max_chars"
            :min="500"
            :max="20000"
            :step="500"
            size="small"
          />
          <span class="generic-hint">
            默认 2500；检索/抓取类自动放宽到 4500、browser_snapshot 放宽到 3500；
            单个服务器可在「编辑」里覆盖。超限会写明截断提示，超过 4000 字符的完整输出
            保存到 tool_results，可用 read_file 分段读取。
          </span>
        </div>
      </div>
      <div v-if="!mcpServers.length" class="provider-empty">
        还没有 MCP 服务器，点击"添加服务器"接入外部能力
      </div>
      <div v-for="s in mcpServers" :key="s.id" class="provider-card">
        <div class="provider-head">
          <span class="provider-name">{{ s.name }}</span>
          <el-tag size="small" effect="plain" :type="s.type === 'http' ? 'success' : 'primary'">
            {{ s.type === 'http' ? 'HTTP' : 'stdio' }}
          </el-tag>
          <el-tooltip :show-after="1000" :content="mcpBadge(s).title || ' '" placement="top" :hide-after="800">
            <span :class="['mcp-badge', mcpBadge(s).tone]">{{ mcpBadge(s).text }}</span>
          </el-tooltip>
          <span class="provider-flex"></span>
          <el-button
            v-if="mcpTools(s).length"
            link
            size="small"
            @click="toggleMcpTools(s.id)"
          >
            工具 {{ mcpTools(s).length }}
          </el-button>
          <el-button
            v-if="s.enabled && mcpBadge(s).tone !== 'ok'"
            link
            size="small"
            @click="connectMcp(s)"
          >
            启动
          </el-button>
          <el-button link size="small" @click="openMcpDialog(s)">编辑</el-button>
          <el-button link size="small" @click="testMcp(s)">测试</el-button>
          <el-switch v-model="s.enabled" size="small" @change="saveMcpList" />
          <el-button link type="danger" size="small" @click="removeMcp(s)">删除</el-button>
        </div>
        <div class="mcp-cmd">
          {{ s.type === 'http' ? s.url : [s.command, ...(s.args || [])].join(' ') }}
        </div>
        <div v-if="mcpEnvSummary(s)" class="mcp-env">{{ mcpEnvSummary(s) }}</div>
        <div v-if="mcpTools(s).length && mcpExpanded.has(s.id)" class="mcp-tools">
          <span v-for="t in mcpTools(s)" :key="t" class="mcp-tool-chip">{{ t }}</span>
        </div>
      </div>
    </div>

    <!-- 审批与安全（原独立顶级页签，按信息架构合入工具与审批） -->
    <ApprovalPane v-show="activeToolTab === 'approval'" embedded />
    <!-- 联网搜索（原「检索与联网」页签拆出） -->
    <WebSearchPane v-show="activeToolTab === 'websearch'" />

    <!-- 高级选项：原独立「权限与规则」页内容并入设置，日常无需调整 -->
    <div
      v-show="activeToolTab === 'advanced'"
      class="settings-section"
      data-subtab="advanced"
    >
      <div class="section-head">
        <span class="settings-label">权限规则与最近决定</span>
      </div>
      <div class="provider-hint">
        作用域化权限规则（会话 &gt; 工作区 &gt; 用户；deny 永远优先于 ask / allow）、
        旧命令白名单迁移与最近权限决定审计。日常一般只需在「审批与安全」选择权限模式。
      </div>
      <PermissionRulesPanel />
    </div>

    <div
      v-show="activeToolTab === 'advanced'"
      class="settings-section"
      data-subtab="advanced"
    >
      <div class="section-head">
        <span class="settings-label">MCP 只读工具信任</span>
      </div>
      <McpTrustManager />
    </div>

    <div v-show="activeToolTab !== 'websearch' && activeToolTab !== 'advanced'" class="settings-save-row">
      <el-button type="primary" :loading="toolsSaving" @click="saveToolsSettings">
        保存工具与审批设置
      </el-button>
      <SettingsDefaultsButton :busy="resettingDefaults" @click="resetDefaults" />
    </div>

    <!-- MCP 增改对话框：append-to-body 已传送至 body，不受面板 v-show 影响 -->
    <el-dialog
      v-model="mcpDialogVisible"
      :title="mcpEditingId ? '编辑 MCP 服务器' : '添加 MCP 服务器'"
      width="520px"
      append-to-body
    >
      <el-form :model="mcpForm" label-position="top">
        <el-form-item label="名称">
          <el-input v-model="mcpForm.name" placeholder="例如：context7 / github" />
        </el-form-item>
        <el-form-item label="传输类型">
          <el-radio-group v-model="mcpForm.type" :disabled="!!mcpEditingId">
            <el-radio-button value="stdio">stdio（本地进程）</el-radio-button>
            <el-radio-button value="http">HTTP（远程）</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="mcpForm.type === 'stdio'" label="启动命令（含参数，空格分隔）">
          <el-input v-model="mcpForm.command" placeholder="npx -y @modelcontextprotocol/server-filesystem" />
        </el-form-item>
        <el-form-item v-else label="URL">
          <el-input v-model="mcpForm.url" placeholder="https://host/mcp" />
        </el-form-item>
        <el-form-item v-if="mcpForm.type === 'stdio'" label="环境变量（每行 KEY=VALUE，可选）">
          <el-input
            v-model="mcpForm.envText"
            type="textarea"
            :rows="3"
            placeholder="FIRECRAWL_API_KEY=fc-xxxxxxxx"
          />
        </el-form-item>
        <el-form-item v-else label="请求头（每行 KEY=VALUE，可选）">
          <el-input
            v-model="mcpForm.headersText"
            type="textarea"
            :rows="3"
            placeholder="Authorization=Bearer gho_xxxxxxxx"
          />
        </el-form-item>
        <el-form-item label="模型提示（可选）">
          <el-input
            v-model="mcpForm.hint"
            type="textarea"
            :rows="4"
            placeholder="补充 MCP 工具描述没写的调用约定，例如：点击不等待网络空闲；快照 ref 在 DOM 变更后失效，失败先重新快照。"
          />
        </el-form-item>
        <el-form-item label="输出字符上限覆盖（可选，0 = 沿用全局与工具分级）">
          <el-input-number
            v-model="mcpForm.maxOutputChars"
            :min="0"
            :max="50000"
            :step="500"
            size="small"
          />
          <span class="generic-hint">覆盖该服务器所有工具的单次输出上限（500–50000）</span>
        </el-form-item>
        <div class="settings-tip">
          修改命令/凭据会触发该服务器重连；令牌等敏感值仅存本机数据库，接口回显为
          __MASKED__（保持原样即保留已存值，删除该行则清除）。
          「模型提示」只注入模型上下文（D 块尾部）、不展示给最终用户，仅对已启用服务器生效。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="mcpDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="mcpTesting" @click="saveMcpDialog">
          {{ mcpEditingId ? '保存' : '添加' }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
/**
 * 设置页 · 工具与审批面板（2026-10-09 从 App.vue 抽出；2026-12-21 合入审批与联网搜索）。
 * 表单域与保存来自 useSettingsForm；MCP 全部状态与操作来自 useMcpServers
 * （App.vue provide，两域经 inject 共用）；MCP 增改对话框随本面板走。
 */
import { computed, inject, ref, watch } from 'vue'
import {
  ArrowDown,
  Connection,
  Lock,
  Odometer,
  Plus,
  Search,
  Setting,
  Tools,
} from '@element-plus/icons-vue'
import DirPicker from '../DirPicker.vue'
import ApprovalPane from './ApprovalPane.vue'
import McpTrustManager from './McpTrustManager.vue'
import PermissionRulesPanel from './PermissionRulesPanel.vue'
import SettingsSubnav from './SettingsSubnav.vue'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import WebSearchPane from './WebSearchPane.vue'
import { TOOLS_PAGE_KEYS } from '../../utils/settingsPageKeys.js'

const { toolsForm, toolsSaving, saveToolsSettings, resetToDefaults, testTool } = inject('settingsForm')
const resettingDefaults = ref(false)

async function resetDefaults() {
  if (resettingDefaults.value) return
  resettingDefaults.value = true
  try {
    await resetToDefaults(TOOLS_PAGE_KEYS, {
      message:
        '将清除「工具与审批」本页保存过的覆盖项（执行与验证、审批与安全、预算与稳定性），恢复默认值（环境变量/.env 配置不受影响）。MCP 服务器、权限规则与命令白名单规则不受影响。确定继续吗？',
      successText: '已恢复工具与审批默认值',
    })
  } finally {
    resettingDefaults.value = false
  }
}
const {
  mcpServers,
  mcpDialogVisible,
  mcpTesting,
  mcpExpanded,
  mcpEditingId,
  mcpForm,
  loadMcp,
  openMcpDialog,
  mcpBadge,
  mcpTools,
  toggleMcpTools,
  mcpEnvSummary,
  saveMcpDialog,
  saveMcpList,
  testMcp,
  connectMcp,
  removeMcp,
} = inject('settingsMcp')

/** 当前工具设置分组（记忆上次选择由 SettingsSubnav 负责） */
const activeToolTab = ref('execution')

const toolTabs = computed(() => [
  { key: 'execution', label: '执行与验证', icon: Tools, badge: '' },
  { key: 'approval', label: '审批与安全', icon: Lock, badge: '' },
  { key: 'websearch', label: '联网搜索', icon: Search, badge: '' },
  { key: 'budget', label: '预算与稳定性', icon: Odometer, badge: '' },
  {
    key: 'mcp',
    label: 'MCP 服务器',
    icon: Connection,
    badge: mcpServers.value.length || '',
  },
  { key: 'advanced', label: '高级选项', icon: Setting, badge: '' },
])

// 外部（快捷切换 / 欢迎页 / 斜杠命令）按语义打开指定子页签：approval / websearch → tools
const subTabRequest = inject('settingsSubTabRequest', null)
watch(
  () => subTabRequest?.value,
  (req) => {
    if (!req || req.pane !== 'tools' || !req.tab) return
    if (toolTabs.value.some((tab) => tab.key === req.tab)) activeToolTab.value = req.tab
  },
  { immediate: true },
)

function onMcpMenu(command) {
  if (command === 'refresh') loadMcp()
  else if (command === 'connect-all') connectMcp(null)
}
</script>
