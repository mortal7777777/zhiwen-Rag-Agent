<template>
  <div class="web-search-pane">
      <div class="settings-section" data-subtab="websearch">
        <div class="settings-label-row">
          <div class="settings-label">联网搜索</div>
          <span class="provider-flex"></span>
          <el-button
            size="small"
            :loading="webTesting"
            :disabled="webProvider === 'off'"
            @click="runWebTest"
          >
            测试连接
          </el-button>
        </div>
        <div class="generic-form">
          <div class="generic-row">
            <span class="generic-label">搜索供应商</span>
            <el-select v-model="webProvider" size="small" class="generic-select">
              <el-option label="DuckDuckGo（免费）" value="duckduckgo" />
              <el-option label="SearXNG（自托管，无限量）" value="searxng" />
              <el-option label="Exa（语义搜索，免 Key 可用）" value="exa" />
              <el-option label="Tavily" value="tavily" />
              <el-option label="关闭" value="off" />
            </el-select>
          </div>
          <div v-if="webProvider === 'searxng'" class="generic-row">
            <span class="generic-label">SearXNG 地址</span>
            <el-input
              v-model="searxngBaseUrl"
              size="small"
              placeholder="http://127.0.0.1:8888"
              class="generic-select"
            />
          </div>
          <div v-if="webProvider === 'searxng'" class="generic-row">
            <span class="generic-label">引擎（可选）</span>
            <el-input
              v-model="searxngEngines"
              size="small"
              placeholder="google cse;bing（分号按质量降级）"
              class="generic-select"
            />
          </div>
          <div v-if="webProvider === 'searxng'" class="searxng-status-row">
            <span :class="['searxng-dot', statusTone]"></span>
            <span class="searxng-status-text">{{ statusText }}</span>
            <el-button size="small" text :loading="searchStatusLoading" @click="refreshSearchStatus">
              刷新
            </el-button>
            <el-button
              v-if="searchStatus && !searchStatus.reachable && searchStatus.can_start"
              size="small"
              type="primary"
              plain
              :loading="searxngStarting"
              @click="startSearxngContainer"
            >
              启动容器
            </el-button>
          </div>
          <div
            v-if="webProvider === 'searxng' && searchStatus && !searchStatus.reachable"
            class="searxng-status-hint"
          >
            {{ searchStatus.hint }}
            <template v-if="searchStatus.error"> · {{ searchStatus.error }}</template>
          </div>
          <div v-if="showStartPrompt" class="searxng-prompt">
            <div class="searxng-prompt-text">
              SearXNG 当前不可达。{{ searchStatus?.hint || '实例未启动。' }}
              可以现在启动，或继续使用免配置的 DuckDuckGo。
            </div>
            <div class="searxng-prompt-actions">
              <el-button
                type="primary"
                size="small"
                :loading="searxngStarting"
                @click="startFromPrompt"
              >
                启动
              </el-button>
              <el-button size="small" @click="showStartPrompt = false">稍后</el-button>
              <el-button size="small" @click="switchToDuckDuckGo">改用 DuckDuckGo</el-button>
            </div>
          </div>
          <div v-if="webProvider === 'exa'" class="generic-row">
            <span class="generic-label">Exa API Key（可选）</span>
            <el-input
              v-model="exaKey"
              type="password"
              show-password
              size="small"
              :placeholder="
                exaMasked
                  ? `已设置 ${exaMasked}（留空保持不变）`
                  : '不填走公共端点（免费限额）；填写可提高配额'
              "
              class="generic-select"
            />
          </div>
          <div v-if="webProvider === 'tavily'" class="generic-row">
            <span class="generic-label">Tavily Key</span>
            <el-input
              v-model="tavilyKey"
              type="password"
              show-password
              size="small"
              :placeholder="tavilyMasked ? `已设置 ${tavilyMasked}（留空保持不变）` : '未设置'"
              class="generic-select"
            />
          </div>
          <div class="generic-row">
            <span class="generic-label">结果条数</span>
            <el-input-number v-model="webMaxResults" :min="1" :max="20" size="small" />
          </div>
          <div class="generic-row">
            <span class="generic-label">降级链（失败自动切换）</span>
            <el-input
              v-model="webProviderChain"
              size="small"
              placeholder="exa,searxng,duckduckgo"
              class="generic-select"
            />
            <span class="generic-hint">主供应商报错/超时/0 结果时按顺序尝试；留空=只用当前供应商</span>
          </div>
          <div class="generic-row">
            <span class="generic-label">检索语言</span>
            <el-select v-model="webLanguage" size="small" class="generic-select">
              <el-option label="自动识别（按查询语言）" value="auto" />
              <el-option label="中文（zh-CN）" value="zh-CN" />
              <el-option label="English（en-US）" value="en-US" />
            </el-select>
          </div>
          <div class="generic-row">
            <span class="generic-label">摘要总预算（字符）</span>
            <el-input-number
              v-model="webSnippetBudget"
              :min="500"
              :max="8000"
              :step="100"
              size="small"
            />
            <span class="generic-hint">前 2 条最多 600 字符，其余 250 字符</span>
          </div>
          <div class="generic-row">
            <span class="generic-label">单域最多保留条数</span>
            <el-input-number v-model="webMaxPerDomain" :min="1" :max="5" size="small" />
            <span class="generic-hint">同一可注册域最多保留的结果数，防止刷屏</span>
          </div>
          <div class="generic-row">
            <span class="generic-label">自定义域名可信度（JSON）</span>
            <el-input
              v-model="webDomainRules"
              type="textarea"
              :rows="2"
              size="small"
              placeholder="{&quot;high&quot;:[&quot;example.org&quot;],&quot;low&quot;:[&quot;spam.com&quot;],&quot;remove&quot;:[]}"
              class="generic-select"
            />
          </div>
        </div>
        <div class="provider-hint">
          当前已保存的搜索降级链：{{ savedChainDisplay }}（测试连接会显示实际使用的来源、各源耗时与失败原因）。
        </div>
        <div class="provider-hint">
          测试使用当前<strong>已保存</strong>的配置（改完先点底部保存）；会真实请求一次搜索，
          降级链会逐个尝试并显示每个供应商的耗时/条数/错误。可信度分四档：high（官方/学术/权威媒体/官方文档）、
          medium（技术社区/门户）、unknown（未知域名，按中低可信需核验）、low（社交/UGC/内容农场），
          低/未知来源默认折叠并在摘要中标注是否多源印证。摘要总预算自适应，超过上限时优先保留可信来源。
          SearXNG 引擎支持质量分组（逗号=同组并发，分号=前一组零结果才降级）；Google 需容器走宿主机代理，
          默认分组 google cse;bing 已移除解析不稳定的 baidu/sogou。
        </div>
        <div v-if="webTestResult" :class="['web-test-result', webTestResult.ok ? 'ok' : 'err']">
          <div class="web-test-line">
            {{ webTestResult.ok ? '✓ 连接正常' : '✗ 连接失败' }}
            · {{ webTestResult.provider }}
            <template v-if="webTestResult.provider_used && webTestResult.provider_used !== webTestResult.provider">
              → 实际来源 {{ webTestResult.provider_used }}
            </template>
            · {{ webTestResult.elapsed_ms }}ms
            · {{ webTestResult.count }} 条
            <template v-if="webTestResult.error"> · {{ webTestResult.error }}</template>
          </div>
          <div v-if="webTestResult.error_hint" class="web-test-hint">
            {{ webTestResult.error_hint }}
          </div>
          <div v-if="webTestResult.attempts?.length" class="web-test-attempts">
            <span
              v-for="a in webTestResult.attempts"
              :key="a.provider"
              :class="['web-test-attempt', a.ok ? 'ok' : 'err']"
            >
              {{ a.provider }}：{{ a.ok ? `${a.count} 条 · ${a.elapsed_ms}ms` : (a.error || '失败') }}
            </span>
          </div>
          <div v-for="(item, i) in webTestResult.results" :key="i" class="web-test-item">
            <div class="web-test-item-head">
              <span class="web-test-title">{{ item.title || '(无标题)' }}</span>
              <span v-if="item.credibility" :class="['web-cred', item.credibility]">
                {{ credLabel(item.credibility) }}
              </span>
              <span v-if="item.domain" class="web-test-meta">{{ item.domain }}</span>
              <span v-if="item.published_at" class="web-test-meta">{{ item.published_at }}</span>
              <span v-if="item.corroborated" class="web-test-meta">多源印证</span>
              <span v-else-if="item.verification_note" class="web-test-meta warn">
                {{ item.verification_note }}
              </span>
            </div>
            <div v-if="item.snippet" class="web-test-snippet">{{ item.snippet }}</div>
            <div class="web-test-url">{{ item.url }}</div>
          </div>
        </div>
      </div>

    <div class="settings-save-row">
      <el-button
        type="primary"
        :loading="modelSaving"
        @click="saveWebSettings"
      >
        保存联网搜索设置
      </el-button>
      <SettingsDefaultsButton :busy="resettingDefaults" @click="resetWebDefaults" />
    </div>
  </div>
