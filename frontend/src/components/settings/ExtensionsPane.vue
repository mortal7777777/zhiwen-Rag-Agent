<template>
  <div class="pane">
    <div class="pane-head">
      <div class="pane-title">扩展</div>
      <div class="pane-sub">核心保持轻量；知识库与 OCR 等重能力按需安装 / 启用 / 升级</div>
    </div>

    <section class="settings-section">
      <div class="ext-card ext-core">
        <div class="ext-card-head">
          <div class="ext-icon core-icon">
            <el-icon :size="19"><Grid /></el-icon>
          </div>
          <div class="ext-heading">
            <div class="ext-title">
              {{ core?.name || '智能体核心' }}
              <span class="ext-pill builtin">内置 · 常开</span>
            </div>
            <div class="ext-desc">{{ core?.description || '对话、工具调用、受控执行、提示词与记忆' }}</div>
          </div>
          <span class="ext-status ready">已就绪</span>
        </div>
        <div class="ext-foot">
          <span class="ext-req">必需依赖：MySQL</span>
          <span class="ext-foot-note">无需 OpenSearch / PaddleOCR，安装即用</span>
        </div>
      </div>
    </section>

    <section class="settings-section">
      <div class="ext-section-head">
        <div class="settings-label">可选扩展</div>
        <div class="ext-section-actions">
          <el-button size="small" text @click="openAttachDialog">接入已有服务</el-button>
          <el-button size="small" text @click="openSourceDialog">下载源与签名</el-button>
          <el-button size="small" text :loading="state.loading || detail.loading" @click="refresh">
            <el-icon :size="14" class="ext-refresh-icon"><Refresh /></el-icon>
            刷新状态
          </el-button>
        </div>
      </div>
      <div v-if="state.error || detail.error" class="ext-error">
        状态读取失败：{{ state.error || detail.error }}
      </div>
      <div v-if="!extensions.length && !state.loading && !detail.loading" class="ext-empty">
        暂未发现可用扩展
      </div>
      <div class="ext-grid">
        <article
          v-for="ext in extensions"
          :key="ext.id"
          class="ext-card"
          :class="{ 'is-enabled': ext.enabled, 'is-disabled': !ext.enabled }"
        >
          <div class="ext-card-head">
            <div class="ext-icon" :class="ext.id === 'knowledge_base' ? 'kb-icon' : 'ocr-icon'">
              <el-icon :size="19"><component :is="iconFor(ext.id)" /></el-icon>
            </div>
            <div class="ext-heading">
              <div class="ext-title">
                {{ ext.name }}
                <span v-if="ext.version" class="ext-pill">v{{ ext.version }}</span>
                <span v-if="actionsFor(ext).badge === '已安装'" class="ext-pill installed">已安装</span>
                <span v-else-if="actionsFor(ext).badge === '开发环境'" class="ext-pill">开发环境</span>
                <span v-if="actionsFor(ext).badge === '可升级'" class="ext-pill upgrade">
                  可升级 · v{{ actionsFor(ext).availableVersion }}
                </span>
              </div>
              <div class="ext-desc">{{ ext.description }}</div>
            </div>
            <span class="ext-status" :class="'is-' + statusClass(ext)">
              {{ statusLabel(ext) }}
            </span>
          </div>

          <div class="ext-body">
            <div class="ext-requirements">
              <span v-for="req in ext.requires || []" :key="req" class="ext-req">{{ reqLabel(req) }}</span>
              <span v-if="ext.weight === 'heavy'" class="ext-req heavy">重依赖</span>
            </div>
            <div v-if="metaItems(ext).length" class="ext-meta">
              <span v-for="item in metaItems(ext)" :key="item">{{ item }}</span>
            </div>
            <div v-if="ext.detail" class="ext-detail">{{ ext.detail }}</div>
            <div v-if="inlineError(ext)" class="ext-error-inline">{{ inlineError(ext) }}</div>
            <div v-if="jobRunning(ext)" class="ext-job">
              <el-progress
                :percentage="jobPercent(jobFor(ext))"
                :stroke-width="5"
                :show-text="false"
              />
              <span class="ext-job-text">
                {{ jobMessage(jobFor(ext)) }}
                <template v-if="jobFor(ext)?.bytes_total">
                  （{{ formatBytes(jobFor(ext).bytes_done) }} / {{ formatBytes(jobFor(ext).bytes_total) }}）
                </template>
              </span>
            </div>
            <div v-if="checkRows(ext).length" class="ext-checks">
              <span v-for="row in checkRows(ext)" :key="row.label" class="ext-check" :class="{ bad: !row.ok }">
                <i aria-hidden="true"></i>{{ row.label }}：{{ row.text }}
              </span>
            </div>
          </div>

          <div class="ext-actions">
            <div class="ext-action-buttons">
              <el-button
                v-if="ext.id === 'knowledge_base' && ext.enabled && ext.installed"
                size="small"
                text
                @click="openKnowledge"
              >
                打开知识库
                <el-icon :size="13"><ArrowRight /></el-icon>
              </el-button>
              <el-button
                v-if="actionsFor(ext).canInstallOfficial"
                size="small"
                type="primary"
                :loading="!!busy[ext.id]"
                @click="openOfficialDialog(ext, 'install')"
              >
                {{ officialInstallLabel(ext) }}
              </el-button>
              <el-button
                v-if="actionsFor(ext).canInstallCatalog"
                size="small"
                :type="actionsFor(ext).canInstallOfficial ? 'default' : 'primary'"
                :loading="!!busy[ext.id]"
                @click="installCatalog(ext)"
              >
                {{ installCatalogLabel(ext) }}
              </el-button>
              <el-button
                v-if="actionsFor(ext).canInstallLocal"
                size="small"
                :loading="!!busy[ext.id]"
                @click="pickLocal(ext, false)"
              >
                {{ installLocalLabel(ext) }}
              </el-button>
              <el-button
                v-if="actionsFor(ext).canUpgradeOfficial"
                size="small"
                type="primary"
                :loading="!!busy[ext.id]"
                @click="openOfficialDialog(ext, 'upgrade')"
              >
                官方源升级{{ actionsFor(ext).officialVersion ? ` v${actionsFor(ext).officialVersion}` : '' }}
              </el-button>
              <el-button
                v-if="actionsFor(ext).canUpgradeCatalog"
                size="small"
                :type="actionsFor(ext).canUpgradeOfficial ? 'default' : 'primary'"
                :loading="!!busy[ext.id]"
                @click="upgradeCatalog(ext)"
              >
                升级到 v{{ actionsFor(ext).availableVersion }}
              </el-button>
              <el-button
                v-if="actionsFor(ext).canDownloadModels"
                size="small"
                type="primary"
                plain
                :loading="!!busy[ext.id]"
                @click="downloadModels(ext)"
              >
                补下本地模型
              </el-button>
              <el-button
                v-if="actionsFor(ext).canUpgradeLocal"
                size="small"
                text
                :loading="!!busy[ext.id]"
                @click="pickLocal(ext, true)"
              >
                {{ hasDesktopPicker() ? '本地包升级' : '上传升级' }}
              </el-button>
              <el-button
                v-if="jobRunning(ext)"
                size="small"
                type="danger"
                text
                :loading="!!cancelling[ext.id]"
                @click="cancelJob(ext)"
              >
                取消任务
              </el-button>
              <el-button
                v-if="actionsFor(ext).canUninstall"
                size="small"
                text
                type="danger"
                :loading="!!busy[ext.id]"
                @click="uninstall(ext)"
              >
                卸载
              </el-button>
            </div>
            <div class="ext-switch-wrap">
              <span class="ext-switch-label">{{ ext.enabled ? '已启用' : '已关闭' }}</span>
              <el-switch
                :model-value="!!ext.enabled"
                :disabled="!actionsFor(ext).canToggle || !!busy[ext.id]"
                :loading="!!busy[ext.id]"
                @change="(value) => onToggle(ext, value)"
              />
            </div>
          </div>
        </article>
      </div>
      <input
        ref="fileInput"
        class="ext-file-input"
        type="file"
        accept=".zip,.tar,.gz,.tgz,.bz2,.xz"
        @change="onFilePicked"
      />
      <div class="settings-tip">
        官方源安装：后端按内置配方从官方源下载 OpenSearch / 独立 Python / 模型等大依赖到扩展目录内，
        不随扩展包分发；支持组件级复用与失败重试缓存，卸载时一并删除。
        知识库本地 BGE/reranker 模型可选（也可先用 API 嵌入/重排或稍后「补下本地模型」）。
        关闭扩展后，核心对话、文件工具、提示词、记忆与联网搜索仍可使用。安装扩展包后由后端按清单路径自动拉起或停止对应本地服务
        （知识库依赖 OpenSearch；OCR 默认空闲退出 + 首次复杂解析按需懒启动，可在「文档解析」开启启动预热）。
        卸载只删除扩展目录并停止本进程拉起的服务，不会删除知识库文档与用户数据。
      </div>
    </section>

    <el-dialog
      v-model="officialDialog.visible"
      :title="officialDialog.mode === 'upgrade' ? '官方源升级扩展' : '官方源安装扩展'"
      width="520px"
      append-to-body
    >
      <div class="official-dialog">
        <div class="official-title">{{ officialDialog.ext?.name || '扩展' }}</div>
        <template v-if="officialDialog.ext?.id === 'knowledge_base'">
          <ul class="official-list">
            <li>
              <strong>OpenSearch {{ opensearchVersion }}</strong>：官方发行包（约 1.0 GB 下载 / 解压后约 2 GB），必需
            </li>
            <li v-if="officialDialog.includeModels">
              <strong>本地模型</strong>：bge-base-zh-v1.5 嵌入 + bge-reranker-v2-m3 重排（约 2.6 GB，ModelScope 优先、HuggingFace 兜底，可在「下载源与签名」调整）
            </li>
            <li v-if="officialDialog.includeModels">
              <strong>本地模型运行时</strong>：独立 Python + PyTorch CPU + sentence-transformers（约 2.5 GB；由扩展目录内独立进程加载模型，冻结核心同样可用）
            </li>
            <li>所有组件安装到扩展目录内；升级 / 重试 / 补下模型会复用未变化组件</li>
          </ul>
          <el-checkbox
            v-model="officialDialog.includeModels"
            class="official-checkbox"
            :disabled="!officialDialog.localModelsSupported"
          >
            同时下载本地 BGE / reranker 模型与本地模型运行时（可选，之后可「补下本地模型」或改用 API 模型）
          </el-checkbox>
          <div v-if="!officialDialog.localModelsSupported" class="official-note">
            当前后端版本未声明本地模型运行时支持：请先升级后端，或改用「模型 → 检索」的 API 嵌入/重排。
          </div>
        </template>
        <template v-else>
          <ul class="official-list">
            <li>
              <strong>独立 Python {{ pythonVersion }}</strong>：python-build-standalone Windows x64（约 22 MB）
            </li>
            <li>
              <strong>OCR 依赖</strong>：pip 从 Paddle 官方 CPU 源安装 paddlepaddle 3.2.2，并从 PyPI 安装 paddleocr 3.7.0 等依赖
            </li>
            <li>
              <strong>OCR 模型</strong>：首次复杂 PDF 解析时由 PaddleX 从官方源（默认 bos，可配置）下载到扩展目录缓存，支持空闲释放
            </li>
          </ul>
        </template>
        <div class="official-note">
          需要联网访问官方源（或配置镜像/代理）；请确保磁盘有足够空间。安装进度显示在扩展卡片上，关闭面板不会中断当前任务。
        </div>
      </div>
      <template #footer>
        <el-button @click="officialDialog.visible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="!!busy[officialDialog.ext?.id]"
          @click="confirmOfficialInstall"
        >
          {{ officialDialog.mode === 'upgrade' ? '开始升级' : '开始安装' }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="attachDialog.visible"
      title="接入已有服务"
      width="620px"
      append-to-body
    >
      <div class="official-dialog">
        <div class="official-title">复用本机已有的 OpenSearch / OCR Worker / 本地 BGE 模型</div>
        <div class="official-note">
          不重新下载大文件：先扫描本机服务与仓库资源（读取仓库目录、conda 环境与模型目录），勾选后写为扩展清单。
          运行中的服务以「外部服务」复用；未运行的本机解释器/脚本/模型目录按原路径引用。
        </div>
        <div class="attach-scan-row">
          <el-input
            v-model="attachDialog.repo_root"
            size="small"
            clearable
            placeholder="仓库目录（如 C:\...\rag_knowledge_base），可留空自动探测"
            @keyup.enter="discoverAttach"
          />
          <el-button size="small" :loading="attachDialog.discovering" @click="discoverAttach">
            扫描本机
          </el-button>
        </div>
        <div v-if="attachDialog.error" class="ext-error">{{ attachDialog.error }}</div>
        <template v-if="attachDialog.result">
          <div class="attach-item">
            <el-checkbox
              v-model="attachDialog.knowledge_base"
              :disabled="!attachDialog.result.detected?.opensearch?.available || attachInstalled('knowledge_base')"
            >
              OpenSearch（{{ attachDialog.result.detected?.opensearch?.mode === 'external' ? '外部服务' : '本机安装' }}）
            </el-checkbox>
            <div class="official-note">{{ attachDialog.result.detected?.opensearch?.detail }}</div>
            <div v-if="attachDialog.result.detected?.opensearch?.url" class="official-note">
              {{ attachDialog.result.detected.opensearch.url }}
              <template v-if="attachDialog.result.detected?.opensearch?.home">
                · {{ attachDialog.result.detected.opensearch.home }}
              </template>
            </div>
            <div v-if="attachDialog.result.detected?.workspace?.available" class="official-note">
              复用既有知识库工作区：{{ attachDialog.result.detected.workspace.detail }}
            </div>
            <div v-if="attachInstalled('knowledge_base')" class="official-note">
              知识库扩展已安装；如需改用接入方式请先卸载，或勾选下方「覆盖已安装扩展」。
            </div>
          </div>
          <div class="attach-item">
            <el-checkbox
              v-model="attachDialog.ocr"
              :disabled="!attachDialog.result.detected?.ocr?.available || attachInstalled('ocr')"
            >
              OCR Worker（{{ attachDialog.result.detected?.ocr?.mode === 'external' ? '外部服务' : '本机 Python + 脚本' }}）
            </el-checkbox>
            <div class="official-note">{{ attachDialog.result.detected?.ocr?.detail }}</div>
            <div v-if="attachDialog.result.detected?.ocr?.python" class="official-note">
              Python：{{ attachDialog.result.detected.ocr.python }}
            </div>
            <div v-if="attachInstalled('ocr')" class="official-note">
              OCR 扩展已安装；如需改用接入方式请先卸载，或勾选下方「覆盖已安装扩展」。
            </div>
          </div>
          <div class="attach-item">
            <el-checkbox
              v-model="attachDialog.local_models"
              :disabled="!attachDialog.result.detected?.local_models?.available || !attachDialog.knowledge_base"
            >
              本地 BGE 模型与现有 Python 运行时（随知识库扩展接入）
            </el-checkbox>
            <div class="official-note">{{ attachDialog.result.detected?.local_models?.detail }}</div>
            <div v-if="attachDialog.result.detected?.local_models?.runtime_python" class="official-note">
              Python：{{ attachDialog.result.detected.local_models.runtime_python }}
            </div>
          </div>
          <el-checkbox v-if="attachInstalled('knowledge_base') || attachInstalled('ocr')" v-model="attachDialog.force">
            覆盖已安装扩展（先卸载再接入更安全；覆盖会替换 manifest）
          </el-checkbox>
          <el-collapse class="attach-advanced">
            <el-collapse-item title="高级：手动指定路径 / 地址（留空沿用检测结果）" name="advanced">
              <div class="source-form">
                <div class="source-row">
                  <span>OCR Python</span>
                  <el-input v-model="attachDialog.overrides.ocr_python" size="small" clearable />
                </div>
                <div class="source-row">
                  <span>本地模型运行时 Python</span>
                  <el-input v-model="attachDialog.overrides.local_model_runtime_python" size="small" clearable />
                </div>
                <div class="source-row">
                  <span>嵌入模型目录</span>
                  <el-input v-model="attachDialog.overrides.embedding_model_dir" size="small" clearable />
                </div>
                <div class="source-row">
                  <span>重排模型目录</span>
                  <el-input v-model="attachDialog.overrides.reranker_cache_dir" size="small" clearable />
                </div>
                <div class="source-row">
                  <span>OpenSearch URL（未运行时）</span>
                  <el-input v-model="attachDialog.overrides.opensearch_url" size="small" clearable />
                </div>
                <div class="source-row">
                  <span>OpenSearch 安装目录</span>
                  <el-input v-model="attachDialog.overrides.opensearch_home" size="small" clearable />
                </div>
                <div class="source-row">
                  <span>OCR Worker URL</span>
                  <el-input v-model="attachDialog.overrides.ocr_url" size="small" clearable />
                </div>
              </div>
            </el-collapse-item>
          </el-collapse>
        </template>
      </div>
      <template #footer>
        <el-button @click="attachDialog.visible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="attachDialog.applying"
          :disabled="attachDialog.discovering || !attachDialog.result || !attachSelectionCount"
          @click="applyAttach"
        >
          开始接入{{ attachSelectionCount ? `（${attachSelectionCount} 项）` : '' }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="sourceDialog.visible"
      title="扩展下载源与目录签名"
      width="640px"
      append-to-body
    >
      <div class="official-dialog">
        <div class="official-note">
          用于官方源安装 / 补下模型 / 远程扩展目录。优先级：环境变量（ZHIWEN_PROVISION_* / ZHIWEN_EXTENSION_CATALOG_URL）
          &gt; 此处设置 &gt; 内置默认；留空保存表示恢复默认。配置验签公钥后，目录 JSON 必须带有效 Ed25519 signature，否则整份拒收。
        </div>
        <div v-if="sourceDialog.error" class="ext-error">{{ sourceDialog.error }}</div>
        <div class="source-form">
          <div class="source-row">
            <span>远程扩展目录 URL</span>
            <el-input v-model="sourceDialog.form.extension_catalog_url" size="small" clearable placeholder="https://example.com/catalog.json" />
          </div>
          <div class="source-row">
            <span>目录验签公钥（Ed25519）</span>
            <el-input v-model="sourceDialog.form.extension_catalog_public_key" size="small" clearable placeholder="base64 原始 32 字节公钥或 PEM" />
          </div>
          <div class="source-row">
            <span>OpenSearch 发行包 URL</span>
            <el-input v-model="sourceDialog.form.provisioning_opensearch_url" size="small" clearable />
          </div>
          <div class="source-row">
            <span>独立 Python 运行时 URL</span>
            <el-input v-model="sourceDialog.form.provisioning_python_url" size="small" clearable />
          </div>
          <div class="source-row">
            <span>PyPI 镜像</span>
            <el-input v-model="sourceDialog.form.provisioning_pip_index_url" size="small" clearable />
          </div>
          <div class="source-row">
            <span>PaddlePaddle CPU 源</span>
            <el-input v-model="sourceDialog.form.provisioning_paddle_index_url" size="small" clearable />
          </div>
          <div class="source-row">
            <span>PyTorch CPU 源</span>
            <el-input v-model="sourceDialog.form.provisioning_torch_index_url" size="small" clearable />
          </div>
          <div class="source-row">
            <span>BGE 模型源顺序</span>
            <el-input v-model="sourceDialog.form.provisioning_model_sources" size="small" clearable placeholder="modelscope,huggingface" />
          </div>
          <div class="source-row">
            <span>HuggingFace 端点</span>
            <el-input v-model="sourceDialog.form.provisioning_hf_endpoint" size="small" clearable />
          </div>
          <div class="source-row">
            <span>ModelScope 端点</span>
            <el-input v-model="sourceDialog.form.provisioning_modelscope_endpoint" size="small" clearable />
          </div>
          <div class="source-row">
            <span>Paddle 模型下载源</span>
            <el-select v-model="sourceDialog.form.provisioning_paddle_model_source" size="small" class="source-select">
              <el-option label="bos（默认）" value="bos" />
              <el-option label="modelscope" value="modelscope" />
              <el-option label="huggingface" value="huggingface" />
            </el-select>
          </div>
        </div>
      </div>
      <template #footer>
        <SettingsDefaultsButton :busy="resettingDefaults" @click="resetSourceDefaults" />
        <el-button @click="sourceDialog.visible = false">取消</el-button>
        <el-button type="primary" :loading="sourceDialog.saving" @click="saveSourceSettings">
          保存设置
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, inject, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { useRouter } from 'vue-router'
import { ArrowRight, Collection, Grid, Picture, Refresh } from '@element-plus/icons-vue'
import {
  capabilityState,
  refreshCapabilities,
  toggleCapability,
} from '../../composables/useCapabilities'
import {
  attachExistingExtensions,
  cancelExtension,
  discoverExtensions,
  downloadKnowledgeBaseModels,
  getExtensionStatus,
  getExtensions,
  installExtension,
  installExtensionUpload,
  uninstallExtension,
  upgradeExtension,
  upgradeExtensionUpload,
} from '../../api/extensions'
import { getSettings, saveSettings } from '../../api/settings'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import { EXTENSIONS_SOURCE_KEYS } from '../../utils/settingsPageKeys.js'
import {
  extensionActions,
  formatBytes,
  formatInstalledAt,
  isJobRunning,
  jobMessage,
  jobPercent,
  sha256Hex,
  sourceLabel,
} from '../../utils/extensionStatus'

const state = capabilityState()
const router = useRouter()
const busy = reactive({})
const cancelling = reactive({})
const jobs = reactive({})
const errors = reactive({})
const detail = reactive({
  loaded: false,
  loading: false,
  error: '',
  extensionsDir: '',
  catalog: [],
  items: [],
})
const fileInput = ref(null)
let pendingFile = null
const pollTimers = {}
const core = computed(() => state.core)
const officialDialog = reactive({
  visible: false,
  ext: null,
  mode: 'install',
  includeModels: true,
  localModelsSupported: true,
})
const ATTACH_OVERRIDE_DEFAULTS = {
  opensearch_url: '',
  opensearch_home: '',
  ocr_url: '',
  ocr_python: '',
  embedding_model_dir: '',
  reranker_cache_dir: '',
  local_model_runtime_python: '',
}
const attachDialog = reactive({
  visible: false,
  repo_root: '',
  discovering: false,
  applying: false,
  error: '',
  result: null,
  knowledge_base: true,
  ocr: true,
  local_models: true,
  force: false,
  overrides: { ...ATTACH_OVERRIDE_DEFAULTS },
})
const SOURCE_KEYS = EXTENSIONS_SOURCE_KEYS
const { resetToDefaults } = inject('settingsForm')
const resettingDefaults = ref(false)
async function resetSourceDefaults() {
  if (resettingDefaults.value) return
  resettingDefaults.value = true
  try {
    const ok = await resetToDefaults(SOURCE_KEYS, {
      message:
        '将清除「扩展」下载源与目录签名保存过的覆盖项（扩展目录 URL、验签公钥、OpenSearch/Python/PyPI/Paddle/PyTorch 下载源与 BGE 模型源顺序/端点），恢复默认值（环境变量/.env 配置不受影响）。确定继续吗？',
      successText: '已恢复下载源与签名默认值',
    })
    if (ok) await openSourceDialog()
  } finally {
    resettingDefaults.value = false
  }
}
function emptySourceForm() {
  const form = {}
  for (const key of SOURCE_KEYS) form[key] = ''
  form.provisioning_paddle_model_source = 'bos'
  return form
}
const sourceDialog = reactive({
  visible: false,
  loading: false,
  saving: false,
  error: '',
  form: emptySourceForm(),
})
const attachSelectionCount = computed(() => {
  if (!attachDialog.result) return 0
  const detected = attachDialog.result.detected || {}
  let count = 0
  if (attachDialog.knowledge_base && detected.opensearch?.available) count += 1
  if (attachDialog.ocr && detected.ocr?.available) count += 1
  if (attachDialog.local_models && attachDialog.knowledge_base && detected.local_models?.available) {
    count += 1
  }
  return count
})
const opensearchVersion = computed(() => {
  const comps = officialDialog.ext?.official_recipe?.components || []
  const hit = comps.find((c) => c.name === 'opensearch')
  return hit?.version || ''
})
const pythonVersion = computed(() => {
  const comps = officialDialog.ext?.official_recipe?.components || []
  const hit = comps.find((c) => c.name === 'python')
  return hit?.version || ''
})

const extensions = computed(() => {
  const details = new Map((detail.items || []).map((item) => [item.id, item]))
  const base =
    state.extensions && state.extensions.length
      ? state.extensions
      : (detail.items || []).map((item) => ({ ...item }))
  return base.map((ext) => {
    const extra = details.get(ext.id) || {}
    return {
      ...extra,
      ...ext,
      managed: extra.managed ?? ext.managed,
      catalog_entry: extra.catalog_entry || ext.catalog_entry || null,
      extension_dir: extra.extension_dir || ext.extension_dir || '',
      manifest_error: ext.manifest_error || extra.manifest_error || '',
      entry_detail: ext.entry_detail || extra.entry_detail || '',
      job: jobs[ext.id] || extra.job || null,
    }
  })
})

const ICONS = { knowledge_base: Collection, ocr: Picture }
function iconFor(id) {
  return ICONS[id] || Grid
}

const REQ_LABELS = {
  mysql: 'MySQL',
  opensearch: 'OpenSearch',
  ocr_worker: 'OCR Worker',
  paddleocr: 'PaddleOCR',
}
function reqLabel(req) {
  return REQ_LABELS[req] || req
}

const STATUS_LABELS = {
  disabled: '已关闭',
  enabled: '已启用',
  ready: '就绪',
  degraded: '依赖未就绪',
  starting: '启动中',
  lazy: '按需启动',
  stopped: '未运行',
  not_installed: '未安装',
  uninstalled: '未安装',
}
function statusLabel(ext) {
  if (!ext.installed) return STATUS_LABELS.not_installed
  return STATUS_LABELS[ext.status] || (ext.enabled ? '已启用' : '已关闭')
}
function statusClass(ext) {
  if (!ext.installed) return 'missing'
  if (!ext.enabled) return 'disabled'
  if (ext.status === 'ready') return 'ready'
  if (ext.status === 'degraded' || ext.status === 'stopped') return 'warn'
  if (ext.status === 'lazy' || ext.status === 'enabled' || ext.status === 'starting') return 'lazy'
  return 'ready'
}
function checkRows(ext) {
  const checks = ext.checks || {}
  const rows = []
  if (ext.id === 'knowledge_base') {
    if (checks.mysql) rows.push({ label: 'MySQL', ok: !!checks.mysql.ok, text: checks.mysql.ok ? '连接正常' : (checks.mysql.error || '不可用') })
    if (checks.opensearch) rows.push({ label: 'OpenSearch', ok: !!checks.opensearch.ok, text: checks.opensearch.ok ? '集群可用' : (checks.opensearch.error || '不可达') })
  } else if (ext.id === 'ocr') {
    const worker = checks.ocr_worker
    if (worker) rows.push({ label: 'Worker', ok: !!worker.ok, text: worker.ok ? '已就绪' : (worker.detail || '未运行') })
  }
  return rows
}

function actionsFor(ext) {
  return extensionActions(ext, ext.job)
}
function jobFor(ext) {
  return ext.job || jobs[ext.id] || null
}
function jobRunning(ext) {
  return isJobRunning(jobFor(ext))
}
function metaItems(ext) {
  const rows = []
  if (ext.version) rows.push(`版本 v${ext.version}`)
  const actions = actionsFor(ext)
  if (actions.badge === '可升级' && actions.availableVersion) {
    rows.push(`可升级至 v${actions.availableVersion}`)
  }
  if (ext.source) rows.push(sourceLabel(ext.source))
  if (ext.installed_at) rows.push(`安装于 ${formatInstalledAt(ext.installed_at)}`)
  if (ext.kind === 'external') rows.push('外部服务')
  const components = ext.components && typeof ext.components === 'object' ? ext.components : {}
  if (ext.id === 'knowledge_base' && components.opensearch?.version) {
    rows.push(`OpenSearch ${components.opensearch.version}`)
  }
  if (ext.id === 'ocr' && components.runtime) rows.push('独立 Python 运行时')
  if (ext.id === 'knowledge_base' && ext.installed && ext.managed && ext.models_installed === false) {
    rows.push('未下载本地模型')
  }
  return rows
}
function inlineError(ext) {
  if (errors[ext.id]) return errors[ext.id]
  const job = jobFor(ext)
  if (job && job.state === 'failed') return job.error || job.message || '操作失败'
  return ext.manifest_error || ext.entry_detail || ''
}
function hasDesktopPicker() {
  return typeof window !== 'undefined' && !!window.zhiwenShell?.pickExtensionPackage
}
function installCatalogLabel(ext) {
  const actions = actionsFor(ext)
  if (actions.repairMode) return '重新安装'
  return `安装${actions.availableVersion ? ` v${actions.availableVersion}` : ''}`
}
function installLocalLabel(ext) {
  const actions = actionsFor(ext)
  if (actions.repairMode) {
    return hasDesktopPicker() ? '重新安装（本地包）' : '重新安装（上传）'
  }
  return hasDesktopPicker() ? '本地安装包' : '上传安装包'
}
function officialInstallLabel(ext) {
  return actionsFor(ext).repairMode ? '官方源重新安装' : '官方源安装'
}

function openOfficialDialog(ext, mode) {
  officialDialog.ext = ext
  officialDialog.mode = mode === 'upgrade' ? 'upgrade' : 'install'
  const supported = ext?.official_recipe?.local_models_supported !== false
  officialDialog.localModelsSupported = supported
  officialDialog.includeModels = supported
  officialDialog.visible = true
}

async function confirmOfficialInstall() {
  const ext = officialDialog.ext
  if (!ext) return
  const mode = officialDialog.mode
  const includeModels = officialDialog.localModelsSupported && officialDialog.includeModels
  officialDialog.visible = false
  const payload = { source: 'official' }
  if (ext.id === 'knowledge_base') payload.include_models = !!includeModels
  await runAction(
    ext,
    () => (mode === 'upgrade' ? upgradeExtension(ext.id, payload) : installExtension(ext.id, payload)),
    `${ext.name} 已${mode === 'upgrade' ? '升级' : '安装'}${ext.id === 'knowledge_base' && !includeModels ? '（未下载本地模型）' : ''}`,
  )
}

async function downloadModels(ext) {
  try {
    await ElMessageBox.confirm(
      '将从官方/镜像源下载 bge-base-zh-v1.5 嵌入模型与 bge-reranker-v2-m3 重排模型到扩展目录（约 2.6 GB）；已存在的组件会复用，失败后重试不会重复下载已完成的组件。',
      `补下「${ext.name}」本地模型？`,
      { confirmButtonText: '开始下载', cancelButtonText: '取消', type: 'info' },
    )
  } catch {
    return
  }
  await runAction(ext, () => downloadKnowledgeBaseModels({}), `${ext.name} 本地模型已就绪`)
}

async function loadExtensions() {
  detail.loading = true
  try {
    const data = await getExtensions()
    detail.items = Array.isArray(data?.extensions) ? data.extensions : []
    detail.catalog = Array.isArray(data?.catalog) ? data.catalog : []
    detail.extensionsDir = data?.extensions_dir || ''
    for (const item of detail.items) {
      if (item.job) jobs[item.id] = item.job
    }
    detail.error = ''
  } catch (err) {
    detail.error = err?.response?.data?.detail || err?.message || '扩展信息读取失败'
  } finally {
    detail.loaded = true
    detail.loading = false
  }
}

async function refresh() {
  await Promise.all([refreshCapabilities(true), loadExtensions()])
}

function stopPoll(id) {
  if (pollTimers[id]) {
    clearInterval(pollTimers[id])
    delete pollTimers[id]
  }
}
function startPoll(id) {
  stopPoll(id)
  pollTimers[id] = setInterval(async () => {
    try {
      const res = await getExtensionStatus(id)
      if (res?.job) jobs[id] = res.job
    } catch {
      // 轮询失败不打断同步安装请求，最终结果由请求响应/错误给出
    }
  }, 1200)
}

async function runAction(ext, action, successMessage) {
  if (busy[ext.id]) return
  busy[ext.id] = true
  errors[ext.id] = ''
  jobs[ext.id] = {
    state: 'running',
    phase: 'prepare',
    progress: 0,
    message: '准备中…',
    bytes_done: 0,
    bytes_total: null,
  }
  startPoll(ext.id)
  try {
    const res = await action()
    if (res?.job) jobs[ext.id] = res.job
    ElMessage.success(successMessage || `${ext.name} 操作完成`)
    await refresh()
    delete jobs[ext.id]
  } catch (err) {
    const msg = err?.response?.data?.detail || err?.message || '操作失败'
    let failedJob = null
    try {
      const status = await getExtensionStatus(ext.id)
      if (status?.job) {
        jobs[ext.id] = status.job
        failedJob = status.job
      }
    } catch {
      // 忽略状态查询失败
    }
    if (failedJob?.state === 'cancelled' || String(msg).includes('取消')) {
      errors[ext.id] = ''
      ElMessage.info('任务已取消；已下载的组件/断点会保留，下次可续传或复用')
    } else {
      errors[ext.id] = msg
      ElMessage.error(msg)
    }
    await loadExtensions()
  } finally {
    stopPoll(ext.id)
    busy[ext.id] = false
  }
}

async function cancelJob(ext) {
  if (cancelling[ext.id]) return
  cancelling[ext.id] = true
  try {
    const res = await cancelExtension(ext.id)
    if (res?.job) jobs[ext.id] = res.job
    if (res?.requested) {
      ElMessage.info('已请求取消，当前步骤结束后停止（已下载字节保留）')
    } else {
      ElMessage.info('当前没有正在运行的任务')
    }
  } catch (err) {
    ElMessage.error(err?.response?.data?.detail || '取消任务失败')
  } finally {
    cancelling[ext.id] = false
  }
}

function attachInstalled(id) {
  return !!attachDialog.result?.installed?.[id]
}

function openAttachDialog() {
  attachDialog.visible = true
  attachDialog.error = ''
  if (!attachDialog.repo_root) {
    try {
      attachDialog.repo_root = localStorage.getItem('zhiwen_attach_repo_root') || ''
    } catch {
      attachDialog.repo_root = ''
    }
  }
  discoverAttach()
}

async function discoverAttach() {
  attachDialog.discovering = true
  attachDialog.error = ''
  try {
    const res = await discoverExtensions({ repo_root: attachDialog.repo_root || undefined })
    attachDialog.result = res
    try {
      if (attachDialog.repo_root) {
        localStorage.setItem('zhiwen_attach_repo_root', attachDialog.repo_root)
      }
    } catch {
      // localStorage 不可用不影响探测
    }
    const detected = res?.detected || {}
    attachDialog.knowledge_base = !!detected.opensearch?.available
    attachDialog.ocr = !!detected.ocr?.available
    attachDialog.local_models = !!detected.local_models?.available
    attachDialog.overrides = {
      ...ATTACH_OVERRIDE_DEFAULTS,
      opensearch_url: '',
      opensearch_home: '',
      ocr_url: '',
      ocr_python: detected.ocr?.python || '',
      embedding_model_dir: detected.local_models?.embedding_model_dir || '',
      reranker_cache_dir: detected.local_models?.reranker_cache_dir || '',
      local_model_runtime_python: detected.local_models?.runtime_python || '',
    }
  } catch (err) {
    attachDialog.result = null
    attachDialog.error = err?.response?.data?.detail || err?.message || '本机服务探测失败'
  } finally {
    attachDialog.discovering = false
  }
}

async function applyAttach() {
  if (attachDialog.applying) return
  attachDialog.applying = true
  attachDialog.error = ''
  try {
    const payload = {
      repo_root: attachDialog.repo_root || undefined,
      knowledge_base: !!attachDialog.knowledge_base,
      ocr: !!attachDialog.ocr,
      local_models: !!attachDialog.local_models,
      force: !!attachDialog.force,
    }
    for (const [key, value] of Object.entries(attachDialog.overrides || {})) {
      const text = String(value || '').trim()
      if (text) payload[key] = text
    }
    const res = await attachExistingExtensions(payload)
    const attached = Array.isArray(res?.attached) ? res.attached : []
    const skipped = res?.skipped && typeof res.skipped === 'object' ? res.skipped : {}
    if (attached.length) {
      const labels = attached.map((id) => (id === 'knowledge_base' ? '知识库' : id === 'ocr' ? 'OCR' : id))
      ElMessage.success(`已接入：${labels.join('、')}（无需重新下载）`)
    }
    const skippedText = Object.values(skipped).filter(Boolean).join('；')
    if (skippedText) ElMessage.warning(skippedText)
    if (attached.length) {
      attachDialog.visible = false
      await refresh()
    } else if (!skippedText) {
      attachDialog.error = '没有可接入的资源，请检查上方勾选或安装路径'
    } else {
      attachDialog.error = skippedText
    }
  } catch (err) {
    const msg = err?.response?.data?.detail || err?.message || '接入已有服务失败'
    attachDialog.error = msg
    ElMessage.error(msg)
  } finally {
    attachDialog.applying = false
  }
}

async function openSourceDialog() {
  sourceDialog.visible = true
  sourceDialog.error = ''
  sourceDialog.loading = true
  sourceDialog.form = emptySourceForm()
  try {
    const res = await getSettings()
    const editable = res?.editable && typeof res.editable === 'object' ? res.editable : {}
    for (const key of SOURCE_KEYS) {
      const value = editable[key]
      if (value !== undefined && value !== null) sourceDialog.form[key] = String(value)
    }
    if (!sourceDialog.form.provisioning_paddle_model_source) {
      sourceDialog.form.provisioning_paddle_model_source = 'bos'
    }
  } catch (err) {
    sourceDialog.error = err?.response?.data?.detail || err?.message || '读取设置失败'
  } finally {
    sourceDialog.loading = false
  }
}

async function saveSourceSettings() {
  if (sourceDialog.saving) return
  sourceDialog.saving = true
  sourceDialog.error = ''
  try {
    const updates = {}
    for (const key of SOURCE_KEYS) {
      updates[key] = String(sourceDialog.form[key] ?? '').trim()
    }
    await saveSettings(updates)
    ElMessage.success('下载源与签名设置已保存')
    sourceDialog.visible = false
  } catch (err) {
    const msg = err?.response?.data?.detail || err?.message || '保存设置失败'
    sourceDialog.error = msg
    ElMessage.error(msg)
  } finally {
    sourceDialog.saving = false
  }
}

async function installCatalog(ext) {
  const version = actionsFor(ext).availableVersion || ext.catalog_entry?.version || ''
  await runAction(
    ext,
    () => installExtension(ext.id, { source: 'catalog' }),
    `${ext.name} 已安装${version ? ` v${version}` : ''}`,
  )
}

async function upgradeCatalog(ext) {
  const version = actionsFor(ext).availableVersion || ext.catalog_entry?.version || ''
  await runAction(
    ext,
    () => upgradeExtension(ext.id, { source: 'catalog' }),
    `${ext.name} 已升级${version ? `到 v${version}` : ''}`,
  )
}

async function installFromDesktop(ext, upgrade) {
  let picked
  try {
    picked = await window.zhiwenShell.pickExtensionPackage()
  } catch {
    ElMessage.error('无法打开本地文件选择器')
    return
  }
  if (!picked || picked.canceled) return
  if (!picked.ok || !picked.path) {
    ElMessage.error(picked?.error || '选择安装包失败')
    return
  }
  const payload = { source: 'local', path: picked.path, sha256: picked.sha256 || '' }
  await runAction(
    ext,
    () => (upgrade ? upgradeExtension(ext.id, payload) : installExtension(ext.id, payload)),
    `${ext.name} 已${upgrade ? '升级' : '安装'}`,
  )
}

function pickLocal(ext, upgrade) {
  if (hasDesktopPicker()) {
    installFromDesktop(ext, upgrade)
    return
  }
  pendingFile = { ext, upgrade }
  if (fileInput.value) {
    fileInput.value.value = ''
    fileInput.value.click()
  }
}

async function onFilePicked(event) {
  const file = event.target.files && event.target.files[0]
  const ctx = pendingFile
  pendingFile = null
  if (!file || !ctx) return
  const { ext, upgrade } = ctx
  await runAction(
    ext,
    async () => {
      let sha
      try {
        const buffer = await file.arrayBuffer()
        sha = await sha256Hex(buffer)
      } catch (err) {
        throw new Error(err?.message || '无法计算安装包 sha256', { cause: err })
      }
      return upgrade
        ? upgradeExtensionUpload(ext.id, file, sha)
        : installExtensionUpload(ext.id, file, sha)
    },
    `${ext.name} 已${upgrade ? '升级' : '安装'}`,
  )
}

async function uninstall(ext) {
  try {
    await ElMessageBox.confirm(
      `将删除「${ext.name}」扩展目录（含官方源安装的 OpenSearch / 本地模型 / 独立 Python 等大依赖，可释放数 GB 空间）并停止本机由其拉起的服务；不会删除知识库文档、索引账本等用户数据。若扩展当前已启用，卸载后会自动关闭。`,
      `卸载 ${ext.name}？`,
      { confirmButtonText: '卸载', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  await runAction(ext, () => uninstallExtension(ext.id), `${ext.name} 已卸载`)
}

async function onToggle(ext, value) {
  if (busy[ext.id]) return
  busy[ext.id] = true
  try {
    const res = await toggleCapability(ext.id, !!value)
    const sup = res && res.supervisor
    if (value && sup && sup.ok === false) {
      ElMessage.warning(
        `${ext.name}已启用，但本地服务启动失败：${sup.detail || '请查看后端日志或稍后刷新状态'}`,
      )
    } else {
      ElMessage.success(`${ext.name}${value ? '已启用' : '已关闭'}`)
    }
    // PUT 响应已带 probe 快照（含 Supervisor 启动中状态）；缺失时兜底刷新一次
    if (!res || !res.capabilities) await refreshCapabilities(true)
  } catch (err) {
    ElMessage.error(err?.response?.data?.detail || '切换扩展失败')
  } finally {
    busy[ext.id] = false
  }
}

function openKnowledge() {
  router.push('/knowledge')
}

onMounted(() => {
  refresh()
})

onBeforeUnmount(() => {
  for (const id of Object.keys(pollTimers)) stopPoll(id)
})
</script>

<style scoped>
.pane {
  display: flex;
  flex-direction: column;
  gap: 18px;
}
.pane-head {
  display: grid;
  gap: 4px;
}
.ext-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}
.ext-refresh-icon {
  margin-right: 4px;
}
.ext-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 12px;
}
.ext-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px 16px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-card);
  min-width: 0;
  transition: border-color var(--dur-fast) var(--ease-out),
    background var(--dur-fast) var(--ease-out);
}
.ext-card.is-enabled {
  border-color: color-mix(in srgb, var(--primary) 34%, var(--border));
  background: color-mix(in srgb, var(--primary-soft) 40%, var(--bg-card));
}
.ext-card.is-disabled {
  background: var(--bg-panel);
}
.ext-core {
  background: var(--bg-panel);
}
.ext-card-head {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  min-width: 0;
}
.ext-icon {
  flex: none;
  width: 38px;
  height: 38px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-sm);
  color: var(--primary-text);
  background: var(--primary-soft);
}
.ext-icon.core-icon {
  color: var(--text-on-brand);
  background: var(--primary-grad);
}
.ext-icon.kb-icon {
  color: var(--primary-text);
}
.ext-icon.ocr-icon {
  color: var(--warning-text);
  background: var(--warning-bg);
}
.ext-heading {
  flex: 1;
  min-width: 0;
  display: grid;
  gap: 4px;
}
.ext-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
  font-size: var(--font-base);
  font-weight: 600;
  color: var(--text-1);
}
.ext-pill {
  font-size: var(--font-2xs);
  font-weight: 500;
  padding: 1px 7px;
  border-radius: var(--radius-pill);
  color: var(--primary-text);
  background: var(--primary-soft);
}
.ext-pill.upgrade {
  color: var(--warning-text);
  background: var(--warning-bg);
  border: 1px solid var(--warning-border);
}
.ext-desc {
  color: var(--text-3);
  font-size: var(--font-xs);
  line-height: 1.55;
}
.ext-status {
  flex: none;
  padding: 2px 8px;
  border-radius: var(--radius-pill);
  font-size: var(--font-2xs);
  line-height: 1.6;
  border: 1px solid var(--border);
  color: var(--text-3);
  background: var(--bg-panel);
}
.ext-status.ready {
  color: var(--success-text);
  border-color: color-mix(in srgb, var(--success) 35%, var(--border));
  background: color-mix(in srgb, var(--success) 8%, var(--bg-panel));
}
.ext-status.is-disabled,
.ext-status.disabled {
  color: var(--text-3);
  background: var(--bg-card);
}
.ext-status.warn,
.ext-status.is-warn,
.ext-status.missing {
  color: var(--warning-text);
  border-color: var(--warning-border);
  background: var(--warning-bg);
}
.ext-status.lazy,
.ext-status.is-lazy {
  color: var(--primary-text);
  border-color: color-mix(in srgb, var(--primary) 30%, var(--border));
  background: var(--primary-soft);
}
.ext-body {
  display: grid;
  gap: 8px;
  min-height: 30px;
}
.ext-requirements {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.ext-req {
  font-size: var(--font-2xs);
  color: var(--text-3);
  padding: 2px 7px;
  border-radius: var(--radius-xs);
  background: var(--bg-card-2, var(--bg-panel));
  border: 1px solid var(--border);
}
.ext-req.heavy {
  color: var(--warning-text);
  border-color: var(--warning-border);
  background: var(--warning-bg);
}
.ext-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  font-size: var(--font-2xs);
  color: var(--text-3);
  line-height: 1.5;
}
.ext-detail,
.ext-foot-note {
  color: var(--text-3);
  font-size: var(--font-xs);
  line-height: 1.55;
}
.ext-error-inline {
  color: var(--danger-text);
  font-size: var(--font-xs);
  line-height: 1.55;
  overflow-wrap: anywhere;
}
.ext-job {
  display: grid;
  gap: 4px;
}
.ext-job-text {
  font-size: var(--font-2xs);
  color: var(--text-3);
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.ext-checks {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  font-size: var(--font-xs);
  color: var(--text-2);
}
.ext-check {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.ext-check i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--success);
}
.ext-check.bad {
  color: var(--warning-text);
}
.ext-check.bad i {
  background: var(--warning);
}
.ext-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: auto;
  padding-top: 2px;
}
.ext-action-buttons {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
}
.ext-action-buttons :deep(.el-button + .el-button) {
  margin-left: 0;
}
.ext-actions-spacer {
  flex: 1;
}
.ext-switch-wrap {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}
.ext-switch-label {
  font-size: var(--font-xs);
  color: var(--text-3);
}
.ext-install-hint {
  color: var(--warning-text);
  font-size: var(--font-xs);
}
.ext-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
}
.ext-file-input {
  display: none;
}
.ext-error,
.ext-empty {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  color: var(--text-3);
  font-size: var(--font-xs);
  background: var(--bg-panel);
}
.ext-error {
  color: var(--danger-text);
  border-color: var(--danger-border);
  background: var(--danger-bg);
  margin-bottom: 10px;
}
.official-dialog {
  display: grid;
  gap: 10px;
}
.official-title {
  font-size: var(--font-base);
  font-weight: 600;
  color: var(--text-1);
}
.official-list {
  display: grid;
  gap: 6px;
  margin: 0;
  padding-left: 18px;
  color: var(--text-2);
  font-size: var(--font-xs);
  line-height: 1.6;
}
.official-list strong {
  color: var(--text-1);
  font-weight: 600;
}
.official-checkbox {
  height: auto;
  white-space: normal;
  align-items: flex-start;
  font-size: var(--font-xs);
  line-height: 1.55;
}
.official-note {
  color: var(--text-3);
  font-size: var(--font-2xs);
  line-height: 1.55;
}
.ext-section-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px;
}
.attach-scan-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.attach-item {
  display: grid;
  gap: 3px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-panel);
}
.attach-item :deep(.el-checkbox) {
  height: auto;
  white-space: normal;
  align-items: flex-start;
}
.attach-item :deep(.el-checkbox__label) {
  white-space: normal;
  line-height: 1.5;
  font-size: var(--font-xs);
  color: var(--text-1);
}
.attach-advanced {
  border-top: 0;
  border-bottom: 0;
}
.source-form {
  display: grid;
  gap: 8px;
}
.source-row {
  display: grid;
  grid-template-columns: 170px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  font-size: var(--font-xs);
  color: var(--text-2);
}
.source-select {
  width: 100%;
}
@media (max-width: 680px) {
  .ext-grid {
    grid-template-columns: 1fr;
  }
  .ext-status {
    align-self: flex-start;
  }
  .source-row {
    grid-template-columns: 1fr;
    gap: 4px;
  }
  .ext-section-actions {
    justify-content: flex-end;
  }
}
</style>
