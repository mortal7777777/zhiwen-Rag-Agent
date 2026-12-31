<template>
  <div class="settings-pane">
    <div class="pane-head">
      <div class="pane-title">知识库</div>
      <div class="pane-sub">检索参数 · 嵌入与重排模型 · 文档解析与 AI 元数据（随「知识库」扩展启用）</div>
    </div>

    <SettingsSubnav
      v-model="activeKnowledgeTab"
      :tabs="knowledgeTabs"
      storage-key="rag_knowledge_settings_tab"
      label="知识库设置分组"
    />

    <!-- 文档解析：OCR 扩展未就绪时的能力提示 -->
    <div
      v-if="!ocrReady"
      class="settings-section ocr-off-notice"
      v-show="activeKnowledgeTab === 'docs'"
      data-subtab="docs"
    >
      <div class="section-head">
        <span class="settings-label">OCR 扫描件解析未启用</span>
        <el-button size="small" type="primary" plain @click="goExtensions">去「扩展」启用</el-button>
      </div>
      <div class="provider-hint">
        当前未安装或未启用 OCR 扩展：扫描件 PDF / 图片型课件只走原生文本解析；
        OCR Worker 设备、启动方式与 VLM 兜底等设置需启用 OCR 扩展后生效。
      </div>
    </div>

    <div class="settings-section" v-show="activeKnowledgeTab === 'retrieval'" data-subtab="retrieval">
      <div class="settings-label">知识库检索</div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">相关度门槛（0=关闭）</span>
          <el-input-number
            v-model="toolsForm.kb_chat_min_score"
            :min="0"
            :max="1"
            :step="0.01"
            :precision="2"
            size="small"
          />
          <span class="generic-hint">top1 低于此值视为「库里没有相关内容」，直接作答不喂引用</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">Agent 检索相关度下限（0=关闭）</span>
          <el-input-number
            v-model="toolsForm.agent_kb_min_score"
            :min="0"
            :max="1"
            :step="0.01"
            :precision="2"
            size="small"
          />
          <span class="generic-hint">逐条过滤原始精排分低于下限的片段（书名加分的调整分不参与判定）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">低相关时联网兜底（CRAG）</span>
          <el-switch v-model="toolsForm.crag_fallback_enabled" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">联网兜底阈值</span>
          <el-input-number
            v-model="toolsForm.crag_min_score"
            :min="0"
            :max="1"
            :step="0.01"
            :precision="2"
            size="small"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">单次识图张数上限</span>
          <el-input-number v-model="toolsForm.vision_max_images" :min="1" :max="10" size="small" />
        </div>
      </div>
      <div class="provider-hint">
        CRAG：知识库最佳相关度低于阈值时自动补一次联网检索后再作答。
        相关度门槛 0 = 不做门槛（任何 top1 都当依据）；Agent 检索下限
        只作用于 Agent 工具出口，逐条过滤低分片段，0 = 不过滤。
      </div>
    </div>

    <div class="settings-section" v-show="activeKnowledgeTab === 'models'" data-subtab="models">
      <div class="section-head">
        <span class="settings-label">嵌入模型（Embedding）与索引</span>
        <el-button
          size="small"
          type="primary"
          plain
          @click="openModelEntryDialog('embedding')"
        >
          新增模型
        </el-button>
      </div>
      <div class="generic-form">
        <div class="model-list">
          <div
            v-for="m in embeddingModels"
            :key="m.id"
            class="model-row"
            :class="{ 'is-active': m.id === activeEmbeddingModel }"
          >
            <el-radio v-model="activeEmbeddingModel" :value="m.id" class="model-radio">
              <span class="model-name">{{ m.name }}</span>
              <el-tag size="small" :type="m.provider === 'api' ? 'warning' : 'info'">
                {{ m.provider === 'api' ? 'API' : '本地' }}
              </el-tag>
              <span class="model-desc">{{ m.model || shortModelDir(m.model_dir) }}</span>
            </el-radio>
            <div class="model-actions">
              <el-button size="small" link @click="openModelEntryDialog('embedding', m)">
                编辑
              </el-button>
              <el-button
                size="small"
                link
                type="danger"
                :disabled="!embeddingModelsExplicit && embeddingModels.length <= 1"
                @click="removeModel('embedding', m)"
              >
                删除
              </el-button>
            </div>
          </div>
        </div>
        <el-alert
          v-if="embeddingSwitch && embeddingSwitch.status === 'needs_build'"
          class="model-switch-alert"
          type="warning"
          :closable="false"
          show-icon
        >
          <template #title>
            「{{ embeddingSwitch.name || embeddingSwitch.model_id }}」的索引尚未构建，
            当前继续用「{{ embeddingSwitch.serving_model_id }}」的索引提供检索
          </template>
          <div class="model-build-row">
            <el-button
              size="small"
              type="primary"
              :loading="indexBuild?.running"
              @click="buildActiveEmbeddingIndex"
            >
              {{ indexBuild?.running ? '构建中…' : '构建索引' }}
            </el-button>
            <span v-if="indexBuild?.running" class="model-build-progress">
              {{ indexBuild.phase || '进行中' }}
              {{ indexBuild.files_done }}/{{ indexBuild.files_total }}
            </span>
          </div>
        </el-alert>
        <el-alert
          v-else-if="
            embeddingSwitch &&
            embeddingSwitch.status === 'switched' &&
            embeddingSwitch.serving_model_id === embeddingSwitch.model_id
          "
          class="model-switch-alert"
          type="success"
          :closable="false"
          show-icon
          :title="`已切换：检索使用「${embeddingSwitch.name || embeddingSwitch.model_id}」的索引`"
        />
        <div class="settings-tip">
          每个模型对应独立索引；切换到还没有索引的模型时，旧索引继续服务检索，
          构建完成后自动切换。本机模型把目录放到 local_models/ 下，可直接按目录名引用。
          删除模型不会删除其索引数据，重新添加同一模型可直接复用。
        </div>
      </div>
    </div>

    <div class="settings-section" v-show="activeKnowledgeTab === 'models'" data-subtab="models">
      <div class="section-head">
        <span class="settings-label">重排序模型（Reranker）</span>
        <el-button
          size="small"
          type="primary"
          plain
          @click="openModelEntryDialog('reranker')"
        >
          新增模型
        </el-button>
      </div>
      <div class="generic-form">
        <div class="model-list">
          <div
            v-for="m in rerankerModels"
            :key="m.id"
            class="model-row"
            :class="{ 'is-active': m.id === activeRerankerModel }"
          >
            <el-radio v-model="activeRerankerModel" :value="m.id" class="model-radio">
              <span class="model-name">{{ m.name }}</span>
              <el-tag size="small" :type="m.provider === 'api' ? 'warning' : 'info'">
                {{ m.provider === 'api' ? 'API' : '本地' }}
              </el-tag>
              <span class="model-desc">{{ m.model || shortModelDir(m.model_dir) }}</span>
            </el-radio>
            <div class="model-actions">
              <el-button size="small" link @click="openModelEntryDialog('reranker', m)">
                编辑
              </el-button>
              <el-button
                size="small"
                link
                type="danger"
                :disabled="!rerankerModelsExplicit && rerankerModels.length <= 1"
                @click="removeModel('reranker', m)"
              >
                删除
              </el-button>
            </div>
          </div>
        </div>
        <div class="settings-tip">
          重排模型不绑定索引，切换保存后立即生效。本地模型把目录放到 local_models/ 下即可。
        </div>
      </div>
    </div>

    <el-dialog
      v-model="modelEntryDialogVisible"
      :title="modelEntryEditId ? '编辑模型' : '新增模型'"
      width="520px"
      append-to-body
      class="model-entry-dialog"
    >
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">名称</span>
          <el-input
            v-model="modelEntryForm.name"
            size="small"
            class="generic-select"
            placeholder="如 bge-m3 / 硅基流动嵌入"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">提供方式</span>
          <el-radio-group v-model="modelEntryForm.provider" size="small">
            <el-radio-button value="local">本地</el-radio-button>
            <el-radio-button value="api">API</el-radio-button>
          </el-radio-group>
        </div>
        <template v-if="modelEntryForm.provider === 'local'">
          <div class="generic-row">
            <span class="generic-label">模型目录</span>
            <el-select
              v-model="modelEntryForm.model_dir"
              size="small"
              class="generic-select"
              filterable
              allow-create
              default-first-option
              placeholder="local_models 下的目录名，或绝对路径"
            >
              <el-option
                v-for="c in modelEntryCandidates"
                :key="c"
                :label="c"
                :value="c"
              />
            </el-select>
          </div>
        </template>
        <template v-else>
          <div class="generic-row">
            <span class="generic-label">Base URL</span>
            <el-input
              v-model="modelEntryForm.base_url"
              size="small"
              class="generic-select"
              placeholder="https://api.siliconflow.cn/v1"
            />
          </div>
          <div class="generic-row">
            <span class="generic-label">模型</span>
            <el-input
              v-model="modelEntryForm.model"
              size="small"
              class="generic-select"
              placeholder="BAAI/bge-m3"
            />
          </div>
          <div class="generic-row">
            <span class="generic-label">API Key</span>
            <el-input
              v-model="modelEntryForm.api_key"
              type="password"
              show-password
              size="small"
              class="generic-select"
              :placeholder="
                String(modelEntryForm.api_key || '').startsWith('****')
                  ? '已设置（保持不动即可保留原 Key）'
                  : '未设置'
              "
            />
          </div>
        </template>
      </div>
      <template #footer>
        <el-button @click="modelEntryDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="modelSaving" @click="submitModelEntry">
          保存
        </el-button>
      </template>
    </el-dialog>

    <div class="settings-section" v-show="activeKnowledgeTab === 'docs'" data-subtab="docs">
      <div class="section-head">
        <span class="settings-label">文档解析</span>
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">OCR Worker 设备</span>
          <el-select v-model="paddleDevice" size="small" class="generic-select">
            <el-option label="CPU（推荐：与本地 BGE 检索互不抢显存）" value="cpu" />
            <el-option label="GPU（OCR 更快，需 ≥4GB 空闲显存）" value="gpu" />
          </el-select>
        </div>
        <div class="generic-row">
          <span class="generic-label">PDF 解析模式</span>
          <el-select v-model="pdfParseBackend" size="small" class="generic-select">
            <el-option label="自动（按文件画像）" value="auto" />
            <el-option label="仅原生文本解析" value="pymupdf" />
            <el-option label="复杂文档走 PP-StructureV3" value="paddle" />
            <el-option label="整本扫描件走 VLM（无 Paddle）" value="vlm" />
          </el-select>
        </div>
        <div class="generic-row">
          <span class="generic-label">OCR Worker 启动方式</span>
          <el-select v-model="paddleStartMode" size="small" class="generic-select">
            <el-option
              label="按需启动（推荐：首次需要 OCR 时启动并预热，空闲自动退出）"
              value="on_demand"
            />
            <el-option
              label="后台预热（界面与知识库就绪后启动，空闲退出后按需拉起）"
              value="background"
            />
            <el-option label="常驻（随应用启动，空闲不退出）" value="always_on" />
            <el-option label="手动（不自动启动，由外部管理）" value="manual" />
          </el-select>
        </div>
        <div class="generic-row">
          <span class="generic-label">Worker 空闲退出（秒，0=不退出）</span>
          <el-input-number
            v-model="paddleIdleSeconds"
            :min="0"
            :max="7200"
            :step="60"
            :disabled="paddleStartMode === 'always_on'"
            size="small"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">Worker 单进程页数上限（0=不限）</span>
          <el-input-number
            v-model="paddlePagesPerProcess"
            :min="0"
            :max="5000"
            :step="50"
            size="small"
          />
        </div>
        <el-collapse class="context-advanced">
          <el-collapse-item title="OCR 高级参数（渲染精度 / 超时 / 图片块识别 / 置信度）" name="ocr-tuning">
            <div class="generic-form">
              <div class="generic-row">
                <span class="generic-label">PP-Structure 渲染 DPI</span>
                <el-input-number v-model="paddleDpi" :min="150" :max="300" :step="10" size="small" />
                <span class="generic-hint">越高越清晰但更慢（默认 200）</span>
              </div>
              <div class="generic-row">
                <span class="generic-label">单页 Worker 超时（秒）</span>
                <el-input-number v-model="paddleTimeout" :min="30" :max="600" :step="10" size="small" />
                <span class="generic-hint">超时后走失败页回退 / VLM 兜底</span>
              </div>
              <div class="generic-row">
                <span class="generic-label">单页图片块识别上限</span>
                <el-input-number v-model="paddleMaxImageOcr" :min="0" :max="20" size="small" />
                <span class="generic-hint">对图片块裁剪后再 OCR 的数量；0=关闭（默认 6）</span>
              </div>
              <div class="generic-row">
                <span class="generic-label">OCR 平均置信度下限</span>
                <el-input-number v-model="paddleConfidenceMin" :min="0" :max="1" :step="0.05" size="small" />
                <span class="generic-hint">低于该值视为低置信页，可触发 VLM 兜底（默认 0.8）</span>
              </div>
            </div>
          </el-collapse-item>
        </el-collapse>
        <div class="generic-row">
          <span class="generic-label">低置信/空页 VLM 兜底</span>
          <el-switch v-model="vlmFallback" />
        </div>
        <div class="generic-row">
          <span class="generic-label">知识库图片问答（视觉辅助）</span>
          <el-switch v-model="kbVisionEnabled" />
        </div>
        <div v-if="kbVisionEnabled" class="generic-row">
          <span class="generic-label">单次最多送图数</span>
          <el-input-number v-model="kbVisionMaxImages" :min="1" :max="6" size="small" />
        </div>
        <div class="settings-tip">
          Worker 默认 CPU；GPU 会与本地 BGE/reranker 争用显存，8GB 显卡建议保持 CPU，
          或在批量重建时临时切换（保存后下一次解析会重启 Worker 生效）。
          启动方式默认「按需启动」：应用启动时不加载 OCR，首次需要 OCR 的复杂解析才拉起 Worker 并预热模型（约 20–40 秒），空闲到点自动退出；
          「后台预热」在界面与知识库就绪后后台启动一次；「常驻」随应用启动且空闲不退出（忽略空闲退出秒数）。
          VLM 兜底需要配置视觉模型，仅对 OCR 置信度低或近空页调用。
          知识库图片问答仅对图形/图表类问题触发，最多送设定张数给视觉模型。
        </div>
      </div>
    </div>

    <div class="settings-section" v-show="activeKnowledgeTab === 'docs'" data-subtab="docs">
      <div class="section-head">
        <span class="settings-label">文档 AI 元数据</span>
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">自动生成简介 / 标签 / 分类</span>
          <el-switch v-model="kbAutoMetaEnabled" />
        </div>
        <div class="generic-row">
          <span class="generic-label">生成模型（空 = 主对话模型）</span>
          <el-select
            v-model="kbAutoMetaModel"
            filterable
            allow-create
            clearable
            size="small"
            class="generic-select"
            placeholder="主对话模型"
          >
            <el-option v-for="m in chatModelOptions" :key="m" :label="m" :value="m" />
          </el-select>
        </div>
        <div class="settings-tip">
          新上传或内容变更的文档入库完成后自动生成；存量文档在知识库页点「生成简介与标签」批量生成。
          分类优先使用已有分类；模型提议的新分类需在知识库页确认后才会写入。生成失败不影响文档解析与检索。
        </div>
      </div>
    </div>

    <div class="settings-save-row">
      <el-button
        type="primary"
        :loading="modelSaving || toolsSaving"
        @click="saveKnowledgeSettings"
      >
        保存知识库设置
      </el-button>
      <SettingsDefaultsButton :busy="resettingDefaults" @click="resetKnowledgeDefaults" />
    </div>
  </div>
