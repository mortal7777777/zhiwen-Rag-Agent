<template>
  <aside v-if="visible" class="onboarding" aria-label="新手上手引导">
    <header class="onboarding-head">
      <div class="onboarding-heading">
        <span class="onboarding-badge">3 步开始</span>
        <span class="onboarding-sub">配置模型 → 接入知识库 → 开始提问，两分钟就能用起来</span>
      </div>
      <button
        type="button"
        class="onboarding-close"
        aria-label="跳过引导"
        title="跳过引导"
        @click="dismiss"
      >
        ×
      </button>
    </header>

    <ol class="onboarding-steps">
      <!-- 第 1 步：配置模型 -->
      <li class="onboarding-step" :class="{ done: state.step1Done }">
        <div class="step-head">
          <span class="step-mark" aria-hidden="true">{{ state.step1Done ? '✓' : '1' }}</span>
          <div class="step-title-wrap">
            <div class="step-title">配置模型</div>
            <div class="step-desc">
              {{
                state.step1Done
                  ? '对话模型已就绪'
                  : '选一个常见供应商模板，粘贴 API Key 后测试连接并保存'
              }}
            </div>
          </div>
        </div>
        <div v-if="!state.step1Done" class="step-body">
          <div class="preset-row" role="tablist" aria-label="供应商模板">
            <button
              v-for="p in ONBOARDING_PRESETS"
              :key="p.key"
              type="button"
              role="tab"
              :aria-selected="presetKey === p.key ? 'true' : 'false'"
              :class="['preset-chip', { active: presetKey === p.key }]"
              @click="selectPreset(p.key)"
            >
              {{ p.name }}
            </button>
          </div>
          <div class="onboard-form">
            <label class="onboard-field">
              <span class="onboard-label">接口地址（base_url）</span>
              <el-input
                v-model="draft.baseUrl"
                placeholder="https://api.deepseek.com"
                spellcheck="false"
              />
            </label>
            <label class="onboard-field">
              <span class="onboard-label">模型</span>
              <el-input v-model="draft.model" placeholder="模型 ID" spellcheck="false" />
            </label>
            <label class="onboard-field onboard-field-wide">
              <span class="onboard-label">API Key</span>
              <el-input
                v-model="draft.apiKey"
                type="password"
                show-password
                autocomplete="off"
                placeholder="sk-..."
                spellcheck="false"
                @keydown.enter="saveProvider"
              />
            </label>
          </div>
          <div v-if="preset.note || preset.docs_url" class="preset-note">
            <span>{{ preset.note }}</span>
            <a
              v-if="preset.docs_url"
              :href="preset.docs_url"
              target="_blank"
              rel="noopener noreferrer"
            >获取 API Key / 文档 ↗</a>
          </div>
          <div
            v-if="testBusy || testResult"
            class="test-result"
            :class="testResult?.ok ? 'ok' : testResult ? 'fail' : ''"
            role="status"
          >
            <template v-if="testBusy">正在测试连接…</template>
            <template v-else-if="testResult?.ok">
              ✓ 连接成功{{ testResult.latency_ms ? ` · ${testResult.latency_ms}ms` : '' }}
            </template>
            <template v-else>✗ {{ testResult?.error || '连接失败' }}</template>
          </div>
          <div class="step-actions">
            <el-button :loading="testBusy" :disabled="saving" @click="runTest">
              测试连接
            </el-button>
            <el-button type="primary" :loading="saving" :disabled="testBusy" @click="saveProvider">
              保存并使用
            </el-button>
          </div>
        </div>
        <div v-else class="step-summary">
          已配置：{{ state.providerName || '对话供应商' }}{{ state.providerModel ? ` · ${state.providerModel}` : '' }}
        </div>
      </li>

      <!-- 第 2 步：接入知识库 -->
      <li
        class="onboarding-step"
        :class="{ done: step2Done, muted: state.kb === 'skipped' && !step2Done }"
      >
        <div class="step-head">
          <span class="step-mark" aria-hidden="true">{{ step2Done ? '✓' : '2' }}</span>
          <div class="step-title-wrap">
            <div class="step-title">接入知识库</div>
            <div class="step-desc">
              {{
                step2Done
                  ? '知识库能力可用'
                  : '本机已有 OpenSearch / OCR / 本地模型时可直接接入，不必重复下载'
              }}
            </div>
          </div>
        </div>
        <div v-if="!step2Done && state.kb !== 'skipped'" class="step-body">
          <div v-if="discoverError" class="test-result fail" role="status">{{ discoverError }}</div>
          <div v-if="discovery" class="discover-list">
            <div v-if="!discovery.items.length" class="discover-empty">
              未发现本机已有的 OpenSearch / OCR / 本地模型服务，可稍后到「设置 → 扩展」安装知识库。
            </div>
            <div v-for="item in discovery.items" :key="item.id" class="discover-item">
              <span class="discover-name">{{ item.label }}</span>
              <span class="discover-detail">{{ item.detail }}</span>
            </div>
          </div>
          <div class="step-actions">
            <el-button :loading="scanning" :disabled="attachBusy" @click="scanLocal">
              扫描本机已有服务
            </el-button>
            <el-button
              v-if="discovery"
              type="primary"
              :loading="attachBusy"
              :disabled="scanning || !discovery.count"
              @click="attachFound"
            >
              一键接入{{ discovery.count ? `（${discovery.count} 项）` : '' }}
            </el-button>
            <el-button text @click="openExtensions">去设置安装</el-button>
            <el-button text @click="skipKb">稍后</el-button>
          </div>
          <div v-if="attachError" class="test-result fail" role="status">{{ attachError }}</div>
        </div>
        <div v-else-if="step2Done" class="step-summary">
          ✓ 知识库已接入{{ kbReady ? '' : '（在「设置 → 扩展」启用后即可检索文档）' }}
        </div>
        <div v-else class="step-summary">已跳过——可稍后在「设置 → 扩展」安装或启用知识库</div>
      </li>

      <!-- 第 3 步：开始提问 -->
      <li class="onboarding-step">
        <div class="step-head">
          <span class="step-mark" aria-hidden="true">3</span>
          <div class="step-title-wrap">
            <div class="step-title">开始提问</div>
            <div class="step-desc">点一条示例问题直接发送，或在下方输入框输入自己的问题</div>
          </div>
        </div>
        <div class="step-body">
          <div class="sample-row">
            <button
              v-for="q in ONBOARDING_SAMPLE_QUESTIONS"
              :key="q"
              type="button"
              class="sample-q"
              @click="askSample(q)"
            >
              <span class="sample-q-text">{{ q }}</span>
              <span class="sample-q-arrow" aria-hidden="true">→</span>
            </button>
          </div>
        </div>
      </li>
    </ol>

    <footer class="onboarding-foot">
      <button type="button" class="onboarding-skip" @click="dismiss">跳过引导</button>
      <span class="onboarding-foot-hint">之后可在「设置 → 模型」随时修改供应商</span>
    </footer>
  </aside>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { discoverExtensions, attachExistingExtensions } from '../../api/extensions'
