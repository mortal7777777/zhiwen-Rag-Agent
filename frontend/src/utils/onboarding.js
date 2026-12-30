/**
 * 首次上手引导（「3 步开始」卡片）纯逻辑：供应商模板、草稿校验、
 * 引导状态持久化与显示条件（Node 可直接测试，check_onboarding.mjs）。
 */

export const ONBOARDING_KEY = 'rag_onboarding_state_v1'

/** 内置供应商模板：选一个预填接口地址与推荐模型，API Key 仍需用户粘贴。 */
export const ONBOARDING_PRESETS = [
  {
    key: 'deepseek',
    name: 'DeepSeek',
    base_url: 'https://api.deepseek.com',
    api_format: '',
    model: 'deepseek-v4-flash',
    models: ['deepseek-v4-flash', 'deepseek-v4-pro'],
    note: '官方 OpenAI 兼容端点',
    docs_url: 'https://api-docs.deepseek.com',
  },
  {
    key: 'openai',
    name: 'OpenAI',
    base_url: 'https://api.openai.com/v1',
    api_format: '',
    model: 'gpt-4.1-mini',
    models: ['gpt-4.1-mini', 'gpt-4.1'],
    note: 'OpenAI 官方接口',
    docs_url: 'https://platform.openai.com/api-keys',
  },
  {
    key: 'anthropic',
    name: 'Anthropic',
    base_url: 'https://api.anthropic.com',
    api_format: 'anthropic',
    model: 'claude-sonnet-5-5',
    models: ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5'],
    note: 'Anthropic Messages 协议',
    docs_url: 'https://console.anthropic.com',
  },
  {
    key: 'openrouter',
    name: 'OpenRouter',
    base_url: 'https://openrouter.ai/api/v1',
    api_format: '',
    model: 'openai/gpt-4.1-mini',
    models: ['openai/gpt-4.1-mini', 'anthropic/claude-sonnet-4'],
    note: '多模型网关（模型 ID 可在模型页复制）',
    docs_url: 'https://openrouter.ai/models',
  },
  {
    key: 'custom',
    name: '自定义（OpenAI 兼容）',
    base_url: '',
    api_format: '',
    model: '',
    models: [],
    note: '任意 OpenAI 兼容接口，手动填写地址与模型',
    docs_url: '',
  },
]

/** 引导第 3 步的示例问题（点击填入并发送；未配置模型时先提示完成第 1 步）。 */
export const ONBOARDING_SAMPLE_QUESTIONS = [
  '用三句话解释 RAG（检索增强生成）的核心思路',
  '帮我把一段冗长的会议纪要整理成行动项清单',
  '写一个 Python 脚本，统计指定文件夹里每种文件的数量和大小',
]

export const DEFAULT_ONBOARDING_STATE = {
  skipped: false,
  completed: false,
  step1Done: false,
  kb: 'pending', // pending | done | skipped
  providerName: '',
  providerModel: '',
}

export function sanitizeOnboardingState(raw) {
  const src = raw && typeof raw === 'object' ? raw : {}
  return {
    skipped: src.skipped === true,
    completed: src.completed === true,
    step1Done: src.step1Done === true,
    kb: ['pending', 'done', 'skipped'].includes(src.kb) ? src.kb : 'pending',
    providerName: typeof src.providerName === 'string' ? src.providerName.slice(0, 60) : '',
    providerModel: typeof src.providerModel === 'string' ? src.providerModel.slice(0, 80) : '',
  }
}

export function loadOnboardingState(storage = globalThis.localStorage) {
  try {
    const raw = storage?.getItem?.(ONBOARDING_KEY)
    if (!raw) return { ...DEFAULT_ONBOARDING_STATE }
    return sanitizeOnboardingState(JSON.parse(raw))
  } catch {
    return { ...DEFAULT_ONBOARDING_STATE }
  }
}

export function saveOnboardingState(state, storage = globalThis.localStorage) {
  try {
    storage?.setItem?.(ONBOARDING_KEY, JSON.stringify(sanitizeOnboardingState(state)))
    return true
  } catch {
    return false
  }
}

/**
 * 引导卡片是否显示：
 * - 已跳过 / 已完成 → 不显示；
 * - 已有会话（无论是否走完引导）→ 不显示（主流程已跑起来）；
 * - 已完成第 1 步（用户已开始走引导）→ 继续显示剩余步骤；
 * - 未开始过：仅在「已加载完成 + 没有任何对话供应商 + 没有任何会话」时显示。
 */
export function shouldShowOnboarding(
  state,
  { loaded = true, hasChatProvider = false, sessionCount = 0 } = {},
) {
  if (!loaded) return false
  const st = sanitizeOnboardingState(state)
  if (st.skipped || st.completed) return false
  if (Number(sessionCount) > 0) return false
  if (st.step1Done) return true
  if (hasChatProvider) return false
  return true
}

export function findOnboardingPreset(key) {
  return ONBOARDING_PRESETS.find((p) => p.key === key) || ONBOARDING_PRESETS[0]
}

