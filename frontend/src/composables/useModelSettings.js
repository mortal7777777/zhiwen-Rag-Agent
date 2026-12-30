/**
 * 设置页 · 模型与供应商域（从 App.vue 抽出，2026-10-09 设置页拆分）。
 *
 * 覆盖：供应商列表与 CRUD、活跃供应商选择、温度/联网搜索/嵌入重排提供方式。
 * App.vue 创建唯一实例 provide('settingsModel')，模型面板与检索面板经 inject 读写；
 * `reload` 为注入的完整刷新回调（保存后与服务端归一化对齐）。
 */
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import {
  exportProviders,
  getIndexHealth,
  getModelCandidates,
  getProviderPresets,
  getSearchStatus,
  importProviders,
  rebuildIndex,
  saveSettings,
  startSearxng,
} from '../api'
import { headersToText, modelWindowsToText, parseHeadersText, providerToPayload } from './providerPayload'
import { useProviderModels } from './useProviderModels'

export function useModelSettings(reload) {
  const settingsModel = ref(null)
  const providers = ref([])

  const activeChatId = ref('')
  const activeVisionId = ref('')
  const temperature = ref(0.6)
  const webProvider = ref('duckduckgo')
  const tavilyKey = ref('')
  const tavilyMasked = ref('')
  const exaKey = ref('')
  const exaMasked = ref('')
  const webMaxResults = ref(6)
  const webProviderChain = ref('exa,searxng,duckduckgo')
  const webLanguage = ref('auto')
  const webSnippetBudget = ref(2200)
  const webMaxPerDomain = ref(2)
  const webDomainRules = ref('')
  const searxngBaseUrl = ref('http://127.0.0.1:8888')
  const searxngEngines = ref('')
  const modelSaving = ref(false)

  // SearXNG 实例/容器状态（2026-12）：保存检索设置后按「已保存配置」检测一次，
  // 不可达时由面板给出「启动 / 稍后 / 改用 DuckDuckGo」。
  const searchStatus = ref(null)
  const searchStatusLoading = ref(false)
  const searxngStarting = ref(false)

  // 嵌入 / 重排序模型提供方式（local=本地 BGE / api=OpenAI 兼容接口）
  const embeddingProvider = ref('local')
  const embeddingApi = ref({ base_url: '', api_key: '', model: '' })
  const rerankerProvider = ref('local')
  const rerankerApi = ref({ base_url: '', api_key: '', model: '' })

  // 多模型多索引（2026-12）：条目列表 + 当前激活 + 切换/构建状态。
  // explicit=false 表示列表来自旧键合成的隐式 legacy 条目，保存时不回传列表。
  const embeddingModels = ref([])
  const activeEmbeddingModel = ref('')
  const embeddingModelsExplicit = ref(false)
  const rerankerModels = ref([])
  const activeRerankerModel = ref('')
  const rerankerModelsExplicit = ref(false)
  const embeddingSwitch = ref(null) // 保存响应：{status:'switched'|'needs_build', model_id, name, serving_model_id}
  const indexBuild = ref(null) // 后台构建进度：{running, phase, files_done, files_total, model_id, error}
  const modelEntryDialogVisible = ref(false)
  const modelEntryDialogKind = ref('embedding')
  const modelEntryEditId = ref('')
  const modelEntryForm = ref({
    id: '',
    name: '',
    provider: 'local',
    model_dir: '',
    base_url: '',
    model: '',
    api_key: '',
  })
  const modelEntryCandidates = ref([])

  // 文档解析与 GPU 模型生命周期（2026-11-18）
  const pdfParseBackend = ref('auto')
  const paddleDevice = ref('cpu')
  const paddleStartMode = ref('on_demand')
  const paddleIdleSeconds = ref(600)
  const paddlePagesPerProcess = ref(300)
  const paddleDpi = ref(200)
  const paddleTimeout = ref(120)
  const paddleMaxImageOcr = ref(6)
  const paddleConfidenceMin = ref(0.8)
  const vlmFallback = ref(false)
  const kbVisionEnabled = ref(true)
  const kbVisionMaxImages = ref(3)
  // 文档 AI 元数据（简介/标签/分类）：空模型 = 主对话模型
  const kbAutoMetaEnabled = ref(true)
  const kbAutoMetaModel = ref('')
  // 辅助任务模型（2026-12-21）：空 = 跟随当前主对话供应商默认模型
  const agentTitleModel = ref('')
  const agentSummaryModel = ref('')
  const agentSuggestionModel = ref('')
  const ragRewriteModel = ref('')
  const permissionClassifierModel = ref('')
  const gpuIdleEnabled = ref(true)
  const gpuIdleMinutes = ref(30)

  const providerDialogVisible = ref(false)
  const providerDialogType = ref('chat')
  const providerSaving = ref(false)
  const providerForm = ref({
    name: '',
    base_url: '',
    model: '',
    modelsText: '',
    apiKey: '',
    thinkingEnabled: true,
    thinkingEffort: 'high',
    supportsVision: false,
    visionModelsText: '',
    presetKey: '',
    apiFormat: '',
    maxTokens: null,
    temperature: null,
    headersText: '',
  })
  const presets = ref([])
  const speedtesting = ref(false)

  const chatProviders = computed(() => providers.value.filter((p) => p.type === 'chat'))
  const visionProviders = computed(() => providers.value.filter((p) => p.type === 'vision'))
  // 对话模型候选（AI 元数据生成模型下拉；空 = 主对话模型）
  const chatModelOptions = computed(() => {
    const ids = new Set()
    for (const provider of chatProviders.value) {
      for (const model of provider.models || []) {
        if (model) ids.add(String(model))
      }
      if (provider.model) ids.add(String(provider.model))
    }
    return [...ids]
  })
  // 当前主对话供应商可用模型（任务模型下拉；只列该供应商模型，避免选到不存在的模型）
  const activeChatProviderForModels = computed(
    () =>
      chatProviders.value.find((p) => p.id === activeChatId.value && p.enabled !== false) ||
      chatProviders.value.find((p) => p.enabled !== false),
  )
  const activeChatModelOptions = computed(() => {
    const provider = activeChatProviderForModels.value
    if (!provider) return []
    const values = new Set()
    for (const model of [provider.model, ...(provider.models || [])]) {
      const text = String(model || '').trim()
      if (text) values.add(text)
    }
    return [...values]
  })

  // 模型探测 / 模型管理对话框（独立 composable，状态与函数整体注入到返回对象）
  const providerModels = useProviderModels({
    providers,
    providerForm,
    providerSaving,
    speedtesting,
  })

  /** 把后端快照映射进模型域（原先内联在 loadSettings 里）。 */
  function applySnapshot(snapshot) {
    settingsModel.value = snapshot
      const raw = settingsModel.value.providers || []
      providers.value = raw.map((p) => ({
        ...p,
        api_format: p.api_format || '',
        temperature: p.temperature ?? null,
        max_tokens: p.max_tokens ?? null,
        _keyInput: '',
        _modelsText: (p.models || []).join(', '),
        _visionModelsText: (p.vision_models || []).join(', '),
        _modelWindowsText: modelWindowsToText(p.model_context_windows),
        context_window: p.context_window || 0,
        supports_vision: p.supports_vision === true,
        _headersText: headersToText(p.headers),
        _testing: false,
        _testResult: null,
        _speedResult: null,
        _expanded: false,
        thinking_enabled: p.thinking_enabled !== false,
        thinking_effort: p.thinking_effort || 'high',
      }))
      activeChatId.value =
        settingsModel.value.active_chat_provider || chatProviders.value[0]?.id || ''
      activeVisionId.value =
        settingsModel.value.active_vision_provider || visionProviders.value[0]?.id || ''
      temperature.value = settingsModel.value.editable.chat_temperature ?? 0.6
      webProvider.value = settingsModel.value.editable.web_search_provider || 'duckduckgo'
      webMaxResults.value = settingsModel.value.editable.web_search_max_results || 6
      webProviderChain.value =
        settingsModel.value.editable.web_search_provider_chain ?? 'exa,searxng,duckduckgo'
      webLanguage.value = settingsModel.value.editable.web_search_language || 'auto'
      webSnippetBudget.value = Number(
        settingsModel.value.editable.web_search_snippet_budget ?? 2200,
      )
      webMaxPerDomain.value = Number(
        settingsModel.value.editable.web_search_max_per_domain ?? 2,
      )
      webDomainRules.value = settingsModel.value.editable.web_search_domain_rules || ''
      tavilyMasked.value = settingsModel.value.editable.tavily_api_key || ''
      tavilyKey.value = ''
      exaMasked.value = settingsModel.value.editable.exa_api_key || ''
      exaKey.value = ''
      searxngBaseUrl.value =
        settingsModel.value.editable.searxng_base_url || 'http://127.0.0.1:8888'
      searxngEngines.value = settingsModel.value.editable.searxng_engines || ''
      searchStatus.value = null // 配置重载后旧状态失效，保存/打开面板时再探测
      if (webProvider.value === 'searxng') refreshSearchStatus()
      const editable = settingsModel.value.editable || {}
      // 嵌入 / 重排序模型提供方式
      embeddingProvider.value = editable.embedding_provider || 'local'
      embeddingApi.value = {
        base_url: editable.embedding_api_base_url || '',
        api_key: '',
        model: editable.embedding_api_model || '',
        _masked: editable.embedding_api_key || '',
      }
      rerankerProvider.value = editable.reranker_provider || 'local'
      rerankerApi.value = {
        base_url: editable.reranker_api_base_url || '',
        api_key: '',
        model: editable.reranker_api_model || '',
        _masked: editable.reranker_api_key || '',
      }
      // 多模型：条目列表与激活项（api_key 已脱敏，**** 前缀 = 未修改）
      embeddingModels.value = (settingsModel.value.embedding_models || []).map(
        normalizeModelEntry,
      )
      activeEmbeddingModel.value =
        settingsModel.value.active_embedding_model || embeddingModels.value[0]?.id || ''
      embeddingModelsExplicit.value = settingsModel.value.embedding_models_explicit === true
      rerankerModels.value = (settingsModel.value.reranker_models || []).map(
        normalizeModelEntry,
      )
      activeRerankerModel.value =
        settingsModel.value.active_reranker_model || rerankerModels.value[0]?.id || ''
      rerankerModelsExplicit.value = settingsModel.value.reranker_models_explicit === true
      embeddingSwitch.value = null
      // 解析与 GPU 模型生命周期
      pdfParseBackend.value = editable.pdf_parse_backend || 'auto'
      paddleDevice.value = editable.paddle_ocr_device === 'gpu' ? 'gpu' : 'cpu'
      // OCR 启动方式：新键优先；默认值/缺省时兼容旧版两个开关（与后端 resolve_ocr_start_mode 同口径）
      const rawOcrMode = String(editable.paddle_ocr_start_mode || '').trim()
      if (rawOcrMode === 'background' || rawOcrMode === 'always_on' || rawOcrMode === 'manual') {
        paddleStartMode.value = rawOcrMode
      } else if (editable.paddle_ocr_prewarm_on_start === true) {
        paddleStartMode.value = 'background'
      } else if (editable.paddle_ocr_lazy_start === false) {
        paddleStartMode.value = 'manual'
      } else {
        paddleStartMode.value = 'on_demand'
      }
      paddleIdleSeconds.value = Number(editable.paddle_ocr_idle_timeout_s ?? 600)
      paddlePagesPerProcess.value = Number(
        editable.paddle_ocr_pages_per_process ?? 300,
      )
      paddleDpi.value = Number(editable.paddle_ocr_dpi ?? 200)
      paddleTimeout.value = Number(editable.paddle_ocr_timeout ?? 120)
      paddleMaxImageOcr.value = Number(editable.paddle_ocr_max_image_ocr ?? 6)
      paddleConfidenceMin.value = Number(editable.paddle_ocr_confidence_min ?? 0.8)
      vlmFallback.value = editable.paddle_ocr_vlm_fallback === true
      kbVisionEnabled.value = editable.kb_vision_image_answer !== false
      kbVisionMaxImages.value = Number(editable.kb_vision_max_images ?? 3)
      kbAutoMetaEnabled.value = editable.kb_auto_meta_enabled !== false
      kbAutoMetaModel.value = editable.kb_auto_meta_model || ''
      agentTitleModel.value = editable.agent_title_model || ''
      agentSummaryModel.value = editable.agent_summary_model || ''
      agentSuggestionModel.value = editable.agent_suggestion_model || ''
      ragRewriteModel.value = editable.rag_rewrite_model || ''
      permissionClassifierModel.value = editable.permission_classifier_model || ''
      const idleMinutes = Number(editable.gpu_model_idle_unload_minutes ?? 30)
      gpuIdleEnabled.value = idleMinutes > 0
      gpuIdleMinutes.value = idleMinutes > 0 ? idleMinutes : 30
  }

  function openProviderDialog(type) {
    providerDialogType.value = type
    providerForm.value = {
      name: '',
      base_url: type === 'vision' ? 'https://token.sensenova.cn/v1' : '',
      model: '',
      modelsText: '',
      apiKey: '',
      thinkingEnabled: true,
      thinkingEffort: 'high',
      supportsVision: false,
      visionModelsText: '',
      contextWindow: 0,
      modelWindowsText: '',
      presetKey: '',
      apiFormat: '',
      maxTokens: null,
      temperature: null,
      headersText: '',
    }
    providerDialogVisible.value = true
    ensurePresets()
  }

  /** 预设表懒加载（首次打开对话框时拉一次；失败静默，不影响手填） */
  async function ensurePresets() {
    if (presets.value.length) return
    try {
      const res = await getProviderPresets()
      presets.value = res.presets || []
    } catch {
      /* 预设只是便捷入口，失败不打扰用户 */
    }
  }

  /** 应用预设：填充表单（名称/base_url/格式/推荐模型/思考开关），Key 仍需手填 */
  function applyPreset(key) {
    const preset = presets.value.find((x) => x.key === key)
    if (!preset) return
    const form = providerForm.value
    form.presetKey = key
    form.name = preset.name
    form.base_url = preset.base_url
    form.apiFormat = preset.api_format || ''
    form.modelsText = (preset.models || []).join(', ')
    form.model = (preset.models || [])[0] || ''
    form.thinkingEnabled = preset.thinking_enabled !== false
    form.thinkingEffort = 'high'
  }

  async function confirmAddProvider() {
    const form = providerForm.value
    if (!form.name.trim() || !form.base_url.trim() || !form.model.trim()) {
      ElMessage.warning('名称、接口地址和默认模型不能为空')
      return
    }
    providerSaving.value = true
    try {
      const models = form.modelsText
        ? form.modelsText.split(/[,，]/).map((m) => m.trim()).filter(Boolean)
        : [form.model.trim()]
      if (!models.includes(form.model.trim())) models.unshift(form.model.trim())
      const isChat = providerDialogType.value === 'chat'
      const headers = parseHeadersText(form.headersText)
      providers.value.push({
        id: `p_${Date.now()}`,
        name: form.name.trim(),
        type: providerDialogType.value,
        base_url: form.base_url.trim(),
        api_key: form.apiKey.trim() || '',
        model: form.model.trim(),
        models,
        enabled: true,
        note: '',
        ...(isChat && form.apiFormat ? { api_format: form.apiFormat } : {}),
        ...(isChat && form.temperature !== null && form.temperature !== ''
          ? { temperature: Number(form.temperature) }
          : {}),
        ...(isChat && form.maxTokens ? { max_tokens: Number(form.maxTokens) } : {}),
        ...(isChat && Object.keys(headers).length ? { headers } : {}),
        supports_vision: isChat ? !!form.supportsVision : false,
        vision_models: isChat
          ? String(form.visionModelsText || '')
              .split(/[,，]/)
              .map((m) => m.trim())
              .filter(Boolean)
          : [],
        ...(isChat && Number(form.contextWindow) > 0
          ? { context_window: Number(form.contextWindow) }
          : {}),
        _keyInput: '',
        _modelsText: models.join(', '),
        _visionModelsText: isChat ? (form.visionModelsText || '') : '',
        _modelWindowsText: isChat ? (form.modelWindowsText || '') : '',
        _headersText: isChat ? form.headersText : '',
        _testing: false,
        _testResult: null,
        _speedResult: null,
        _expanded: true, // 新加供应商立即展开，方便继续补配置
        thinking_enabled: !isChat || form.thinkingEnabled,
        thinking_effort: isChat ? form.thinkingEffort : 'high',
      })
      const added = providers.value[providers.value.length - 1]
      if (providerDialogType.value === 'chat') activeChatId.value = added.id
      if (providerDialogType.value === 'vision') activeVisionId.value = added.id
      providerDialogVisible.value = false
      await saveModelSettings(true)
      ElMessage.success('供应商已添加')
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '添加失败')
    } finally {
      providerSaving.value = false
    }
  }

  // ---------------- 导入 / 导出 ----------------

  const ioBusy = ref(false)

  async function exportProvidersToFile(includeKeys = false) {
    if (includeKeys) {
      try {
        await ElMessageBox.confirm(
          '导出文件将包含明文 API Key，请只保存在本机可信位置。继续？',
          '导出（含密钥）',
          { type: 'warning', confirmButtonText: '导出', cancelButtonText: '取消' },
        )
      } catch {
        return
      }
    }
    ioBusy.value = true
    try {
      const data = await exportProviders(includeKeys)
      const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '')
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `zhiwen-providers-${stamp}.json`
      link.click()
      URL.revokeObjectURL(url)
      ElMessage.success(`已导出 ${data.providers?.length ?? 0} 个供应商配置`)
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '导出失败')
    } finally {
      ioBusy.value = false
    }
  }

  async function importProvidersFromFile(file) {
    if (!file) return
    let payload
    try {
      payload = JSON.parse(await file.text())
    } catch {
      ElMessage.error('文件不是有效的 JSON')
      return
    }
    const count = Array.isArray(payload?.providers) ? payload.providers.length : 0
    if (!count) {
      ElMessage.warning('文件中没有供应商数据')
      return
    }
    try {
      await ElMessageBox.confirm(
        `将从文件合并导入 ${count} 个供应商（同 id 覆盖；空 Key 保留旧值）。继续？`,
        '导入供应商',
        { type: 'warning', confirmButtonText: '导入', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
    ioBusy.value = true
    try {
      const res = await importProviders(payload)
      if (!res.ok) {
        ElMessage.error(res.error || '导入失败')
        return
      }
      const skipped = (res.skipped || []).length
      ElMessage.success(
        `导入完成：新增 ${res.imported}、更新 ${res.updated}${skipped ? `、跳过 ${skipped}` : ''}（已即时生效）`,
      )
      await reload()
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '导入失败')
    } finally {
      ioBusy.value = false
    }
  }

  function onProviderEnabledChange(p) {
    if (!p.enabled) {
      if (p.type === 'chat' && activeChatId.value === p.id) {
        activeChatId.value = chatProviders.value.find((x) => x.id !== p.id && x.enabled)?.id || ''
      }
      if (p.type === 'vision' && activeVisionId.value === p.id) {
        activeVisionId.value = visionProviders.value.find((x) => x.id !== p.id && x.enabled)?.id || ''
      }
    }
  }

  async function removeProvider(p) {
    try {
      await ElMessageBox.confirm(
        `确定删除供应商「${p.name}」吗？`,
        '提示',
        { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
    providers.value = providers.value.filter((x) => x.id !== p.id)
    if (activeChatId.value === p.id) activeChatId.value = chatProviders.value[0]?.id || ''
    if (activeVisionId.value === p.id) activeVisionId.value = visionProviders.value[0]?.id || ''
    await saveModelSettings(true)
    ElMessage.success('供应商已删除')
  }

  // ---------------- 多模型（嵌入 / 重排） ----------------

  function normalizeModelEntry(entry) {
    return {
      id: String(entry?.id || `m_${Date.now()}`),
      name: entry?.name || entry?.id || '',
      provider: entry?.provider === 'api' ? 'api' : 'local',
      model_dir: entry?.model_dir || '',
      base_url: entry?.base_url || '',
      model: entry?.model || '',
      // GET 已脱敏：**** 前缀原样回传 = 后端保持旧 Key
      api_key: entry?.api_key || '',
    }
  }

  function modelEntryPayload(entry) {
    return {
      id: entry.id,
      name: entry.name,
      provider: entry.provider,
      model_dir: entry.model_dir,
      base_url: entry.base_url,
      model: entry.model,
      api_key: entry.api_key,
    }
  }

  async function openModelEntryDialog(kind, entry = null) {
    modelEntryDialogKind.value = kind
    modelEntryEditId.value = entry?.id || ''
    modelEntryForm.value = entry
      ? { ...normalizeModelEntry(entry) }
      : {
          id: '',
          name: '',
          provider: 'local',
          model_dir: '',
          base_url: '',
          model: '',
          api_key: '',
        }
    modelEntryDialogVisible.value = true
    try {
      const data = await getModelCandidates(kind)
      modelEntryCandidates.value = data.candidates || []
    } catch {
      modelEntryCandidates.value = [] // 候选只是便捷入口，失败可手填
    }
  }

  async function submitModelEntry() {
    const form = modelEntryForm.value
    const kind = modelEntryDialogKind.value
    if (!form.name.trim()) {
      ElMessage.warning('请填写模型名称')
      return
    }
    if (form.provider === 'api' && (!form.base_url.trim() || !form.model.trim())) {
      ElMessage.warning('API 模式需要填写接口地址与模型名')
      return
    }
    if (form.provider === 'local' && !form.model_dir.trim()) {
      ElMessage.warning('本地模式需要填写模型目录（local_models 下的目录名或绝对路径）')
      return
    }
    const fields = {
      name: form.name.trim(),
      provider: form.provider,
      model_dir: form.model_dir.trim(),
      base_url: form.base_url.trim(),
      model: form.model.trim(),
      api_key: form.api_key.trim(),
    }
    const list = kind === 'embedding' ? embeddingModels : rerankerModels
    const existing = list.value.find((m) => m.id === modelEntryEditId.value)
    if (existing) {
      Object.assign(existing, fields)
    } else {
      const entry = {
        id: `${kind === 'embedding' ? 'emb' : 'rrk'}_${Date.now()}`,
        ...fields,
      }
      list.value.push(entry)
      if (kind === 'embedding' && !activeEmbeddingModel.value) {
        activeEmbeddingModel.value = entry.id
      }
      if (kind === 'reranker' && !activeRerankerModel.value) {
        activeRerankerModel.value = entry.id
      }
    }
    if (kind === 'embedding') embeddingModelsExplicit.value = true
    else rerankerModelsExplicit.value = true
    modelEntryDialogVisible.value = false
    await saveModelSettings(true)
    ElMessage.success('模型已保存')
  }

  async function removeModel(kind, entry) {
    try {
      await ElMessageBox.confirm(
        kind === 'embedding'
          ? `确定删除模型「${entry.name}」吗？它的索引数据不会删除，重新添加同一模型可直接复用。`
          : `确定删除重排模型「${entry.name}」吗？`,
        '提示',
        { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
    if (kind === 'embedding') {
      embeddingModels.value = embeddingModels.value.filter((m) => m.id !== entry.id)
      embeddingModelsExplicit.value = true
      if (activeEmbeddingModel.value === entry.id) {
        activeEmbeddingModel.value = embeddingModels.value[0]?.id || ''
      }
    } else {
      rerankerModels.value = rerankerModels.value.filter((m) => m.id !== entry.id)
      rerankerModelsExplicit.value = true
      if (activeRerankerModel.value === entry.id) {
        activeRerankerModel.value = rerankerModels.value[0]?.id || ''
      }
    }
    await saveModelSettings(true)
    ElMessage.success('模型已删除')
  }

  let indexBuildTimer = null

  /** 为当前激活的嵌入模型构建索引；进度轮询 /api/index/health 的 rebuild 字段。 */
  async function buildActiveEmbeddingIndex() {
    const target =
      embeddingSwitch.value?.model_id || activeEmbeddingModel.value || ''
    try {
      const res = await rebuildIndex(target)
      if (res.started === false) {
        ElMessage.warning(
          res.reason === 'already_running' ? '已有索引任务在运行' : '索引繁忙，请稍后重试',
        )
        return
      }
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '启动索引构建失败')
      return
    }
    indexBuild.value = {
      running: true,
      phase: 'queued',
      files_done: 0,
      files_total: 0,
      model_id: target,
      error: '',
    }
    if (indexBuildTimer) return
    const startedAt = Date.now()
    indexBuildTimer = setInterval(async () => {
      let health
      try {
        health = await getIndexHealth()
      } catch {
        return // 网络抖动不打断轮询
      }
      const rb = health?.rebuild || {}
      indexBuild.value = {
        running: !!rb.running,
        phase: rb.progress?.phase || '',
        files_done: rb.progress?.files_done || 0,
        files_total: rb.progress?.files_total || 0,
        model_id: rb.model_id || target,
        error: rb.error || '',
      }
      if (!rb.running) {
        clearInterval(indexBuildTimer)
        indexBuildTimer = null
        if (rb.error) {
          ElMessage.error(`索引构建失败：${rb.error}`)
        } else {
          ElMessage.success('索引构建完成，新模型已切换生效')
          await reload()
        }
        return
      }
      if (Date.now() - startedAt > 60 * 60 * 1000) {
        clearInterval(indexBuildTimer)
        indexBuildTimer = null
        ElMessage.info('索引仍在后台构建，可稍后在知识库页查看进度')
      }
    }, 2500)
  }

  async function saveModelSettings(silent = false) {
    modelSaving.value = true
    try {
      const updates = {
        // 映射规则集中在 providerPayload.js（有 check_provider_payload.mjs 守门）
        providers: providers.value.map((p) => providerToPayload(p)),
        active_chat_provider: activeChatId.value,
        active_vision_provider: activeVisionId.value,
        chat_temperature: temperature.value,
        web_search_provider: webProvider.value,
        web_search_max_results: webMaxResults.value,
        web_search_provider_chain: webProviderChain.value.trim(),
        web_search_language: webLanguage.value,
        web_search_snippet_budget: Number(webSnippetBudget.value) || 2200,
        web_search_max_per_domain: Number(webMaxPerDomain.value) || 2,
        web_search_domain_rules: webDomainRules.value.trim(),
        searxng_base_url: searxngBaseUrl.value.trim(),
        searxng_engines: searxngEngines.value.trim(),
        // 嵌入 / 重排序模型提供方式
        embedding_provider: embeddingProvider.value,
        embedding_api_base_url: embeddingApi.value.base_url.trim(),
        embedding_api_model: embeddingApi.value.model.trim(),
        reranker_provider: rerankerProvider.value,
        reranker_api_base_url: rerankerApi.value.base_url.trim(),
        reranker_api_model: rerankerApi.value.model.trim(),
        // 文档解析与 GPU 模型生命周期
        pdf_parse_backend: pdfParseBackend.value,
        paddle_ocr_device: paddleDevice.value,
        paddle_ocr_start_mode: paddleStartMode.value,
        paddle_ocr_lazy_start: paddleStartMode.value !== 'manual',
        paddle_ocr_prewarm_on_start: ['background', 'always_on'].includes(
          paddleStartMode.value,
        ),
        paddle_ocr_idle_timeout_s: Number(paddleIdleSeconds.value) || 0,
        paddle_ocr_pages_per_process:
          Number(paddlePagesPerProcess.value) || 0,
        paddle_ocr_dpi: Math.round(Number(paddleDpi.value) || 200),
        paddle_ocr_timeout: Math.round(Number(paddleTimeout.value) || 120),
        paddle_ocr_max_image_ocr: Math.max(0, Math.round(Number(paddleMaxImageOcr.value) || 0)),
        paddle_ocr_confidence_min: Number(paddleConfidenceMin.value ?? 0.8),
        paddle_ocr_vlm_fallback: vlmFallback.value,
        kb_vision_image_answer: kbVisionEnabled.value,
        kb_vision_max_images: Number(kbVisionMaxImages.value) || 3,
        kb_auto_meta_enabled: kbAutoMetaEnabled.value,
        kb_auto_meta_model: kbAutoMetaModel.value.trim(),
        agent_title_model: agentTitleModel.value.trim(),
        agent_summary_model: agentSummaryModel.value.trim(),
        agent_suggestion_model: agentSuggestionModel.value.trim(),
        rag_rewrite_model: ragRewriteModel.value.trim(),
        permission_classifier_model: permissionClassifierModel.value.trim(),
        gpu_model_idle_unload_minutes: gpuIdleEnabled.value
          ? Math.max(1, Number(gpuIdleMinutes.value) || 30)
          : 0,
      }
      if (tavilyKey.value.trim()) updates.tavily_api_key = tavilyKey.value.trim()
      if (exaKey.value.trim()) updates.exa_api_key = exaKey.value.trim()
      if (embeddingApi.value.api_key.trim())
        updates.embedding_api_key = embeddingApi.value.api_key.trim()
      if (rerankerApi.value.api_key.trim())
        updates.reranker_api_key = rerankerApi.value.api_key.trim()
      // 多模型：仅在用户显式管理列表后回传（隐式 legacy 条目不固化）
      if (embeddingModelsExplicit.value) {
        updates.embedding_models = embeddingModels.value.map(modelEntryPayload)
        updates.active_embedding_model = activeEmbeddingModel.value
      }
      if (rerankerModelsExplicit.value) {
        updates.reranker_models = rerankerModels.value.map(modelEntryPayload)
        updates.active_reranker_model = activeRerankerModel.value
      }
      const res = await saveSettings(updates)
      await reload()
      // 切换结果在 reload 之后写回（applySnapshot 会重置该状态）
      const switchInfo = res?.embedding_switch || null
      if (switchInfo) {
        embeddingSwitch.value = switchInfo
        if (switchInfo.status === 'needs_build' && !silent) {
          ElMessage.warning('新模型的索引尚未构建：旧索引继续服务，请点击「构建索引」')
        }
      }
      if (!silent) ElMessage.success('设置已保存并生效')
      return res
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '保存设置失败')
    } finally {
      modelSaving.value = false
    }
  }

  /** 按已保存配置探测 SearXNG 实例与容器状态（面板状态行 / 保存后调用） */
  async function refreshSearchStatus() {
    if (webProvider.value !== 'searxng') {
      searchStatus.value = null
      return null
    }
    searchStatusLoading.value = true
    try {
      searchStatus.value = await getSearchStatus()
    } catch {
      searchStatus.value = null // 状态行只是辅助信息，失败不打扰
    } finally {
      searchStatusLoading.value = false
    }
    return searchStatus.value
  }

  /** 一键启动（必要时按固定模板创建）本地 SearXNG 容器；结果写回 searchStatus */
  async function startSearxngContainer() {
    searxngStarting.value = true
    try {
      const res = await startSearxng()
      searchStatus.value = res
      if (res?.ok) ElMessage.success('SearXNG 已启动')
      else ElMessage.error(res?.hint || res?.error || 'SearXNG 启动失败')
      return res
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || 'SearXNG 启动失败')
      return null
    } finally {
      searxngStarting.value = false
    }
  }

  return {
    ...providerModels,
    settingsModel,
    providers,
    activeChatId,
    activeVisionId,
    temperature,
    webProvider,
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
    searxngBaseUrl,
    searxngEngines,
    modelSaving,
    searchStatus,
    searchStatusLoading,
    searxngStarting,
    refreshSearchStatus,
    startSearxngContainer,
    embeddingProvider,
    embeddingApi,
    rerankerProvider,
    rerankerApi,
    embeddingModels,
    activeEmbeddingModel,
    embeddingModelsExplicit,
    rerankerModels,
    activeRerankerModel,
    rerankerModelsExplicit,
    embeddingSwitch,
    indexBuild,
    modelEntryDialogVisible,
    modelEntryDialogKind,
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
    agentTitleModel,
    agentSummaryModel,
    agentSuggestionModel,
    ragRewriteModel,
    permissionClassifierModel,
    chatModelOptions,
    activeChatModelOptions,
    activeChatProviderForModels,
    gpuIdleEnabled,
    gpuIdleMinutes,
    providerDialogVisible,
    providerDialogType,
    providerSaving,
    providerForm,
    presets,
    speedtesting,
    ioBusy,
    exportProvidersToFile,
    importProvidersFromFile,
    chatProviders,
    visionProviders,
    applySnapshot,
    openProviderDialog,
    applyPreset,
    confirmAddProvider,
    onProviderEnabledChange,
    removeProvider,
    saveModelSettings,
  }
}
