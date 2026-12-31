/**
 * 设置页「使用默认值」的字段归属：点击后清除这些键在 runtime_overrides 中的覆盖，
 * 让 effective() 回落到内置/env 默认值。
 *
 * 与 settingsDirty.js 的 SETTINGS_TAB_FIELDS 共用共享表单归属；其余页（模型、
 * 联网搜索、知识库模型/解析、成本/保留）在此补齐。
 */
import { SETTINGS_TAB_FIELDS } from './settingsDirty.js'

// 工具与审批（工具/审批/预算子页签共享 toolsForm；MCP/规则/权限规则不在 defaults 内）
export const TOOLS_PAGE_KEYS = [...SETTINGS_TAB_FIELDS.tools]

// 工具与审批 → 联网搜索子页签（useModelSettings 保存的 web_search_* / searxng / API Key）
export const WEBSEARCH_PAGE_KEYS = [
  'web_search_provider',
  'web_search_max_results',
  'web_search_provider_chain',
  'web_search_language',
  'web_search_snippet_budget',
  'web_search_max_per_domain',
  'web_search_domain_rules',
  'searxng_base_url',
  'searxng_engines',
  'tavily_api_key',
  'exa_api_key',
]

// 模型与供应商（对话/视觉供应商、温度、辅助任务模型、GPU 生命周期）
export const MODELS_PAGE_KEYS = [
  'providers',
  'active_chat_provider',
  'active_vision_provider',
  'chat_temperature',
  'agent_title_model',
  'agent_summary_model',
  'agent_suggestion_model',
  'rag_rewrite_model',
  'kb_auto_meta_model',
  'permission_classifier_model',
  'gpu_model_idle_unload_minutes',
]

// 知识库：检索参数 + 嵌入/重排模型 + 文档解析/OCR + AI 元数据
export const KNOWLEDGE_PAGE_KEYS = [
  ...SETTINGS_TAB_FIELDS.knowledge,
  'embedding_provider',
  'embedding_api_base_url',
  'embedding_api_key',
  'embedding_api_model',
  'embedding_models',
  'active_embedding_model',
  'reranker_provider',
  'reranker_api_base_url',
  'reranker_api_key',
  'reranker_api_model',
  'reranker_models',
  'active_reranker_model',
  'pdf_parse_backend',
  'paddle_ocr_device',
  'paddle_ocr_start_mode',
  'paddle_ocr_lazy_start',
  'paddle_ocr_prewarm_on_start',
  'paddle_ocr_idle_timeout_s',
  'paddle_ocr_pages_per_process',
  'paddle_ocr_dpi',
  'paddle_ocr_timeout',
  'paddle_ocr_max_image_ocr',
  'paddle_ocr_confidence_min',
  'paddle_ocr_vlm_fallback',
  'kb_vision_image_answer',
  'kb_vision_max_images',
  'kb_auto_meta_enabled',
  'kb_auto_meta_model',
]

// 认知与学习 / 上下文窗口
export const MEMORY_PAGE_KEYS = [...SETTINGS_TAB_FIELDS.memory]

// 技能（总开关 + 技能参数）
export const SKILLS_PAGE_KEYS = [
  'skills_enabled',
  ...SETTINGS_TAB_FIELDS.skills,
]

// 系统与维护
export const COST_PAGE_KEYS = [
  'cost_budget_monthly_cny',
  'cost_warn_ratio',
  'cost_guard_action',
]
export const RETENTION_PAGE_KEYS = [
  'retention_traces_days',
  'retention_ocr_cache_days',
  'retention_agent_runs_days',
  'retention_conversations_days',
]

// 扩展 → 下载源与签名 dialog
export const EXTENSIONS_SOURCE_KEYS = [
  'extension_catalog_url',
  'extension_catalog_public_key',
  'provisioning_opensearch_url',
  'provisioning_python_url',
  'provisioning_pip_index_url',
  'provisioning_paddle_index_url',
  'provisioning_torch_index_url',
  'provisioning_model_sources',
  'provisioning_hf_endpoint',
  'provisioning_modelscope_endpoint',
  'provisioning_paddle_model_source',
]

export const ALL_RESET_PAGE_KEYS = [
  ...TOOLS_PAGE_KEYS,
  ...WEBSEARCH_PAGE_KEYS,
  ...MODELS_PAGE_KEYS,
  ...KNOWLEDGE_PAGE_KEYS,
  ...MEMORY_PAGE_KEYS,
  ...SKILLS_PAGE_KEYS,
  ...COST_PAGE_KEYS,
  ...RETENTION_PAGE_KEYS,
  ...EXTENSIONS_SOURCE_KEYS,
  // 外观/桌面端/技能库不在 runtime_overrides，不列入
]
