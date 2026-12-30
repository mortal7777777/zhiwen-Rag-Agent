<template>
  <div class="perm-panel">
    <!-- 规则列表 -->
    <div class="perm-head">
      <div class="perm-title">权限规则（{{ rules.length }}）</div>
      <span class="perm-flex"></span>
      <el-button size="small" :loading="loading" @click="loadRules">刷新</el-button>
    </div>
    <div class="provider-hint">
      作用域化规则：<b>deny</b> 永远优先于 <b>ask</b> 与 <b>allow</b>；同级更具体作用域优先
      （会话 &gt; 工作区 &gt; 用户）。allow 规则禁止控制面/用户工具、通配符与解释器内联命令；
      路径规则限工作区内。旧「命令白名单」兼容读取，可在此迁移为持久规则。
    </div>
    <div v-if="!rules.length" class="provider-empty">还没有规则。审批卡「记住」或下方新增会出现在这里。</div>
    <div v-else class="perm-rule-list">
      <div v-for="rule in rules" :key="rule.id" class="perm-rule-row">
        <el-tag size="small" :type="effectTagType(rule.effect)" effect="light">
          {{ rule.effect }}
        </el-tag>
        <span class="perm-rule-scope">{{ scopeLabel(rule) }}</span>
        <span class="perm-rule-text">{{ matcherSummary(rule) }}</span>
        <span class="perm-rule-meta">
          {{ rule.created_by || 'user' }}
          <template v-if="rule.expires_at"> · 到期 {{ shortTime(rule.expires_at) }}</template>
          <template v-if="rule.expired"> · 已过期</template>
        </span>
        <el-button link type="danger" size="small" @click="removeRule(rule)">撤销</el-button>
      </div>
    </div>

    <!-- 新增规则 -->
    <div class="perm-form">
      <div class="perm-form-title">新增规则</div>
      <div class="perm-form-grid">
        <el-select v-model="form.effect" size="small" class="perm-select">
          <el-option label="允许（allow）" value="allow" />
          <el-option label="询问（ask）" value="ask" />
          <el-option label="拒绝（deny）" value="deny" />
        </el-select>
        <el-select v-model="form.scope" size="small" class="perm-select">
          <el-option label="用户级（user）" value="user" />
          <el-option label="工作区级（workspace，默认 30 天）" value="workspace" />
          <el-option label="会话级（session）" value="session" />
        </el-select>
        <el-select v-model="form.kind" size="small" class="perm-select">
          <el-option label="命令（规范化结构）" value="command" />
          <el-option label="路径（工作区内）" value="path" />
          <el-option label="工具" value="tool" />
          <el-option label="MCP 工具" value="mcp" />
        </el-select>
        <el-input-number
          v-model="form.ttlDays"
          :min="0"
          :max="3650"
          size="small"
          class="perm-num"
          controls-position="right"
        />
      </div>
      <div class="perm-form-row">
        <template v-if="form.kind === 'command'">
          <el-input
            v-model="form.command"
            size="small"
            placeholder="命令，如 pytest -q / npm run build"
            class="perm-input-wide"
          />
        </template>
        <template v-else-if="form.kind === 'path'">
          <el-input
            v-model="form.path"
            size="small"
            placeholder="工作区内相对路径，如 notes/a.md（. + 递归 = 整个工作区）"
            class="perm-input-wide"
          />
          <el-select v-model="form.pathTool" size="small" class="perm-select">
            <el-option label="write_file" value="write_file" />
            <el-option label="edit_file" value="edit_file" />
            <el-option label="delete_file" value="delete_file" />
            <el-option label="file_tool" value="file_tool" />
          </el-select>
          <el-checkbox v-model="form.recursive" size="small">递归目录</el-checkbox>
        </template>
        <template v-else-if="form.kind === 'tool'">
          <el-input
            v-model="form.toolName"
            size="small"
            placeholder="工具名，如 write_file / bash"
            class="perm-input-wide"
          />
        </template>
        <template v-else>
          <el-input
            v-model="form.mcpServer"
            size="small"
            placeholder="MCP 服务器 ID"
            class="perm-input"
          />
          <el-input
            v-model="form.mcpTool"
            size="small"
            placeholder="MCP 工具名（allow 仅限只读候选）"
            class="perm-input-wide"
          />
        </template>
        <el-input-number
          v-if="form.scope === 'session'"
          v-model="form.conversationId"
          :min="1"
          :max="99999999"
          size="small"
          class="perm-num"
          controls-position="right"
          placeholder="会话 ID"
        />
        <el-button type="primary" size="small" :loading="creating" @click="createRule">
          添加规则
        </el-button>
      </div>
      <div class="provider-hint perm-form-hint">
        有效期（天，0 = 永久；工作区级默认 30 天）。命令规则保存规范化结构（程序名 + 参数前缀），
        不支持通配符/复合命令/解释器内联；allow 的 MCP 规则仅限只读候选工具。
      </div>
    </div>

    <!-- 旧命令白名单迁移 -->
    <div v-if="legacy && ((legacy.valid || []).length || (legacy.skipped || []).length)" class="perm-legacy">
      <div class="perm-form-title">旧命令白名单迁移</div>
      <div class="provider-hint">
        兼容读取仍生效；迁移会按安全结构过滤后转为用户级规则：
        可迁移 <b>{{ (legacy.valid || []).length }}</b> 条，跳过 <b>{{ (legacy.skipped || []).length }}</b> 条
        （复合/解释器/高危/宽泛条目）。
      </div>
      <div v-if="(legacy.skipped || []).length" class="perm-legacy-skipped">
        <div v-for="item in legacy.skipped" :key="item.command" class="perm-legacy-row">
          <code>{{ item.command }}</code>
          <span class="perm-rule-meta">{{ item.reason }}</span>
        </div>
      </div>
      <el-button
        v-if="(legacy.valid || []).length"
        size="small"
        :loading="importing"
        @click="importLegacy"
      >
        导入为持久规则
      </el-button>
    </div>

    <!-- 最近权限决定审计 -->
    <div class="perm-audit">
      <div class="perm-head">
        <div class="perm-title">最近权限决定（{{ audit.length }}）</div>
        <span class="perm-flex"></span>
        <el-select v-model="auditFilters.decision" size="small" clearable placeholder="决定" class="perm-select" @change="loadAudit">
          <el-option label="allow" value="allow" />
          <el-option label="ask" value="ask" />
          <el-option label="deny" value="deny" />
        </el-select>
        <el-select v-model="auditFilters.policy_source" size="small" clearable placeholder="来源" class="perm-select" @change="loadAudit">
          <el-option v-for="src in POLICY_SOURCES" :key="src.value" :label="src.label" :value="src.value" />
        </el-select>
        <el-input
          v-model="auditFilters.tool"
          size="small"
          clearable
          placeholder="工具名"
          class="perm-input"
          @keyup.enter="loadAudit"
          @clear="loadAudit"
        />
        <el-button size="small" :loading="auditLoading" @click="loadAudit">刷新</el-button>
      </div>
      <div v-if="!audit.length" class="provider-empty">暂无权限决定记录。</div>
      <div v-else class="perm-audit-list">
        <div v-for="(item, idx) in audit" :key="idx" class="perm-audit-row">
          <span class="perm-audit-time">{{ shortTime(item.ts) }}</span>
          <el-tag size="small" :type="effectTagType(item.decision)" effect="light">
            {{ item.decision || '—' }}
          </el-tag>
          <span class="perm-audit-tool">{{ item.tool }}</span>
          <span class="perm-audit-source">{{ sourceLabel(item.policy_source) }}</span>
          <span class="perm-audit-args">{{ auditArgs(item) }}</span>
          <span v-if="item.reason" class="perm-audit-reason">{{ item.reason }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
/**
 * 权限规则管理与最近决定审计（权限模型 v2 · Phase 2）：
 * 设置页「审批与安全」内嵌；规则 CRUD 走 /settings/permission-rules*，
 * 审计走 /settings/permission-audit（meta_dir/audit/*.jsonl）。
 * 规则存储为 app_meta.permission_rules（不进 settings 表单键集合）。
 */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import {
  createPermissionRule,
  deletePermissionRule,
  importPermissionAllowlist,
  listPermissionAudit,
  listPermissionRules,
} from '../../api'

const POLICY_SOURCES = [
  { value: 'mode', label: '模式默认（mode）' },
  { value: 'hard_boundary', label: '硬边界' },
  { value: 'deny_rule', label: '拒绝规则' },
  { value: 'ask_rule', label: '询问规则' },
  { value: 'allow_rule', label: '允许规则' },
  { value: 'mode_remember', label: '记住（工作区）' },
  { value: 'session_allow', label: '记住（会话）' },
  { value: 'plan_bundle', label: '计划权限包' },
  { value: 'classifier', label: '分类器' },
  { value: 'user_approved', label: '用户批准' },
  { value: 'user_rollback', label: '回滚操作' },
  { value: 'hook', label: 'Hook 拦截' },
  { value: 'readonly_mode', label: '只读模式' },
  { value: 'plan_only', label: '计划模式' },
  { value: 'mcp_trust', label: 'MCP 信任' },
  { value: 'mcp_interactive', label: 'MCP 交互类' },
  { value: 'mcp_untrusted', label: 'MCP 未信任' },
  { value: 'untrusted_workspace', label: '未信任工作区' },
  { value: 'external_side_effect', label: '对外副作用' },
  { value: 'high_risk', label: '高危确认' },
]

const loading = ref(false)
const creating = ref(false)
const importing = ref(false)
const rules = ref([])
const legacy = ref({ valid: [], skipped: [] })
const audit = ref([])
const auditLoading = ref(false)
const auditFilters = reactive({ decision: '', policy_source: '', tool: '' })

const form = reactive({
  effect: 'allow',
  scope: 'user',
  kind: 'command',
  command: '',
  path: '',
  pathTool: 'write_file',
  recursive: false,
  toolName: '',
  mcpServer: '',
  mcpTool: '',
  ttlDays: 0,
  conversationId: undefined,
})

function shortTime(value) {
  const text = String(value || '')
  if (!text) return ''
  return text.replace('T', ' ').slice(0, 19)
}

function effectTagType(effect) {
  if (effect === 'allow') return 'success'
  if (effect === 'deny') return 'danger'
  if (effect === 'ask') return 'warning'
  return 'info'
}

function scopeLabel(rule) {
  const scope = String(rule.scope || 'user')
  if (scope === 'workspace') {
    const key = String(rule.scope_key || '')
    return `workspace · ${key.length > 36 ? `…${key.slice(-36)}` : key}`
  }
  if (scope === 'session') return `session · ${rule.scope_key || ''}`
  return 'user'
}

function matcherSummary(rule) {
  const m = rule.matcher || {}
  const kind = String(m.kind || '')
  if (kind === 'command') {
    const args = (m.args_prefix || []).join(' ')
    return `${m.program || ''}${args ? ` ${args}` : ''}`.trim()
  }
  if (kind === 'path') {
    const rec = m.recursive ? '/**' : ''
    const tool = m.tool ? ` (${m.tool})` : ''
    return `${m.path || ''}${rec}${tool}`
  }
  if (kind === 'tool') return `工具 ${m.tool || ''}`
  if (kind === 'mcp') return `MCP ${m.server_id || ''}/${m.tool || '*'}`
  return JSON.stringify(m).slice(0, 120)
}

function sourceLabel(value) {
  const key = String(value || '')
  const hit = POLICY_SOURCES.find((item) => item.value === key)
  return hit ? hit.label : key || '—'
}

function auditArgs(item) {
  const args = item.args || {}
  if (args.command) return String(args.command).slice(0, 120)
  if (args.path) return String(args.path)
  if (args.url) return String(args.url)
  try {
    return JSON.stringify(args).slice(0, 120)
  } catch {
    return ''
  }
}

async function loadRules() {
  loading.value = true
  try {
    const data = await listPermissionRules()
    rules.value = data.rules || []
    legacy.value = data.legacy_allowlist || { valid: [], skipped: [] }
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取权限规则失败')
  } finally {
    loading.value = false
  }
}

async function loadAudit() {
  auditLoading.value = true
  try {
    const data = await listPermissionAudit(80, auditFilters)
    audit.value = data.decisions || []
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取权限审计失败')
  } finally {
    auditLoading.value = false
  }
}

function buildMatcher() {
  if (form.kind === 'command') {
    if (!String(form.command || '').trim()) throw new Error('请填写命令')
    return { tool: 'bash', matcher: { kind: 'command', command: form.command.trim() } }
  }
  if (form.kind === 'path') {
    if (!String(form.path || '').trim()) throw new Error('请填写工作区内路径')
    return {
      tool: form.pathTool,
      matcher: {
        kind: 'path',
        path: form.path.trim(),
        recursive: !!form.recursive,
        tool: form.pathTool,
      },
    }
  }
  if (form.kind === 'tool') {
    if (!String(form.toolName || '').trim()) throw new Error('请填写工具名')
    return { tool: form.toolName.trim(), matcher: { kind: 'tool', tool: form.toolName.trim() } }
  }
  if (!String(form.mcpServer || '').trim()) throw new Error('请填写 MCP 服务器 ID')
  return {
    tool: '',
    matcher: {
      kind: 'mcp',
      server_id: form.mcpServer.trim(),
      tool: String(form.mcpTool || '').trim(),
    },
  }
}

async function createRule() {
  let built
  try {
    built = buildMatcher()
  } catch (error) {
    ElMessage.warning(error.message)
    return
  }
  const payload = {
    effect: form.effect,
    scope: form.scope,
    tool: built.tool,
    matcher: built.matcher,
    ttl_days: Number(form.ttlDays) > 0 ? Number(form.ttlDays) : undefined,
    conversation_id:
      form.scope === 'session' && form.conversationId ? Number(form.conversationId) : undefined,
  }
  creating.value = true
  try {
    await createPermissionRule(payload)
    ElMessage.success('已添加权限规则')
    form.command = ''
    form.path = ''
    form.toolName = ''
    form.mcpServer = ''
    form.mcpTool = ''
    await loadRules()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '添加规则失败')
  } finally {
    creating.value = false
  }
}