import { getSettings, saveSettings, testProvider } from '../../api/settings'
import { refreshCapabilities } from '../../composables/useCapabilities'
import {
  ONBOARDING_PRESETS,
  ONBOARDING_SAMPLE_QUESTIONS,
  appendProvider,
  buildAttachPayload,
  buildOnboardingProvider,
  findOnboardingPreset,
  loadOnboardingState,
  sanitizeOnboardingState,
  saveOnboardingState,
  shouldShowOnboarding,
  summarizeDiscovery,
  validateOnboardingDraft,
} from '../../utils/onboarding.js'

const props = defineProps({
  /** 会话列表与供应商列表都已加载完成（避免首帧闪烁） */
  loaded: { type: Boolean, default: false },
  /** 是否已配置可用的对话供应商 */
  hasProvider: { type: Boolean, default: false },
  /** 会话总数（已有会话的旧用户不显示引导） */
  sessionCount: { type: Number, default: 0 },
  /** 知识库扩展已安装并启用 */
  kbReady: { type: Boolean, default: false },
})

const emit = defineEmits(['provider-saved', 'ask', 'open-settings', 'capabilities-changed'])

const state = reactive(loadOnboardingState())
watch(state, () => saveOnboardingState(sanitizeOnboardingState(state)), { deep: true })

const visible = computed(() =>
  shouldShowOnboarding(state, {
    loaded: props.loaded,
    hasChatProvider: props.hasProvider,
    sessionCount: props.sessionCount,
  }),
)

// 已开始走引导（配好模型）后一旦产生会话，视为引导完成不再显示
watch(
  () => props.sessionCount,
  (count) => {
    if (props.loaded && count > 0 && state.step1Done && !state.completed) {
      state.completed = true
    }
  },
)