</template>

<script setup>
/**
 * 设置页 · 联网搜索（2026-12-21 从「检索与联网」面板拆出，嵌入「工具与审批」页签）。
 * 字段来自 useModelSettings（与对话模型同一保存载荷，保存后立即生效）。
 */
import { computed, inject, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { testWebSearch } from '../../api'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import { WEBSEARCH_PAGE_KEYS } from '../../utils/settingsPageKeys.js'

const { resetToDefaults } = inject('settingsForm')
const resettingDefaults = ref(false)
async function resetWebDefaults() {
  if (resettingDefaults.value) return
  resettingDefaults.value = true
  try {
    await resetToDefaults(WEBSEARCH_PAGE_KEYS, {
      message:
        '将清除「联网搜索」保存过的覆盖项（搜索供应商、降级链、SearXNG 地址与搜索 API Key 覆盖等），恢复默认值（环境变量/.env 配置不受影响）。确定继续吗？',
      successText: '已恢复联网搜索默认值',
    })
  } finally {
    resettingDefaults.value = false
  }
}

const {
  webProvider,
  searxngBaseUrl,
  searxngEngines,
  tavilyKey,
  tavilyMasked,
  exaKey,
  exaMasked,
  webMaxResults,
  webProviderChain,
  webLanguage,
  webSnippetBudget,
  webMaxPerDomain,
  webDomainRules,
  modelSaving,
  settingsModel,
  saveModelSettings,
  searchStatus,
  searchStatusLoading,
  searxngStarting,
  refreshSearchStatus,
  startSearxngContainer,
} = inject('settingsModel')

const webTesting = ref(false)
const webTestResult = ref(null)

function credLabel(cred) {
  return (
    {
      high: '高可信',
      medium: '中可信',
      low: '低可信',
      unknown: '未知来源',
    }[cred] || cred
  )
}

// 保存后「实例不可达」引导条：启动 / 稍后 / 改用 DuckDuckGo
const showStartPrompt = ref(false)

const statusText = computed(() => {
  if (searchStatusLoading.value) return '检测中…'
  const st = searchStatus.value
  if (!st) return '尚未检测（点「刷新」按已保存配置检测）'
  if (st.reachable) return `实例可达（${st.base_url}）`
  const labels = {
    no_url: '未配置地址',
    no_docker: '未安装 Docker',
    engine_down: 'Docker 引擎未运行',
    no_container: '未找到 searxng 容器',
    container_stopped: '容器已停止',
    unreachable: '容器在运行但实例不可达',
    probe_error: '状态探测失败',
    not_searxng: '非 SearXNG 供应商（状态按已保存配置）',
  }
  return labels[st.reason] || '实例不可达'
})

const statusTone = computed(() => {
  if (!searchStatus.value) return 'unknown'
  return searchStatus.value.reachable ? 'ok' : 'err'
})

/** 当前已保存的搜索链（主供应商 + 降级链去重；仅展示，不随表单草稿变化） */
const savedChainDisplay = computed(() => {
  const editable = settingsModel.value?.editable || {}
  const primary = String(editable.web_search_provider || 'duckduckgo').toLowerCase()
  const order = [primary]
  const raw = String(editable.web_search_provider_chain || '')
    .replace(/→/g, ' ')
    .replace(/->/g, ' ')
  for (const token of raw.split(/[,;，；\s]+/)) {
    const p = token.trim().toLowerCase()
    if (['duckduckgo', 'searxng', 'tavily', 'exa'].includes(p) && !order.includes(p)) {
      order.push(p)
    }
  }
  return order.join(' → ')
})

/** 面板首次出现且供应商已是 searxng 时，按已保存配置探测一次 */
onMounted(() => {
  if (webProvider.value === 'searxng') refreshSearchStatus()
})

/** 用已保存配置试搜一次（不消费表单草稿，避免测试结果与生效配置不一致） */
async function runWebTest() {
  webTesting.value = true
  try {
    webTestResult.value = await testWebSearch('OpenAI')
  } catch (error) {
    webTestResult.value = null
    ElMessage.error(error.response?.data?.detail || '联网搜索测试失败')
  } finally {
    webTesting.value = false
  }
}

/** 保存联网搜索设置（走模型表单保存；SearXNG 不可达时给出启动引导） */
async function saveWebSettings() {
  const res = await saveModelSettings()
  if (!res) return
  if (webProvider.value !== 'searxng') {
    showStartPrompt.value = false
    return
  }
  // PUT 只在「切到 SearXNG / 改了实例地址」时带回 search_status，避免每次保存都探测
  const status = res?.search_status
  if (status && !status.reachable) {
    searchStatus.value = status
    showStartPrompt.value = true
    return
  }
  await refreshSearchStatus()
  if (searchStatus.value?.reachable) showStartPrompt.value = false
}

async function startFromPrompt() {
  const res = await startSearxngContainer()
  if (res?.ok) showStartPrompt.value = false
}

/** 引导条第三选项：退回免配置的 DuckDuckGo 并立即保存 */
async function switchToDuckDuckGo() {
  webProvider.value = 'duckduckgo'
  showStartPrompt.value = false
  searchStatus.value = null
  await saveModelSettings(true)
  ElMessage.success('已改用 DuckDuckGo（免费，无需本地实例）')
}
</script>

<style scoped>
.web-test-result {
  margin-top: 10px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-card-2);
  font-size: var(--font-xs);
  line-height: 1.6;
}

