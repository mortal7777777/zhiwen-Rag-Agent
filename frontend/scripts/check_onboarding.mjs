/**
 * 首次上手引导纯逻辑检查（Node，无浏览器/后端）。
 */
import {
  ONBOARDING_KEY,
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
} from '../src/utils/onboarding.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('首次上手引导检查')

const keys = ONBOARDING_PRESETS.map((p) => p.key)
check(
  '内置模板覆盖 DeepSeek / OpenAI / Anthropic / OpenRouter',
  ['deepseek', 'openai', 'anthropic', 'openrouter'].every((k) => keys.includes(k)),
  keys.join(','),
)
check(
  '每个模板都有 base_url（自定义模板除外）与推荐模型',
  ONBOARDING_PRESETS.filter((p) => p.key !== 'custom').every(
    (p) => /^https:\/\//.test(p.base_url) && p.model,
  ),
)
check(
  'Anthropic 模板声明 anthropic 格式',
  findOnboardingPreset('anthropic').api_format === 'anthropic' &&
    findOnboardingPreset('deepseek').api_format === '',
)
check('示例问题 2–3 条', ONBOARDING_SAMPLE_QUESTIONS.length >= 2 && ONBOARDING_SAMPLE_QUESTIONS.length <= 3)

const deepseek = findOnboardingPreset('deepseek')
const built = buildOnboardingProvider(deepseek, { apiKey: 'sk-test', model: 'deepseek-v4-pro' })
check('构造供应商：必填字段齐全', built.type === 'chat' && built.enabled === true && built.api_key === 'sk-test')
check('构造供应商：默认模型进入 models 首位', built.model === 'deepseek-v4-pro' && built.models[0] === 'deepseek-v4-pro')
check('构造供应商：保留模板推荐模型', built.models.includes('deepseek-v4-flash'))
check('构造供应商：不写 api_format（OpenAI 兼容走推断）', !('api_format' in built))
const anthropic = buildOnboardingProvider(findOnboardingPreset('anthropic'), { apiKey: 'sk-ant' })
check(
  '构造供应商：Anthropic 写 api_format',
  anthropic.api_format === 'anthropic' && anthropic.base_url.includes('anthropic.com'),
)

check('校验：缺地址', validateOnboardingDraft({ baseUrl: '', model: 'm', apiKey: 'k' }) !== '')
check('校验：地址协议', validateOnboardingDraft({ baseUrl: 'ftp://x', model: 'm', apiKey: 'k' }) !== '')
check('校验：缺模型', validateOnboardingDraft({ baseUrl: 'https://x', model: '', apiKey: 'k' }) !== '')
check('校验：缺 Key', validateOnboardingDraft({ baseUrl: 'https://x', model: 'm', apiKey: '' }) !== '')
check('校验：完整通过', validateOnboardingDraft({ baseUrl: 'https://x', model: 'm', apiKey: 'k' }) === '')

const existing = [{ id: 'vision1', type: 'vision', name: '视觉' }]
const merged = appendProvider(existing, built)
check(
  '并入供应商列表并设为激活',
  merged.providers.length === 2 &&
    merged.providers[1].id === built.id &&
    merged.active_chat_provider === built.id,
)
check('appendProvider 不修改原数组', existing.length === 1)

const memoryStorage = {
  data: {},
  getItem(key) {
    return this.data[key] ?? null
  },
  setItem(key, value) {
    this.data[key] = String(value)
  },
}
const fresh = loadOnboardingState(memoryStorage)
check('初始状态为未完成', fresh.skipped === false && fresh.step1Done === false && fresh.kb === 'pending')
saveOnboardingState({ ...fresh, step1Done: true, providerName: 'DeepSeek', providerModel: 'm' }, memoryStorage)
check('状态持久化键名', ONBOARDING_KEY in memoryStorage.data)
const reloaded = loadOnboardingState(memoryStorage)
check('状态往返：step1Done 与供应商摘要保留', reloaded.step1Done && reloaded.providerName === 'DeepSeek')

memoryStorage.data[ONBOARDING_KEY] = '{bad json'
check('坏 JSON 回退默认状态', loadOnboardingState(memoryStorage).step1Done === false)
check(
  'sanitize：非法 kb 回退 pending',
  sanitizeOnboardingState({ kb: 'wat' }).kb === 'pending' &&
    sanitizeOnboardingState({ kb: 'done' }).kb === 'done',
)

// 显示条件
check('未加载完成不显示', shouldShowOnboarding(fresh, { loaded: false }) === false)
check('全新用户显示', shouldShowOnboarding(fresh, { loaded: true, hasChatProvider: false, sessionCount: 0 }) === true)
check(
  '已配置供应商不显示',
  shouldShowOnboarding(fresh, { loaded: true, hasChatProvider: true, sessionCount: 0 }) === false,
)
check(
  '已有会话不显示',
  shouldShowOnboarding(fresh, { loaded: true, hasChatProvider: false, sessionCount: 3 }) === false,
)
check(
  '跳过/完成后不显示',
  shouldShowOnboarding({ ...fresh, skipped: true }) === false &&
    shouldShowOnboarding({ ...fresh, completed: true }) === false,
)
check(
  '已开始引导（配好模型）继续显示剩余步骤',
  shouldShowOnboarding({ ...fresh, step1Done: true }, { loaded: true, hasChatProvider: true, sessionCount: 0 }) === true,
)
check(
  '有过会话后引导不再显示（即使配好了模型）',
  shouldShowOnboarding({ ...fresh, step1Done: true }, { loaded: true, hasChatProvider: true, sessionCount: 1 }) === false,
)

const discovery = {
  installed: { knowledge_base: false, ocr: false },
  detected: {
    opensearch: { available: true, mode: 'local', detail: '本机 OpenSearch' },
    ocr: { available: true, mode: 'local', python: 'D:/py/python.exe', detail: 'Worker' },
    local_models: {
      available: true,
      embedding_model_dir: 'D:/models/bge',
      reranker_cache_dir: 'D:/models/rr',
      runtime_python: 'D:/py/python.exe',
      detail: '本地 BGE',
    },
  },
}
const summary = summarizeDiscovery(discovery)
check('探测摘要：三项可接入', summary.count === 3 && summary.items.length === 3)
const attachPayload = buildAttachPayload(discovery)
check(
  '接入载荷：勾选三项并带出探测到的路径',
  attachPayload.knowledge_base === true &&
    attachPayload.ocr === true &&
    attachPayload.local_models === true &&
    attachPayload.ocr_python === 'D:/py/python.exe' &&
    attachPayload.embedding_model_dir === 'D:/models/bge',
)
const installedKb = summarizeDiscovery({
  installed: { knowledge_base: true, ocr: true },
  detected: discovery.detected,
})
check(
  '已安装的知识库/OCR 不再计为可接入（本地模型仍可补挂到已装知识库）',
  installedKb.count === 1 &&
    !installedKb.attachable.knowledge_base &&
    !installedKb.attachable.ocr &&
    installedKb.attachable.local_models === true,
)
const nothing = summarizeDiscovery({ detected: {} })
check('无本机服务时无可接入项', nothing.count === 0 && nothing.items.length === 0)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')