function dismiss() {
  state.skipped = true
}

// ---------------- 第 1 步：供应商模板 / 测试连接 / 保存 ----------------
const presetKey = ref('deepseek')
const preset = computed(() => findOnboardingPreset(presetKey.value))
const draft = reactive({
  baseUrl: preset.value.base_url,
  model: preset.value.model,
  apiKey: '',
})
const testBusy = ref(false)
const testResult = ref(null)
const saving = ref(false)

function selectPreset(key) {
  presetKey.value = key
  const next = findOnboardingPreset(key)
  draft.baseUrl = next.base_url
  draft.model = next.model
  draft.apiKey = ''
  testResult.value = null
}

function buildDraftProvider() {
  return buildOnboardingProvider(preset.value, {
    baseUrl: draft.baseUrl,
    model: draft.model,
    apiKey: draft.apiKey,
  })
}

async function runTest() {
  const error = validateOnboardingDraft(draft)
  if (error) {
    ElMessage.warning(error)
    return
  }
  testBusy.value = true
  testResult.value = null
  try {
    const res = await testProvider(buildDraftProvider())
    testResult.value = res && typeof res === 'object' ? res : { ok: false, error: '连接测试失败' }
  } catch (err) {
    testResult.value = {
      ok: false,
      error: err?.response?.data?.detail || err?.message || '连接测试失败',
    }
  } finally {
    testBusy.value = false
  }
}

async function saveProvider() {
  if (saving.value) return
  const error = validateOnboardingDraft(draft)
  if (error) {
    ElMessage.warning(error)
    return
  }
  saving.value = true
  try {
    const provider = buildDraftProvider()
    const snapshot = await getSettings()
    const existing = Array.isArray(snapshot?.providers) ? snapshot.providers : []
    const payload = appendProvider(existing, provider)
    await saveSettings(payload)
    state.step1Done = true
    state.providerName = provider.name
    state.providerModel = provider.model
    ElMessage.success('模型已配置，可以开始提问了')
    emit('provider-saved')
  } catch (err) {
    ElMessage.error(err?.response?.data?.detail || '保存失败')
  } finally {
    saving.value = false
  }
}

// ---------------- 第 2 步：接入本机已有服务 ----------------
const scanning = ref(false)
const attachBusy = ref(false)
const discoverError = ref('')
const attachError = ref('')
const discoverResult = ref(null)
const discovery = computed(() =>
  discoverResult.value ? summarizeDiscovery(discoverResult.value) : null,
)
const step2Done = computed(() => props.kbReady || state.kb === 'done')

async function scanLocal() {
  if (scanning.value) return
  scanning.value = true
  discoverError.value = ''
  attachError.value = ''
  try {
    const res = await discoverExtensions({})
    discoverResult.value = res && typeof res === 'object' ? res : { detected: {} }
  } catch (err) {
    discoverResult.value = null
    discoverError.value = err?.response?.data?.detail || err?.message || '本机服务探测失败'
  } finally {
    scanning.value = false
  }
}

async function attachFound() {
  if (attachBusy.value || !discoverResult.value) return
  attachBusy.value = true
  attachError.value = ''
  try {
    const res = await attachExistingExtensions(buildAttachPayload(discoverResult.value))
    const attached = Array.isArray(res?.attached) ? res.attached : []
    await refreshCapabilities(true)
    emit('capabilities-changed')
    if (attached.length) {
      state.kb = 'done'
      const labels = attached.map((id) =>
        id === 'knowledge_base' ? '知识库' : id === 'ocr' ? 'OCR' : id,
      )
      ElMessage.success(`已接入：${labels.join('、')}`)
    } else {
      const skipped = res?.skipped && typeof res.skipped === 'object' ? res.skipped : {}
      attachError.value =
        Object.values(skipped).filter(Boolean).join('；') ||
        '没有可接入的资源，请检查上方探测结果或稍后到「设置 → 扩展」安装'
    }
  } catch (err) {
    attachError.value = err?.response?.data?.detail || err?.message || '接入已有服务失败'
  } finally {
    attachBusy.value = false
  }
}

function skipKb() {
  state.kb = 'skipped'
}

function openExtensions() {
  emit('open-settings', 'extensions')
}

// ---------------- 第 3 步：示例问题 ----------------
function askSample(text) {
  if (!state.step1Done && !props.hasProvider) {
    ElMessage.warning('请先完成第 1 步：配置模型')
    return
  }
  emit('ask', text)
}
</script>