/** 校验引导表单草稿；返回错误文案（空串 = 通过）。 */
export function validateOnboardingDraft(draft) {
  const baseUrl = String(draft?.baseUrl ?? draft?.base_url ?? '').trim()
  const model = String(draft?.model ?? '').trim()
  const apiKey = String(draft?.apiKey ?? draft?.api_key ?? '').trim()
  if (!baseUrl) return '请填写接口地址'
  if (!/^https?:\/\//i.test(baseUrl)) return '接口地址需以 http:// 或 https:// 开头'
  if (!model) return '请填写默认模型'
  if (!apiKey) return '请粘贴 API Key'
  return ''
}

/**
 * 由模板 + 用户输入构造对话供应商（与设置页 confirmAddProvider 产出的字段一致，
 * 可直接用于 POST /settings/providers/test 与 PUT /settings 的 providers 列表）。
 */
export function buildOnboardingProvider(preset, options = {}) {
  const src = preset && typeof preset === 'object' ? preset : {}
  const name = String(options.name || src.name || '自定义').trim() || '自定义'
  const baseUrl = String(options.baseUrl || src.base_url || '').trim()
  const model = String(options.model || src.model || '').trim()
  const seedModels = Array.isArray(src.models) ? src.models.map(String) : []
  const models = [...new Set([model, ...seedModels].map((m) => m.trim()).filter(Boolean))]
  const provider = {
    id: String(options.id || `p_${Date.now().toString(36)}`),
    name,
    type: 'chat',
    base_url: baseUrl,
    api_key: String(options.apiKey || '').trim(),
    model,
    models,
    enabled: true,
    note: String(src.note || '').slice(0, 120),
    thinking_enabled: src.thinking_enabled !== false,
    thinking_effort: 'high',
    supports_vision: false,
    vision_models: [],
  }
  const fmt = String(src.api_format || '').trim().toLowerCase()
  if (fmt === 'anthropic' || fmt === 'openai') provider.api_format = fmt
  return provider
}

/** 把新供应商并入既有列表并设为激活对话供应商（PUT /settings 的 providers 整表覆盖）。 */
export function appendProvider(providers, provider, activeId = provider?.id) {
  const list = Array.isArray(providers) ? providers.slice() : []
  if (!provider || !provider.id) {
    return { providers: list, active_chat_provider: activeId || '' }
  }
  const index = list.findIndex((p) => p && p.id === provider.id)
  if (index >= 0) list[index] = provider
  else list.push(provider)
  return { providers: list, active_chat_provider: activeId || provider.id }
}

/** 第 2 步（接入知识库）的探测结果 → 可接入项摘要（与扩展页 attach 对话框同口径）。 */
export function summarizeDiscovery(result) {
  const detected = result?.detected && typeof result.detected === 'object' ? result.detected : {}
  const installed = result?.installed && typeof result.installed === 'object' ? result.installed : {}
  const opensearch = !!detected.opensearch?.available
  const ocr = !!detected.ocr?.available
  const localModels = !!detected.local_models?.available
  const kbInstalled = !!installed.knowledge_base
  const ocrInstalled = !!installed.ocr
  const attachable = {
    knowledge_base: opensearch && !kbInstalled,
    ocr: ocr && !ocrInstalled,
    local_models: localModels && (opensearch && !kbInstalled || kbInstalled),
  }
  const items = []
  if (opensearch) {
    items.push({
      id: 'opensearch',
      label: `OpenSearch（${detected.opensearch.mode === 'external' ? '外部服务' : '本机安装'}）`,
      detail: String(detected.opensearch.detail || detected.opensearch.url || ''),
    })
  }
  if (ocr) {
    items.push({
      id: 'ocr',
      label: `OCR Worker（${detected.ocr.mode === 'external' ? '外部服务' : '本机 Python + 脚本'}）`,
      detail: String(detected.ocr.detail || ''),
    })
  }
  if (localModels) {
    items.push({
      id: 'local_models',
      label: '本地嵌入 / 重排模型',
      detail: String(detected.local_models.detail || ''),
    })
  }
  const count = [attachable.knowledge_base, attachable.ocr, attachable.local_models].filter(Boolean).length
  return { items, attachable, count, kbInstalled, ocrInstalled }
}

/** 根据探测结果构造 POST /extensions/attach-existing 载荷（空覆盖项不传）。 */
export function buildAttachPayload(result, repoRoot = '') {
  const detected = result?.detected && typeof result.detected === 'object' ? result.detected : {}
  const summary = summarizeDiscovery(result)
  const payload = {
    knowledge_base: !!summary.attachable.knowledge_base,
    ocr: !!summary.attachable.ocr,
    local_models: !!summary.attachable.local_models,
    force: false,
  }
  if (repoRoot) payload.repo_root = String(repoRoot)
  const overrides = {
    ocr_python: detected.ocr?.python,
    embedding_model_dir: detected.local_models?.embedding_model_dir,
    reranker_cache_dir: detected.local_models?.reranker_cache_dir,
    local_model_runtime_python: detected.local_models?.runtime_python,
  }
  for (const [key, value] of Object.entries(overrides)) {
    const text = String(value || '').trim()
    if (text) payload[key] = text
  }
  return payload
}
