<template>
  <div class="ops-panel">
    <div class="ops-head">
      <button
        type="button"
        class="ops-toggle"
        :aria-expanded="open ? 'true' : 'false'"
        @click="toggle"
      >
        <el-icon :size="13"><RefreshLeft /></el-icon>
        <span>自动操作记录</span>
        <span v-if="loaded && counts" class="ops-counts">
          自动放行 {{ counts.auto }} · 人工批准 {{ counts.approved }} · 被拒 {{ counts.denied }}
          <template v-if="counts.undoable"> · 可回滚 {{ counts.undoable }}</template>
        </span>
        <span v-else class="ops-counts">{{ open ? '收起' : '展开查看与回滚' }}</span>
      </button>
      <template v-if="open && loaded">
        <span class="ops-flex"></span>
        <el-button
          v-if="(counts?.undoable || 0) > 0"
          size="small"
          type="warning"
          plain
          :loading="rolling"
          @click="rollbackAll"
        >
          一键回滚全部（{{ counts.undoable }}）
        </el-button>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </div>

    <template v-if="open">
      <div v-if="loading && !loaded" class="ops-hint">加载中…</div>
      <div v-else-if="error" class="ops-error">{{ error }}</div>
      <template v-else-if="loaded">
        <div v-if="!operations.length" class="ops-hint">本次运行没有工具调用记录。</div>
        <div v-else class="ops-list">
          <div
            v-for="op in operations"
            :key="op.step"
            class="ops-row"
            :class="{ denied: op.denied, undone: resultOf(op.step)?.ok }"
          >
            <span class="ops-step">{{ op.step }}</span>
            <span class="ops-name">{{ toolName(op.name) }}</span>
            <span class="ops-summary" :title="op.summary">
              {{ op.summary || op.path || JSON.stringify(op) }}
            </span>
            <el-tag size="small" :type="decisionType(op)" effect="light">
              {{ decisionLabel(op) }}
            </el-tag>
            <span class="ops-source">{{ sourceLabel(op.policy_source) }}</span>
            <span v-if="op.reason" class="ops-reason">{{ op.reason }}</span>
            <template v-if="op.denied">
              <span class="ops-note">被拒动作不在回滚范围</span>
            </template>
            <template v-else-if="resultOf(op.step)">
              <span class="ops-note" :class="{ fail: !resultOf(op.step).ok }">
                {{ resultText(resultOf(op.step)) }}
              </span>
            </template>
            <template v-else-if="op.undoable">
              <span v-if="op.trash_path" class="ops-note" :title="op.trash_path">回收站可恢复</span>
              <el-button
                link
                type="warning"
                size="small"
                :disabled="rolling"
                @click="rollbackOne(op)"
              >
                回滚
              </el-button>
            </template>
            <span v-else-if="op.undo_reason" class="ops-note">{{ op.undo_reason }}</span>
            <span v-else-if="op.rollback_kind" class="ops-note">不可回滚</span>
          </div>
        </div>
      </template>
    </template>
  </div>
</template>

<script setup>
/**
 * 会话「自动操作记录」/运行回放操作清单（权限模型 v2 · Phase 2 §6.3）：
 * 展示一次 run 的工具调用决定（自动放行/人工批准/被拒/策略来源）与可回滚文件操作，
 * 支持单 tool_call 回滚与一键逆序回滚；冲突（文件已被修改）逐项回报部分失败。
 * 数据源：GET /runs/{id}/operations、POST /runs/{id}/rollback。
 */
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { RefreshLeft } from '@element-plus/icons-vue'
import { getRunOperations, rollbackRun } from '../../api'
import { toolName } from '../../composables/useChatUtils'

const props = defineProps({
  runId: { type: Number, default: null },
  autoLoad: { type: Boolean, default: false },
})

const open = ref(props.autoLoad)
const loaded = ref(false)
const loading = ref(false)
const rolling = ref(false)
const error = ref('')
const operations = ref([])
const counts = ref(null)
const results = ref({})

const SOURCE_LABELS = {
  mode: '模式默认',
  hard_boundary: '硬边界',
  deny_rule: '拒绝规则',
  ask_rule: '询问规则',
  allow_rule: '允许规则',
  mode_remember: '记住（工作区）',
  session_allow: '记住（会话）',
  plan_bundle: '计划权限包',
  classifier: '分类器',
  classifier_allow: '分类器放行',
  classifier_deny: '分类器拒绝',
  user_approved: '人工批准',
  user_rollback: '回滚',
  hook: 'Hook',
  readonly_mode: '只读模式',
  plan_only: '计划模式',
  mcp_trust: 'MCP 信任',
  mcp_interactive: 'MCP 交互类',
  mcp_untrusted: 'MCP 未信任',
  untrusted_workspace: '未信任工作区',
  external_side_effect: '对外副作用',
  high_risk: '高危确认',
  subagent_denied: '子代理拒绝',
}

function sourceLabel(value) {
  const key = String(value || '')
  return SOURCE_LABELS[key] || key || '—'
}