<style scoped>
.onboarding {
  width: 100%;
  max-width: 720px;
  margin: 0 0 22px;
  padding: 16px 18px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--bg-card-2);
  box-shadow: var(--shadow-soft);
  text-align: left;
  animation: fade-up var(--dur-slow) var(--ease-out) both;
}

.onboarding-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}

.onboarding-heading {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.onboarding-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 9px;
  border-radius: var(--radius-pill);
  background: var(--primary-soft);
  color: var(--primary-text);
  font-size: var(--font-2xs);
  font-weight: 600;
  letter-spacing: 0.04em;
}

.onboarding-sub {
  color: var(--text-3);
  font-size: var(--font-xs);
}

.onboarding-close {
  flex: none;
  width: 24px;
  height: 24px;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-3);
  font-size: 18px;
  line-height: 1;
  cursor: pointer;
}

.onboarding-close:hover {
  background: var(--bg-hover);
  color: var(--text-1);
}

.onboarding-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.onboarding-step {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-chat);
}

.onboarding-step.done {
  border-color: color-mix(in srgb, var(--success) 35%, var(--border));
}

.onboarding-step.muted {
  opacity: 0.82;
}

.step-head {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.step-mark {
  flex: none;
  width: 22px;
  height: 22px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--primary-soft);
  color: var(--primary-text);
  font-size: var(--font-xs);
  font-weight: 700;
}

.onboarding-step.done .step-mark {
  background: color-mix(in srgb, var(--success) 16%, transparent);
  color: var(--success-text);
}

.step-title-wrap {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.step-title {
  color: var(--text-1);
  font-size: var(--font-sm);
  font-weight: 600;
}

.step-desc {
  color: var(--text-3);
  font-size: var(--font-2xs);
  line-height: 1.55;
}

.step-body {
  margin-top: 10px;
  padding-left: 32px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.step-summary {
  margin-top: 6px;
  padding-left: 32px;
  color: var(--success-text);
  font-size: var(--font-xs);
}

.onboarding-step.muted .step-summary {
  color: var(--text-3);
}

.preset-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.preset-chip {
  padding: 4px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--text-2);
  font: inherit;
  font-size: var(--font-xs);
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s, color 0.15s;
}

.preset-chip:hover {
  border-color: color-mix(in srgb, var(--primary) 50%, var(--border));
  color: var(--primary-text);
}

.preset-chip.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-text);
  font-weight: 600;
}

.onboard-form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.onboard-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.onboard-field-wide {
  grid-column: 1 / -1;
}

.onboard-label {
  color: var(--text-3);
  font-size: var(--font-2xs);
}

.preset-note {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  color: var(--text-3);
  font-size: var(--font-2xs);
}

.preset-note a {
  color: var(--primary-text);
  text-decoration: none;
}

.preset-note a:hover {
  text-decoration: underline;
}

.test-result {
  font-size: var(--font-xs);
  color: var(--text-2);
}

.test-result.ok {
  color: var(--success-text);
}

.test-result.fail {
  color: var(--danger-text);
  word-break: break-word;
}

.step-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.discover-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-card);
  font-size: var(--font-2xs);
}

.discover-empty {
  color: var(--text-3);
}

.discover-item {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: baseline;
}

.discover-name {
  color: var(--text-1);
  font-weight: 600;
}

.discover-detail {
  color: var(--text-3);
  word-break: break-all;
}

.sample-row {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.sample-q {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-card);
  color: var(--text-1);
  font: inherit;
  font-size: var(--font-xs);
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s, color 0.15s;
}

.sample-q:hover {
  border-color: color-mix(in srgb, var(--primary) 50%, var(--border));
  background: var(--bg-active);
  color: var(--primary-text);
}

.sample-q-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sample-q-arrow {
  flex: none;
  color: var(--text-3);
}

.onboarding-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 10px;
}

.onboarding-skip {
  border: none;
  background: transparent;
  padding: 2px 0;
  color: var(--text-3);
  font: inherit;
  font-size: var(--font-2xs);
  cursor: pointer;
}

.onboarding-skip:hover {
  color: var(--text-1);
  text-decoration: underline;
}

.onboarding-foot-hint {
  color: var(--text-3);
  font-size: var(--font-2xs);
}

@media (max-width: 640px) {
  .onboard-form {
    grid-template-columns: 1fr;
  }
  .step-body,
  .step-summary {
    padding-left: 0;
  }
}
</style>
