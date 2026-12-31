<template>
  <div class="settings-pane">
    <div class="pane-head">
      <div class="pane-title">系统与维护</div>
      <div class="pane-sub">{{ deploymentSub }}</div>
    </div>

    <div class="settings-section">
      <div class="settings-label-row">
        <div class="settings-label">运行自检</div>
        <el-button size="small" :loading="doctorLoading" @click="loadDoctor">重新自检</el-button>
      </div>
      <el-alert
        v-if="doctor"
        :type="doctorAlert.type"
        :title="doctorAlert.title"
        :description="doctorAlert.desc"
        :closable="false"
        show-icon
      />
      <div v-if="doctor" class="doctor-list">
        <div v-for="item in doctor.checks" :key="item.id" class="doctor-item">
          <el-tag :type="levelTag(item.level)" size="small" effect="plain">
            {{ levelText(item.level) }}
          </el-tag>
          <div class="doctor-body">
            <div class="doctor-title">{{ item.title }}</div>
            <div v-if="item.detail" class="doctor-detail">{{ item.detail }}</div>
            <div v-if="item.hint" class="doctor-hint">{{ item.hint }}</div>
            <div v-if="doctorFixes(item).length" class="doctor-item-fix">
              <el-button
                v-for="fix in doctorFixes(item)"
                :key="fix.id"
                size="small"
                plain
                :type="item.level === 'ok' && fix.id === 'recheck' ? 'default' : 'primary'"
                :loading="fixLoadingId === `${item.id}:${fix.id}`"
                @click="runDoctorFix(item, fix)"
              >
                {{ fix.label }}
              </el-button>
            </div>
          </div>
        </div>
      </div>
      <div v-else class="settings-tip">{{ doctorError || '正在自检…' }}</div>
    </div>

    <div class="settings-section">
      <div class="settings-label-row">
        <div class="settings-label">访问令牌（API Token）</div>
        <el-tag :type="tokenSaved ? 'success' : 'info'" size="small" effect="plain">
          {{ tokenSaved ? '本浏览器已保存' : '本浏览器未保存' }}
        </el-tag>
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">当前令牌</span>
          <span class="storage-size">{{ tokenMasked || '—' }}</span>
          <span class="generic-hint">{{ tokenAuthHint }}</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">设置新令牌</span>
          <el-input
            v-model="tokenInput"
            type="password"
            size="small"
            show-password
            clearable
            class="token-input"
            placeholder="粘贴部署时配置的 ZHIWEN_API_TOKEN"
          />
        </div>
      </div>
      <div class="settings-actions">
        <el-button
          type="primary"
          size="small"
          :loading="tokenSaving"
          :disabled="!tokenInput.trim()"
          @click="saveToken"
        >
          保存并验证
        </el-button>
        <el-button size="small" :loading="tokenTesting" :disabled="!tokenSaved" @click="testToken">
          验证当前令牌
        </el-button>
        <el-button size="small" :disabled="!tokenSaved" @click="removeToken">清除令牌</el-button>
      </div>
      <div class="settings-tip">
        <template v-if="isDesktopShell">
          桌面端：连接启用了 ZHIWEN_API_TOKEN 的后端（如远程服务器）时需要填写；令牌只保存在本机 localStorage。
        </template>
        <template v-else>
          网页服务器：部署方在环境变量 ZHIWEN_API_TOKEN 中设置后，各浏览器首次访问需输入一次并记住令牌
          （只保存在本机 localStorage）；后端轮换后所有设备都要更新。
        </template>
        验证请求走 /api/health，只报告 HTTP 状态，不回显令牌。
      </div>
    </div>

    <div class="settings-section">
      <div class="settings-label-row">
        <div class="settings-label">存储占用</div>
        <el-button size="small" :loading="storageLoading" @click="loadStorage">刷新</el-button>
      </div>
      <template v-if="storage">
        <div v-if="storage.disk" class="storage-disk">
          <div class="storage-disk-text">
            磁盘可用 {{ formatBytes(storage.disk.free) }} / 共 {{ formatBytes(storage.disk.total) }}
            （已用 {{ storage.disk.percent }}%）
          </div>
          <el-progress
            :percentage="Math.min(storage.disk.percent, 100)"
            :status="diskStatus"
            :stroke-width="10"
            :show-text="false"
          />
        </div>
        <div class="generic-form">
          <div v-for="item in storage.categories" :key="item.key" class="generic-row">
            <span class="generic-label">{{ item.label }}</span>
            <span class="storage-size">{{ formatBytes(item.bytes) }}</span>
            <span class="generic-hint">
              {{ item.files != null ? `${item.files} 个文件` : item.path || '' }}
            </span>
          </div>
        </div>
        <div class="settings-tip">
          元数据明细：
          <span v-for="item in storage.meta_breakdown" :key="item.key" class="storage-meta">
            {{ item.label }} {{ formatBytes(item.bytes) }}
          </span>
        </div>
      </template>
      <div v-else class="settings-tip">{{ storageError || '正在统计…' }}</div>
    </div>

    <div class="settings-section">
      <div class="settings-label-row">
        <div class="settings-label">成本护栏（月度预算）</div>
        <el-button size="small" :loading="costLoading" @click="loadCostSummary">刷新</el-button>
      </div>
      <div v-if="costSummary" class="cost-summary">
        <span>
          本月估算
          <b>¥{{ costSummary.spent_cny ?? 0 }}</b>
          / 预算
          <b>{{ costSummary.enabled ? `¥${costSummary.budget_cny}` : '未启用' }}</b>
          （{{ costSummary.month }}）
        </span>
        <el-tag :type="costTag" size="small" effect="plain">{{ costText }}</el-tag>
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">月度预算（元）</span>
          <el-input-number
            v-model="toolsForm.cost_budget_monthly_cny"
            :min="0"
            :max="1000000"
            :step="10"
            :precision="2"
            size="small"
          />
          <span class="generic-hint">0 = 关闭护栏（仅统计用量）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">预警比例</span>
          <el-input-number
            v-model="toolsForm.cost_warn_ratio"
            :min="0.1"
            :max="1"
            :step="0.05"
            :precision="2"
            size="small"
          />
          <span class="generic-hint">0.8 = 用掉 80% 预算时在自检里提示</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">超预算动作</span>
          <el-select v-model="toolsForm.cost_guard_action" size="small">
            <el-option label="仅提醒" value="warn" />
            <el-option label="拦截新请求" value="block" />
          </el-select>
          <span class="generic-hint">拦截时新的 Agent 请求返回 402（code=cost_budget_exceeded）</span>
        </div>
      </div>
      <div class="settings-actions">
        <el-button type="primary" size="small" :loading="toolsSaving" @click="saveCostGuard">
          保存成本护栏
        </el-button>
        <SettingsDefaultsButton :busy="resettingDefaults" @click="resetCostDefaults" />
      </div>
      <div class="settings-tip">
        估算口径与「运行记录 → 用量」一致（按模型单价与峰谷时段、USD→CNY，非账单）；从本月 1 日起累计。
      </div>
    </div>

    <div class="settings-section">
      <div class="settings-label">保留策略（天，0 = 不自动清理；每日后台执行一次）</div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">运行轨迹（traces）</span>
          <el-input-number
            v-model="toolsForm.retention_traces_days"
            :min="0"
            :max="3650"
            size="small"
          />
          <span class="generic-hint">删除超过该天数的 opensearch_meta/traces/*.jsonl（同时清理权限审计 audit/*.jsonl 与工作区 pre-image 快照 workspace_backup）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">OCR 页缓存</span>
          <el-input-number
            v-model="toolsForm.retention_ocr_cache_days"
            :min="0"
            :max="3650"
            size="small"
          />
          <span class="generic-hint">删除长期未用的页缓存目录（重建索引时会重新生成）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">运行记录（agent_runs）</span>
          <el-input-number
            v-model="toolsForm.retention_agent_runs_days"
            :min="0"
            :max="3650"
            size="small"
          />
          <span class="generic-hint">清理历史运行与用量记录（用量面板只保留期内数据）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">会话（不可恢复）</span>
          <el-input-number
            v-model="toolsForm.retention_conversations_days"
            :min="0"
            :max="3650"
            size="small"
          />
          <span class="generic-hint">删除超过该天数未更新的会话及其消息/运行记录；默认关闭</span>
        </div>
      </div>
      <div class="settings-actions">
        <el-button type="primary" size="small" :loading="toolsSaving" @click="saveToolsSettings">
          保存保留策略
        </el-button>
        <el-button size="small" :loading="cleanupLoading" @click="previewCleanup">
          预览可清理
        </el-button>
        <el-button type="warning" size="small" :loading="cleanupLoading" @click="confirmCleanup">
          立即清理
        </el-button>
        <SettingsDefaultsButton :busy="resettingDefaults" @click="resetRetentionDefaults" />
      </div>
      <div v-if="cleanupLines.length" class="cleanup-result">
        <div v-for="line in cleanupLines" :key="line">{{ line }}</div>
      </div>
      <div class="settings-tip">
        文档、历史版本归档与备份不参与自动清理；OpenSearch 物理索引从文档重建，不在清理范围。
      </div>
    </div>

    <div class="settings-section">
      <div class="settings-label-row">
        <div class="settings-label">密钥存储（OS 凭据库）</div>
        <el-button size="small" :loading="secretStoreLoading" @click="loadSecretStore">刷新</el-button>
      </div>
      <template v-if="secretStore">
        <div class="generic-form">
          <div class="generic-row">
            <span class="generic-label">可用后端</span>
            <span class="storage-size">{{ secretStore.available ? secretStore.backend : '不可用' }}</span>
            <span class="generic-hint">{{ secretBackendHint }}</span>
          </div>
          <div class="generic-row">
            <span class="generic-label">当前存储位置</span>
            <span class="storage-size">{{ secretStore.mode === 'os' ? 'OS 凭据库（密文）' : '数据库明文' }}</span>
            <span class="generic-hint">
              数据库明文 {{ secretStore.plaintext.total }} 项 · 引用 {{ secretStore.refs.total }} 项 · 密文条目 {{ secretStore.stored_secrets }} 个
            </span>
          </div>
        </div>
        <div class="settings-actions">
          <el-button
            type="primary"
            size="small"
            :loading="secretStoreMigrating"
            :disabled="!secretStore.available || secretStore.plaintext.total === 0"
            @click="confirmMigrateSecretStore"
          >
            迁移到 OS 凭据库
          </el-button>
          <el-button
            size="small"
            type="warning"
            plain
            :loading="secretStoreMigrating"
            :disabled="secretStore.mode !== 'os'"
            @click="confirmRevertSecretStore"
          >
            迁回数据库（明文）
          </el-button>
        </div>
      </template>
      <div v-else class="settings-tip">{{ secretStoreError || '正在读取…' }}</div>
      <div class="settings-tip">
        {{ secretStore?.scope_note || '把数据库 app_meta 中的 API Key、供应商/嵌入重排模型密钥与 MCP 密钥迁到系统凭据库（Windows DPAPI 或已安装的 keyring），数据库只保留引用，读取时在进程内透明解密。' }}
        局限：同用户进程仍可解密，只防其他用户/离线磁盘与数据库备份；迁回数据库会把明文写回 DB。
      </div>
    </div>

    <div class="settings-section">
      <div class="settings-label-row">
        <div class="settings-label">关于与诊断</div>
        <el-tag size="small" effect="plain">v{{ appVersion || doctor?.version || '1.0.0' }}</el-tag>
      </div>
      <div class="settings-actions">
        <el-button size="small" @click="showWhatsNew">查看更新内容</el-button>
        <el-button size="small" :loading="exportingDiagnostics" @click="downloadDiagnostics">
          导出诊断包
        </el-button>
        <a
          class="settings-link-btn"
          :href="GITHUB_ISSUES_URL"
          target="_blank"
          rel="noopener noreferrer"
        >
          反馈问题（GitHub Issues）
        </a>
        <a
          class="settings-link-btn"
          :href="CHANGELOG_URL"
          target="_blank"
          rel="noopener noreferrer"
        >
          完整更新日志
        </a>
      </div>
      <div class="settings-tip">
        诊断包（JSON）包含应用版本、脱敏后的设置、健康检查、运行自检、最近运行摘要与后端/桌面日志尾部；
        API 密钥与 Token 在导出前会替换为 ***，可附在 GitHub Issue 中。
      </div>
    </div>

    <div class="settings-section">
      <div class="settings-label">配置导入 / 恢复默认</div>
      <div class="settings-actions">
        <el-button size="small" :loading="importingSettings" @click="pickImportFile">
          导入设置（JSON）
        </el-button>
        <el-button
          size="small"
          type="warning"
          plain
          :loading="resettingSettings"
          @click="confirmResetSettings"
        >
          恢复默认设置
        </el-button>
        <input
          ref="importFileInput"
          type="file"
          accept="application/json,.json"
          class="import-file-input"
          tabindex="-1"
          aria-hidden="true"
          @change="onImportFileChange"
        />
      </div>
      <div class="settings-tip">
        导入只接受设置页可调项（与导出的脱敏 JSON 同格式），跳过未知键并覆盖同名项；不含 API 密钥的项导入后保持当前值。
        恢复默认会清除全部设置页覆盖项（含供应商/嵌入重排列表、白名单等，API 密钥覆盖也会清除），需二次确认。
      </div>
    </div>

    <div class="settings-section">
      <div class="settings-label">数据导出</div>
      <div class="settings-actions">
        <el-button size="small" :loading="exportingConversations" @click="downloadAllConversations">
          导出全部会话（JSON）
        </el-button>
        <el-button size="small" :loading="exportingSettings" @click="downloadSettings">
          导出设置（脱敏 JSON）
        </el-button>
      </div>
      <div class="settings-tip">
        会话导出含消息与来源（不含工具轨迹）；单个会话在对话页「更多 → 导出对话」导出 Markdown。
        设置导出只包含设置页保存过的覆盖项，默认脱敏；需要含密钥的迁移包时用
        `POST /api/settings/export`（`{"include_keys": true, "confirm_plaintext_keys": true}`，CLI/curl，谨慎保管）。
      </div>
    </div>
  </div>
</template>

<script setup>
/**
 * 设置页 · 诊断与存储面板（2026-11-25）：
 * 运行自检（/api/doctor）+ 存储占用（/api/storage）+ 保留策略保存与清理。
 * 保留天数走 useSettingsForm 的共享表单（与其它设置页同一保存入口）。
 */