function decisionLabel(op) {
  if (op.denied) return '已拒绝'
  if (op.decision === 'allow') {
    return op.policy_source === 'user_approved' ? '人工批准' : '自动放行'
  }
  return op.decision || '—'
}

function decisionType(op) {
  if (op.denied) return 'danger'
  if (op.decision === 'allow') {
    return op.policy_source === 'user_approved' ? 'info' : 'success'
  }
  if (op.decision === 'ask') return 'warning'
  return 'info'
}

function resultOf(step) {
  return results.value[step] || null
}

function resultText(result) {
  if (result.ok) {
    if (result.action === 'trashed') return `已回滚（移入回收站：${result.trash_path || '.agent_trash'}）`
    if (result.action === 'restored_from_trash') return '已从回收站恢复'
    return '已回滚'
  }
  return `回滚失败：${result.reason || '未知原因'}`
}

async function load() {
  if (!props.runId) return
  loading.value = true
  error.value = ''
  try {
    const data = await getRunOperations(props.runId)
    operations.value = data.operations || []
    counts.value = data.counts || null
    loaded.value = true
  } catch (err) {
    error.value = err.response?.data?.detail || err.message || '读取操作记录失败'
  } finally {
    loading.value = false
  }
}

function toggle() {
  open.value = !open.value
  if (open.value && !loaded.value) load()
}

function mergeResults(list) {
  const next = { ...results.value }
  for (const item of list || []) {
    if (item && item.step != null) next[item.step] = item
  }
  results.value = next
}

async function rollbackOne(op) {
  if (!props.runId || rolling.value) return
  try {
    await ElMessageBox.confirm(
      `回滚第 ${op.step} 步「${toolName(op.name)}」对 ${op.rel_path || op.path || '目标'} 的修改？` +
        '仅当文件当前内容与操作后记录一致时才会回滚。',
      '回滚操作',
      { confirmButtonText: '回滚', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  rolling.value = true
  try {
    const res = await rollbackRun(props.runId, { steps: [op.step] })
    mergeResults(res.results)
    if (res.ok) ElMessage.success('已回滚')
    else ElMessage.warning(`回滚失败 ${res.failed} 项，请查看原因`)
  } catch (err) {
    ElMessage.error(err.response?.data?.detail || err.message || '回滚失败')
  } finally {
    rolling.value = false
  }
}

async function rollbackAll() {
  if (!props.runId || rolling.value) return
  const undoable = (counts.value && counts.value.undoable) || 0
  try {
    await ElMessageBox.confirm(
      `按逆序回滚本次运行全部 ${undoable} 个可回滚文件操作？` +
        '文件在操作后被再次修改时会跳过并逐项报告失败。',
      '一键回滚',
      { confirmButtonText: '全部回滚', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  rolling.value = true
  try {
    const res = await rollbackRun(props.runId, {})
    mergeResults(res.results)
    if (res.ok) ElMessage.success(`已回滚 ${res.succeeded} 项`)
    else ElMessage.warning(`回滚完成：成功 ${res.succeeded} 项，失败 ${res.failed} 项`)
  } catch (err) {
    ElMessage.error(err.response?.data?.detail || err.message || '回滚失败')
  } finally {
    rolling.value = false
  }
}

watch(
  () => props.runId,
  () => {
    loaded.value = false
    operations.value = []
    counts.value = null
    results.value = {}
    error.value = ''
    open.value = props.autoLoad
    if (open.value) load()
  },
)

defineExpose({ reload: load })
</script>

<style scoped>
.ops-panel {
  margin-top: 6px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-card-2);
  padding: 6px 10px;
  font-size: var(--font-xs);
}

.ops-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.ops-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: none;
  background: transparent;
  padding: 2px 0;
  cursor: pointer;
  color: var(--text-2);
  font-size: var(--font-xs);
}

.ops-toggle:hover {
  color: var(--text-1);
}

.ops-counts {
  color: var(--text-3);
}

.ops-flex {
  flex: 1 1 auto;
}

.ops-hint {
  margin-top: 6px;
  color: var(--text-3);
}

.ops-error {
  margin-top: 6px;
  color: var(--danger-text);
}

.ops-list {
  margin-top: 6px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-height: 260px;
  overflow: auto;
}

.ops-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 4px 0;
  border-bottom: 1px dashed var(--border);
  color: var(--text-2);
}

.ops-row:last-child {
  border-bottom: none;
}

.ops-row.denied {
  opacity: 0.85;
}

.ops-row.undone .ops-summary {
  text-decoration: line-through;
}

.ops-step {
  flex: none;
  width: 18px;
  text-align: right;
  color: var(--text-3);
  font-family: var(--font-mono);
}

.ops-name {
  flex: none;
  color: var(--text-1);
  font-weight: 600;
}

.ops-summary {
  flex: 1 1 180px;
  min-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ops-source {
  flex: none;
  color: var(--primary-text);
}

.ops-reason,
.ops-note {
  color: var(--text-3);
}

.ops-note.fail {
  color: var(--danger-text);
}
</style>