</template>

<script setup>
/**
 * 设置页 · 知识库面板（2026-12-21 从 模型 / 检索与联网 面板中拆出并聚合）：
 * 检索问答参数（toolsForm）+ 嵌入与重排模型 + 文档解析 / AI 元数据（settingsModel）。
 * 仅在知识库扩展启用时由 App.vue 挂载（导航项同样按能力过滤）。
 */
import { computed, inject, ref, watch } from 'vue'
import { Document, Search, Setting } from '@element-plus/icons-vue'
import { capabilityEnabled, capabilityInstalled } from '../../composables/useCapabilities'
import SettingsSubnav from './SettingsSubnav.vue'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import { KNOWLEDGE_PAGE_KEYS } from '../../utils/settingsPageKeys.js'

const {
  embeddingModels,
  activeEmbeddingModel,
  embeddingModelsExplicit,
  rerankerModels,
  activeRerankerModel,
  rerankerModelsExplicit,
  embeddingSwitch,
  indexBuild,
  modelEntryDialogVisible,
  modelEntryEditId,
  modelEntryForm,
  modelEntryCandidates,
  openModelEntryDialog,
  submitModelEntry,
  removeModel,
  buildActiveEmbeddingIndex,
  pdfParseBackend,
  paddleDevice,
  paddleStartMode,
  paddleIdleSeconds,
  paddlePagesPerProcess,
  paddleDpi,
  paddleTimeout,
  paddleMaxImageOcr,
  paddleConfidenceMin,
  vlmFallback,
  kbVisionEnabled,
  kbVisionMaxImages,
  kbAutoMetaEnabled,
  kbAutoMetaModel,
  chatModelOptions,
  modelSaving,
  saveModelSettings,
} = inject('settingsModel')
const { toolsForm, toolsSaving, saveToolsSettings, resetToDefaults } = inject('settingsForm')
const resettingDefaults = ref(false)
async function resetKnowledgeDefaults() {
  if (resettingDefaults.value) return
  resettingDefaults.value = true
  try {
    await resetToDefaults(KNOWLEDGE_PAGE_KEYS, {
      message:
        '将清除「知识库」保存过的覆盖项：检索参数、嵌入/重排模型配置与 API Key 覆盖、文档解析/OCR 参数与 AI 元数据设置，恢复默认值（环境变量/.env 配置不受影响）。嵌入/重排会回退默认本地模型，自定义模型条目需要重新添加。确定继续吗？',
      successText: '已恢复知识库默认值',
    })
  } finally {
    resettingDefaults.value = false
  }
}
const openSettingsTab = inject('openSettingsTab', null)
const subTabRequest = inject('settingsSubTabRequest', null)