import { computed, inject, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import {
  controlOcr,
  exportConversations,
  exportDiagnostics,
  exportSettings,
  getCostSummary,
  getDoctor,
  getSecretStoreStatus,
  getStorage,
  importSettings,
  migrateSecretStore,
  refreshIndex,
  resetSettings,
  revertSecretStore,
  runStorageCleanup,
  setCapabilityEnabled,
  warmModels,
} from '../../api'
import {
  clearStoredApiToken,
  getStoredApiToken,
  setStoredApiToken,
} from '../../api/client.js'
import { saveBlob } from '../../utils/download'
import { desktopShell } from '../../utils/desktopShell.js'
import { CHANGELOG_URL, GITHUB_ISSUES_URL } from '../../utils/whatsNew.js'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import { COST_PAGE_KEYS, RETENTION_PAGE_KEYS } from '../../utils/settingsPageKeys.js'

const router = useRouter()
const settingsControls = inject('settingsControls', null)
// 桌面端实际版本（app.getVersion，0.3.x）；网页版回退后端 doctor.version
const appVersion = ref('')
// 部署形态（桌面壳 vs 网页服务器）：只影响文案与运维重点，不改动任何设置键
const isDesktopShell = desktopShell.available
const deploymentSub = computed(() =>
  isDesktopShell
    ? '桌面端后端：运行自检 · 存储占用 · 保留策略 · 成本护栏 · 配置导入导出'
    : '网页服务器：运行自检 · 访问令牌 · 存储占用 · 保留策略 · 成本护栏 · 配置导入导出',
)
const { toolsForm, toolsSaving, saveToolsSettings, resetToDefaults } = inject('settingsForm')
const reloadSettings = inject('settingsForm')?.reloadSettings || (() => Promise.resolve())
const resettingDefaults = ref(false)
async function resetWithKeys(keys, message, successText) {
  if (resettingDefaults.value) return
  resettingDefaults.value = true
  try {
    const ok = await resetToDefaults(keys, { message, successText })
    if (ok) await loadCostSummary()
  } finally {
    resettingDefaults.value = false
  }
}
function resetCostDefaults() {
  return resetWithKeys(
    COST_PAGE_KEYS,
    '将清除「成本护栏」保存过的覆盖项（月度预算、预警比例、超预算动作），恢复默认值（环境变量/.env 配置不受影响）。确定继续吗？',
    '已恢复成本护栏默认值',
  )
}
function resetRetentionDefaults() {
  return resetWithKeys(
    RETENTION_PAGE_KEYS,
    '将清除「保留策略」保存过的覆盖项（轨迹/OCR 缓存/运行记录/会话的保留天数），恢复默认值（环境变量/.env 配置不受影响）。已清理的数据无法恢复。确定继续吗？',
    '已恢复保留策略默认值',
  )
}

const doctor = ref(null)
const doctorError = ref('')
const doctorLoading = ref(false)
const storage = ref(null)
const storageError = ref('')
const storageLoading = ref(false)
const cleanupLoading = ref(false)
const cleanupLines = ref([])
const costSummary = ref(null)
const costLoading = ref(false)
const secretStore = ref(null)
const secretStoreError = ref('')
const secretStoreLoading = ref(false)
const secretStoreMigrating = ref(false)
const secretBackendHint = computed(() => {
  const info = secretStore.value
  if (!info) return ''
  if (!info.available) return '当前平台没有可用的系统凭据库（Windows DPAPI 或已安装的 keyring），密钥保持数据库明文'
  if (info.backend === 'dpapi') return 'Windows DPAPI（用户作用域；密文绑定当前用户与密钥名）'
  if (info.backend === 'keyring') return '系统钥匙串（keyring）'
  return info.backend
})
const exportingConversations = ref(false)
const exportingSettings = ref(false)
const fixLoadingId = ref('')
const exportingDiagnostics = ref(false)
const importingSettings = ref(false)
const resettingSettings = ref(false)
const importFileInput = ref(null)

// ---- 访问令牌（本浏览器 localStorage）----
const tokenInput = ref('')
const tokenSaved = ref(Boolean(getStoredApiToken()))
const tokenSaving = ref(false)
const tokenTesting = ref(false)

const authCheck = computed(() => doctor.value?.checks?.find((item) => item.id === 'auth'))
const authEnforced = computed(() => String(authCheck.value?.detail || '').includes('已启用'))
const tokenAuthHint = computed(() => {
  const detail = String(authCheck.value?.detail || '')
  if (detail.includes('未设置')) return '后端未启用 Token：请求无需令牌，可留空'
  if (authEnforced.value) return '后端已启用 Token：每台浏览器首次输入一次'
  return '后端认证状态见上方自检'
})
const tokenMasked = computed(() => {
  const token = tokenSaved.value ? getStoredApiToken() : ''
  if (!token) return ''
  if (token.length <= 10) return '••••••'
  return `${token.slice(0, 4)}…${token.slice(-4)}`
})

async function probeTokenStatus(token) {
  const response = await fetch('/api/health', {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
  return response.status
}

function describeProbe(status) {
  if (status === 401) return { type: 'error', text: '令牌无效（401）：请核对部署配置的 ZHIWEN_API_TOKEN' }
  if (status >= 200 && status < 300) {
    if (!authCheck.value) return { type: 'success', text: '令牌有效（请求通过）' }
    return authEnforced.value
      ? { type: 'success', text: '令牌有效' }
      : { type: 'info', text: '请求通过（后端未启用 Token 认证）' }
  }
  return { type: 'warning', text: `验证返回 HTTP ${status}` }
}

async function saveToken() {
  const value = tokenInput.value.trim()
  if (!value) return
  tokenSaving.value = true
  try {
    setStoredApiToken(value)
    tokenSaved.value = true
    tokenInput.value = ''
    const result = describeProbe(await probeTokenStatus(value))
    if (result.type === 'success') ElMessage.success('令牌有效，已保存')
    else if (result.type === 'info') ElMessage.info('令牌已保存（后端未启用 Token 认证，不会校验）')
    else ElMessage[result.type](`已保存，但${result.text}`)
    await loadDoctor()
  } catch {
    ElMessage.warning('令牌已保存，但验证请求失败（后端未启动或网络不可达）')
  } finally {
    tokenSaving.value = false
  }
}

async function testToken() {
  tokenTesting.value = true
  try {
    const result = describeProbe(await probeTokenStatus(getStoredApiToken()))
    ElMessage[result.type](result.text)
  } catch {
    ElMessage.error('验证请求失败（后端未启动或网络不可达）')
  } finally {
    tokenTesting.value = false
  }
}

async function removeToken() {
  try {
    await ElMessageBox.confirm(
      '清除后本浏览器不再携带令牌，受保护的请求会返回 401 并重新弹窗。',
      '清除 API Token',
      { type: 'warning', confirmButtonText: '清除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  clearStoredApiToken()
  tokenSaved.value = false
  ElMessage.success('已清除本浏览器保存的令牌')
}

const LEVEL_TEXT = { ok: '正常', warn: '注意', error: '异常' }
const LEVEL_TAG = { ok: 'success', warn: 'warning', error: 'danger' }

const COST_LEVEL_TEXT = {
  off: '未启用',
  ok: '正常',
  warn: '接近预算',
  over: '已超预算',
  unknown: '统计失败',
}
const costText = computed(() => COST_LEVEL_TEXT[costSummary.value?.level] || '未知')
const costTag = computed(() => {
  const level = costSummary.value?.level
  if (level === 'over') return 'danger'
  if (level === 'warn') return 'warning'
  if (level === 'ok') return 'success'
  return 'info'
})

const levelText = (level) => LEVEL_TEXT[level] || level
const levelTag = (level) => LEVEL_TAG[level] || 'info'

const doctorAlert = computed(() => {
  if (!doctor.value) return { type: 'info', title: '', desc: '' }
  const { summary, status } = doctor.value
  const counts = `正常 ${summary.ok} · 注意 ${summary.warn} · 异常 ${summary.error}`
  if (status === 'error') {
    return { type: 'error', title: '发现需要处理的问题', desc: counts }
  }
  if (status === 'warn') {
    return { type: 'warning', title: '整体可用，有需要留意的项', desc: counts }
  }
  return { type: 'success', title: '全部检查通过', desc: counts }
})

const diskStatus = computed(() => {
  const percent = storage.value?.disk?.percent
  if (percent == null) return ''
  if (percent >= 95) return 'exception'
  if (percent >= 85) return 'warning'
  return 'success'
})

function formatBytes(value) {
  if (value == null) return '—'
  if (value < 1024) return `${value} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let size = value / 1024
  let unit = 0
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024
    unit += 1
  }
  return `${size.toFixed(size >= 100 ? 0 : 1)} ${units[unit]}`
}

// 修复按钮列表（兼容旧单 fix 字段；OCR 检查按状态提供 启动/预热/重新检测 等多个操作）
function doctorFixes(item) {
  const list = Array.isArray(item?.fixes) ? item.fixes : []
  if (list.length) return list.filter((fix) => fix && fix.id)
  return item?.fix?.id ? [item.fix] : []
}

let ocrPollTimer = null
let ocrPollAttempts = 0
function scheduleOcrPoll() {
  if (ocrPollTimer) {
    clearTimeout(ocrPollTimer)
    ocrPollTimer = null
  }
  const ocr = doctor.value?.checks?.find((item) => item.id === 'ocr')
  const state = ocr?.worker?.state
  if (state !== 'starting') {
    ocrPollAttempts = 0
    return
  }
  if (ocrPollAttempts >= 30) return
  ocrPollAttempts += 1
  ocrPollTimer = setTimeout(() => {
    loadDoctor()
  }, 4000)
}

async function loadDoctor() {
  doctorLoading.value = true
  doctorError.value = ''
  try {
    doctor.value = await getDoctor()
  } catch (error) {
    doctor.value = null
    doctorError.value = error.response?.data?.detail || '自检失败（后端未启动或接口不可用）'
  } finally {
    doctorLoading.value = false
    scheduleOcrPoll()
  }
}

async function loadStorage() {
  storageLoading.value = true
  storageError.value = ''
  try {
    storage.value = await getStorage()
  } catch (error) {
    storage.value = null
    storageError.value = error.response?.data?.detail || '存储统计失败'
  } finally {
    storageLoading.value = false
  }
}

async function loadCostSummary() {
  costLoading.value = true
  try {
    costSummary.value = await getCostSummary()
  } catch (error) {
    costSummary.value = null
    ElMessage.error(error.response?.data?.detail || '读取成本状态失败')
  } finally {
    costLoading.value = false
  }
}

async function saveCostGuard() {
  await saveToolsSettings()
  await loadCostSummary()
}

function dateStamp() {
  const now = new Date()
  const pad = (value) => String(value).padStart(2, '0')
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}`
}

async function downloadAllConversations() {
  exportingConversations.value = true
  try {
    const response = await exportConversations()
    saveBlob(response.data, `zhiwen-conversations-${dateStamp()}.json`)
    ElMessage.success('已导出全部会话')
  } catch {
    ElMessage.error('导出会话失败')
  } finally {
    exportingConversations.value = false
  }
}

async function downloadSettings() {
  exportingSettings.value = true
  try {
    const response = await exportSettings(false)
    saveBlob(response.data, `zhiwen-settings-${dateStamp()}.json`)
    ElMessage.success('已导出设置（脱敏）')
  } catch {
    ElMessage.error('导出设置失败')
  } finally {
    exportingSettings.value = false
  }
}

function showWhatsNew() {
  if (settingsControls?.openWhatsNew) {
    settingsControls.openWhatsNew()
    return
  }
  window.dispatchEvent(new CustomEvent('zhiwen:open-whats-new'))
}

async function downloadDiagnostics() {
  exportingDiagnostics.value = true
  try {
    let desktopPayload = null
    if (desktopShell.available) {
      const info = await desktopShell.readDiagnosticsLogs()
      desktopPayload = {
        environment: 'desktop',
        version: info?.appVersion || '',
        platform: info?.platform || '',
        logs: Array.isArray(info?.files) ? info.files : [],
      }
    }
    const data = await exportDiagnostics({ desktop: desktopPayload })
    saveBlob(
      new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }),
      `zhiwen-diagnostics-${dateStamp()}.json`,
    )
    ElMessage.success('诊断包已导出（已脱敏）')
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '导出诊断包失败')
  } finally {
    exportingDiagnostics.value = false
  }
}

function pickImportFile() {
  if (importFileInput.value) {
    importFileInput.value.value = ''
    importFileInput.value.click()
  }
}

async function onImportFileChange(event) {
  const file = event.target?.files?.[0]
  if (!file) return
  importingSettings.value = true
  try {
    let parsed
    try {
      parsed = JSON.parse(await file.text())
    } catch {
      ElMessage.error('文件不是有效的 JSON')
      return
    }
    const overrides = parsed && typeof parsed === 'object' && parsed.overrides && typeof parsed.overrides === 'object'
      ? parsed.overrides
      : parsed
    if (!overrides || typeof overrides !== 'object' || Array.isArray(overrides)) {
      ElMessage.error('没有可导入的设置项')
      return
    }
    try {
      await ElMessageBox.confirm(
        '将把文件中的设置覆盖项写入当前配置（覆盖同名项，未知键会被跳过）。',
        '导入设置',
        { type: 'warning', confirmButtonText: '导入', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
    const result = await importSettings({ overrides })
    await reloadSettings()
    const skipped = result?.skipped ? `，跳过 ${result.skipped} 项` : ''
    ElMessage.success(`已导入 ${result?.applied ?? 0} 项设置${skipped}`)
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '导入失败')
  } finally {
    importingSettings.value = false
    if (importFileInput.value) importFileInput.value.value = ''
  }
}

async function confirmResetSettings() {
  try {
    await ElMessageBox.confirm(
      '恢复默认会清除所有设置页保存过的覆盖项（包括供应商列表、嵌入/重排模型列表、命令白名单等）。',
      '恢复默认设置',
      { type: 'warning', confirmButtonText: '继续', cancelButtonText: '取消' },
    )
    await ElMessageBox.confirm(
      '再次确认：被清除的覆盖项包含 API 密钥覆盖，清除后需重新配置；该操作不可撤销。',
      '二次确认',
      { type: 'warning', confirmButtonText: '确认恢复默认', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  resettingSettings.value = true
  try {
    const result = await resetSettings({})
    await reloadSettings()
    ElMessage.success(`已恢复默认（清除 ${result?.cleared?.length ?? 0} 项覆盖）`)
    loadDoctor()
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '恢复默认失败')
  } finally {
    resettingSettings.value = false
  }
}

async function runDoctorFix(item, fixArg = null) {
  const fix = fixArg && fixArg.id ? fixArg : item?.fix
  if (!fix?.id) return
  const loadingKey = `${item.id}:${fix.id}`
  fixLoadingId.value = loadingKey
  try {
    if (fix.id === 'recheck') {
      ocrPollAttempts = 0
      await loadDoctor()
    } else if (fix.id === 'start_ocr' || fix.id === 'warm_ocr') {
      ocrPollAttempts = 0
      const action = fix.id === 'start_ocr' ? 'start' : 'warm'
      const res = await controlOcr(action)
      if (!res?.ok) {
        ElMessage.error(res?.detail || 'OCR Worker 操作失败')
      } else {
        ElMessage.success(res?.detail || (action === 'start' ? '已启动 OCR Worker' : '已开始预热 OCR 模型'))
      }
      await loadDoctor()
    } else if (fix.id === 'enable_ocr') {
      await setCapabilityEnabled('ocr', true)
      ElMessage.success('OCR 扩展已启用')
      await loadDoctor()
    } else if (fix.id === 'open_extensions') {
      settingsControls?.close?.()
      if (settingsControls?.openTab) settingsControls.openTab('extensions')
    } else if (fix.id === 'refresh_index') {
      await refreshIndex()
      ElMessage.success('已应用增量索引')
      await loadDoctor()
    } else if (fix.id === 'warm_models') {
      await warmModels()
      ElMessage.success('已预热本地模型')
      await loadDoctor()
    } else if (fix.id === 'open_kb') {
      settingsControls?.close?.()
      router.push({ path: '/knowledge' })
    } else if (fix.id === 'open_logs') {
      const opened = desktopShell.openLogs()
      if (!opened) {
        ElMessage.info('日志位置：backend/logs/app.log、backend/uvicorn.err.log（桌面端可在应用内打开日志目录）')
      }
    } else if (fix.id === 'open_settings') {
      if (settingsControls?.openTab) settingsControls.openTab(fix.tab || 'models')
    }
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '操作失败')
  } finally {
    fixLoadingId.value = ''
  }
}

function describeCleanup(result) {
  const labels = {
    traces: '运行轨迹',
    ocr_cache: 'OCR 页缓存',
    tool_results: '大工具输出',
    audit: '权限审计 JSONL',
    workspace_backup: '工作区 pre-image 快照',
    agent_runs: '运行记录',
    conversations: '会话',
  }
  const fileKeys = ['traces', 'ocr_cache', 'tool_results', 'audit', 'workspace_backup']
  const lines = []
  if (result.dry_run) lines.push('预览结果（未删除）：')
  for (const key of [...fileKeys, 'agent_runs', 'conversations']) {
    const item = result[key]
    if (!item) continue
    if (key === 'agent_runs' || key === 'conversations') {
      if (item.days > 0) lines.push(`${labels[key]}：${item.rows} 条（保留 ${item.days} 天）`)
    } else if (item.days > 0) {
      lines.push(
        `${labels[key]}：${item.files} 个文件 / ${formatBytes(item.bytes)}（保留 ${item.days} 天）`,
      )
    }
  }
  if (result.db_connected === false) lines.push('数据库未连接：跳过运行记录/会话清理')
  if (result.errors?.length) lines.push(`错误：${result.errors.join('；')}`)
  return lines.length ? lines : ['没有可清理的数据']
}

async function previewCleanup() {
  cleanupLoading.value = true
  try {
    const result = await runStorageCleanup(true)
    cleanupLines.value = describeCleanup(result)
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '预览失败')
  } finally {
    cleanupLoading.value = false
  }
}

async function confirmCleanup() {
  try {
    await ElMessageBox.confirm(
      '将按当前保留策略删除过期数据（会话删除不可恢复）。建议先「预览可清理」。',
      '确认清理',
      { type: 'warning', confirmButtonText: '执行清理', cancelButtonText: '取消' },
    )
  } catch (error) {
    if (error === 'cancel' || error === 'close') return
    return
  }
  cleanupLoading.value = true
  try {
    const result = await runStorageCleanup(false)
    cleanupLines.value = describeCleanup(result)
    ElMessage.success('清理完成')
    await Promise.all([loadStorage(), loadDoctor()])
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '清理失败')
  } finally {
    cleanupLoading.value = false
  }
}

async function loadSecretStore() {
  secretStoreLoading.value = true
  secretStoreError.value = ''
  try {
    secretStore.value = await getSecretStoreStatus()
  } catch (error) {
    secretStore.value = null
    secretStoreError.value = error.response?.data?.detail || '读取密钥存储状态失败'
  } finally {
    secretStoreLoading.value = false
  }
}

async function confirmMigrateSecretStore() {
  try {
    await ElMessageBox.confirm(
      '将把数据库中 app_meta 里的明文 API Key / MCP 密钥加密迁移到系统凭据库，数据库只保留引用；迁移后本机同一用户进程仍可透明读取。',
      '迁移密钥到 OS 凭据库',
      { type: 'warning', confirmButtonText: '迁移', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  secretStoreMigrating.value = true
  try {
    const res = await migrateSecretStore()
    secretStore.value = res?.status || secretStore.value
    const migrated = res?.migrated || {}
    ElMessage.success(
      `已迁移 ${migrated.overrides ?? 0} 项设置密钥、${migrated.mcp_servers ?? 0} 项 MCP 密钥`,
    )
    await reloadSettings()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '迁移失败')
  } finally {
    secretStoreMigrating.value = false
  }
}

async function confirmRevertSecretStore() {
  try {
    await ElMessageBox.confirm(
      '迁回后密钥将以明文写回数据库并清空凭据库密文（数据库备份/导出即可读到明文）。',
      '迁回数据库（明文）',
      { type: 'warning', confirmButtonText: '迁回', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  secretStoreMigrating.value = true
  try {
    const res = await revertSecretStore()
    secretStore.value = res?.status || secretStore.value
    ElMessage.success('已迁回数据库明文存储')
    await reloadSettings()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '迁回失败')
  } finally {
    secretStoreMigrating.value = false
  }
}

onMounted(() => {
  loadDoctor()
  loadStorage()
  loadCostSummary()
  loadSecretStore()
  if (desktopShell.available) {
    desktopShell.getAppVersion().then((version) => {
      if (version) appVersion.value = version
    })
  }
})

onBeforeUnmount(() => {
  if (ocrPollTimer) {
    clearTimeout(ocrPollTimer)
    ocrPollTimer = null
  }
})
</script>