async function removeRule(rule) {
  try {
    await ElMessageBox.confirm(`撤销规则「${matcherSummary(rule)}」？`, '撤销权限规则', {
      confirmButtonText: '撤销',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  let conversationId = null
  if (rule.scope === 'session') {
    const m = String(rule.scope_key || '').match(/^conv:(\d+)$/)
    if (m) conversationId = Number(m[1])
  }
  try {
    await deletePermissionRule(rule.id, conversationId)
    ElMessage.success('已撤销规则')
    await loadRules()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '撤销失败')
  }
}

async function importLegacy() {
  try {
    await ElMessageBox.confirm(
      '把旧命令白名单中合法的条目转为用户级 allow 规则（不安全/宽泛条目自动跳过）？',
      '迁移旧命令白名单',
      { confirmButtonText: '导入', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  importing.value = true
  try {
    const res = await importPermissionAllowlist()
    const added = Number(res.added || 0)
    const skipped = (res.skipped || []).length
    ElMessage.success(`已导入 ${added} 条规则${skipped ? `，跳过 ${skipped} 条` : ''}`)
    await loadRules()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '导入失败')
  } finally {
    importing.value = false
  }
}

onMounted(() => {
  loadRules()
  loadAudit()
})

defineExpose({ reload: () => Promise.all([loadRules(), loadAudit()]) })
</script>

<style scoped>
.perm-panel {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.perm-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.perm-title,
.perm-form-title {
  font-size: var(--font-sm);
  font-weight: 600;
  color: var(--text-1);
}

.perm-flex {
  flex: 1 1 auto;
}

.perm-rule-list,
.perm-audit-list,
.perm-legacy-skipped {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 260px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 6px 8px;
  background: var(--bg-card-2);
}

.perm-rule-row,
.perm-audit-row,
.perm-legacy-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 4px 0;
  border-bottom: 1px dashed var(--border);
  font-size: var(--font-xs);
  color: var(--text-2);
}

.perm-rule-row:last-child,
.perm-audit-row:last-child,
.perm-legacy-row:last-child {
  border-bottom: none;
}

.perm-rule-scope {
  color: var(--text-3);
  font-family: var(--font-mono);
}

.perm-rule-text {
  flex: 1 1 200px;
  min-width: 160px;
  font-family: var(--font-mono);
  color: var(--text-1);
  word-break: break-all;
}

.perm-rule-meta {
  color: var(--text-3);
}

.perm-form {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-panel);
}

.perm-form-grid,
.perm-form-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.perm-select {
  width: 170px;
}

.perm-input {
  width: 160px;
}

.perm-input-wide {
  flex: 1 1 220px;
  min-width: 180px;
}

.perm-num {
  width: 110px;
}

.perm-form-hint {
  margin: 0;
}

.perm-legacy {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-panel);
}

.perm-audit {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.perm-audit-time {
  flex: none;
  color: var(--text-3);
  font-family: var(--font-mono);
}

.perm-audit-tool {
  flex: none;
  font-family: var(--font-mono);
  color: var(--text-1);
}

.perm-audit-source {
  flex: none;
  color: var(--primary-text);
}

.perm-audit-args {
  flex: 1 1 180px;
  min-width: 120px;
  font-family: var(--font-mono);
  color: var(--text-2);
  word-break: break-all;
}

.perm-audit-reason {
  color: var(--warning-text);
  word-break: break-all;
}
</style>