/** 当前知识库设置分组（记忆上次选择由 SettingsSubnav 负责） */
const activeKnowledgeTab = ref('retrieval')

const knowledgeTabs = computed(() => [
  { key: 'retrieval', label: '检索与问答', icon: Search, badge: '' },
  { key: 'models', label: '嵌入与重排', icon: Setting, badge: '' },
  { key: 'docs', label: '文档解析', icon: Document, badge: '' },
])

watch(
  () => subTabRequest?.value,
  (req) => {
    if (!req || req.pane !== 'knowledge' || !req.tab) return
    if (knowledgeTabs.value.some((tab) => tab.key === req.tab)) {
      activeKnowledgeTab.value = req.tab
    }
  },
  { immediate: true },
)

/** OCR 扩展是否已安装且启用（未就绪时文档解析页给出能力提示） */
const ocrReady = computed(() => capabilityEnabled('ocr') && capabilityInstalled('ocr'))

function goExtensions() {
  if (typeof openSettingsTab === 'function') openSettingsTab('extensions')
}

/** 本地模型目录只显示最后一级（完整路径在编辑框里可见） */
function shortModelDir(dir) {
  const text = String(dir || '')
  const seg = text.split(/[/\\]/).filter(Boolean).pop()
  return seg || text
}

/** 保存知识库设置：模型表单（嵌入/重排/解析/元数据）静默 + 工具表单（检索参数，带提示） */
async function saveKnowledgeSettings() {
  await saveModelSettings(true)
  await saveToolsSettings()
}
</script>