.web-test-result.ok {
  border-color: color-mix(in srgb, var(--el-color-success) 45%, var(--border));
}

.web-test-result.err {
  border-color: color-mix(in srgb, var(--el-color-danger) 45%, var(--border));
}

.web-test-line {
  color: var(--text-2);
  word-break: break-word;
}

.web-test-hint {
  margin-top: 4px;
  color: var(--warning-text);
  word-break: break-word;
}

.web-test-attempts {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 5px;
}

.web-test-attempt {
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  font-size: var(--font-2xs);
}

.web-test-attempt.ok {
  color: var(--success-text);
}

.web-test-attempt.err {
  color: var(--danger-text);
}

.web-test-item {
  margin-top: 6px;
  color: var(--text-3);
  word-break: break-all;
}

.web-test-item-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.web-test-title {
  color: var(--text-2);
}

.web-test-meta {
  font-size: var(--font-2xs);
  color: var(--text-3);
}

.web-test-meta.warn {
  color: var(--warning-text);
}

.web-test-snippet {
  margin-top: 2px;
  color: var(--text-3);
  font-size: var(--font-2xs);
  line-height: 1.55;
  word-break: break-word;
}

.web-test-url {
  margin-top: 2px;
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
}

.web-cred {
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  font-size: var(--font-2xs);
}

.web-cred.high {
  color: var(--success-text);
}

.web-cred.medium {
  color: var(--primary-text);
}

.web-cred.low {
  color: var(--danger-text);
}

.web-cred.unknown {
  color: var(--warning-text);
}

/* SearXNG 实例/容器状态行与保存后引导条（2026-12） */
.searxng-status-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 0;
  border-bottom: 1px solid var(--border);
  font-size: var(--font-xs);
  color: var(--text-2);
}

.searxng-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--text-3);
}

.searxng-dot.ok {
  background: var(--el-color-success);
}

.searxng-dot.err {
  background: var(--el-color-danger);
}

.searxng-status-text {
  flex: 1;
  min-width: 0;
  word-break: break-word;
}

.searxng-status-hint {
  padding: 2px 0 8px;
  font-size: var(--font-2xs);
  color: var(--text-3);
  line-height: 1.6;
  word-break: break-word;
}

.searxng-prompt {
  margin: 8px 0;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid color-mix(in srgb, var(--el-color-warning) 45%, var(--border));
  background: var(--bg-card-2);
  font-size: var(--font-xs);
  line-height: 1.6;
}

.searxng-prompt-text {
  color: var(--text-2);
  word-break: break-word;
}

.searxng-prompt-actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}
</style>
