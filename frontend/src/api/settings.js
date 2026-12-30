/** 设置、模型列表、目录浏览、技能、MCP、项目记忆、受控执行与技能沙箱。 */

import client from './client.js'

// ---------------- 设置与技能 ----------------

/** 读取运行时配置（API Key 已脱敏） */
export const getSettings = () => client.get('/settings').then((res) => res.data)

/** 保存运行时配置并立即生效 */
export const saveSettings = (updates) =>
  client.put('/settings', { updates }).then((res) => res.data)

/** 拉取当前激活对话供应商支持的模型列表（OpenAI 兼容 GET /models） */
export const listChatModels = () =>
  client.get('/settings/models').then((res) => res.data)

/** 本地模型候选目录（kind=embedding|reranker；列出 local_models 同级目录名） */
export const getModelCandidates = (kind = 'embedding') =>
  client
    .get('/settings/model-candidates', { params: { kind } })
    .then((res) => res.data)

/** 导出运行时设置（默认脱敏；includeKeys=true 需用户二次确认后 POST 明文） */
export const exportSettings = (includeKeys = false) =>
  client.post(
    '/settings/export',
    {
      include_keys: !!includeKeys,
      confirm_plaintext_keys: !!includeKeys,
    },
    { responseType: 'blob' },
  )

/** 导入设置（接受导出文件 JSON：{overrides:{...}} 或直接键值对；只应用可调项） */
export const importSettings = (payload) =>
  client.post('/settings/import', payload || {}).then((res) => res.data)

/** 恢复默认设置：清除设置页保存的覆盖项（keys 可选；默认全部） */
export const resetSettings = (payload = {}) =>
  client.post('/settings/reset', payload || {}).then((res) => res.data)

/** 手动预热本地 BGE / reranker（自检「预热模型」修复项） */
export const warmModels = () =>
  client.post('/models/warm', {}, { timeout: 180000 }).then((res) => res.data)

// ---------------- 供应商增强（预设 / 测试连接 / 按卡片拉模型 / 测速） ----------------

/** 内置供应商预设（cc-switch 式「从预设开始」） */
export const getProviderPresets = () =>
  client.get('/settings/provider-presets').then((res) => res.data)

/** 测试单个供应商配置（支持未保存草稿；恒 200，由返回的 ok 判别成败） */
export const testProvider = (cfg) =>
  client.post('/settings/providers/test', cfg).then((res) => res.data)

/** 按指定供应商配置拉模型列表（每张卡片各拉各的；掩码 Key 需带 id） */
export const listProviderModels = (cfg) =>
  client.post('/settings/providers/models', cfg).then((res) => res.data)

/** 对全部已启用对话供应商并发测延迟（服务端已存配置，Key 不过浏览器） */
export const speedtestProviders = () =>
  client.post('/settings/providers/speedtest', {}).then((res) => res.data)

/** 按当前生效配置试搜一次（检查 Key/代理/SearXNG 地址；恒 200 由 ok 判别） */
export const testWebSearch = (query = 'OpenAI') =>
  client.post('/settings/search/test', { query }).then((res) => res.data)

/** SearXNG 实例可达性与本地 Docker/容器状态（非 searxng 供应商直接返回 not_searxng） */
export const getSearchStatus = () =>
  client.get('/settings/search/status').then((res) => res.data)

/** 启动（必要时按固定模板创建）本地 SearXNG 容器，等实例可达后返回（仅本机可用） */
export const startSearxng = () =>
  client.post('/settings/search/searxng/start', {}).then((res) => res.data)

/** 导出供应商配置（默认不含密钥；includeKeys=true 需用户二次确认后 POST 明文） */
export const exportProviders = (includeKeys = false) =>
  client
    .post('/settings/providers/export', {
      include_keys: !!includeKeys,
      confirm_plaintext_keys: !!includeKeys,
    })
    .then((res) => res.data)

/** 导入供应商配置（同 id 覆盖、空/掩码 Key 保留旧值、新 id 掩码拒绝） */
export const importProviders = (payload) =>
  client.post('/settings/providers/import', payload).then((res) => res.data)

/** 快捷切换激活对话供应商（只清对话缓存，不触发嵌入/重排重载） */
export const switchChatProvider = (providerId) =>
  client.post('/settings/switch-chat-provider', { provider_id: providerId }).then((res) => res.data)

/** 聊天页快捷切换权限模式（manual / auto / readonly / bypass；旧值兼容映射） */
export const switchToolPermissionMode = (mode, options = {}) =>
  client
    .post('/settings/tool-permission-mode', {
      mode,
      ...(options.confirm_bypass ? { confirm_bypass: true } : {}),
    })
    .then((res) => res.data)

/** 撤销「永久记住」写入的命令白名单条目（旧接口，保留兼容） */
export const removeCommandAllowlist = (command) =>
  client
    .post('/settings/command-allowlist/remove', { command })
    .then((res) => res.data)

/** 权限规则管理（设置页「工具与审批 → 高级选项」）：列表 / 增删 / 撤销记住规则 / 最近审计 */
export const listPermissionRules = (conversationId = null) =>
  client
    .get('/settings/permission-rules', {
      params: conversationId ? { conversation_id: conversationId } : {},
    })
    .then((res) => res.data)

export const createPermissionRule = (payload) =>
  client.post('/settings/permission-rules', payload).then((res) => res.data)

export const deletePermissionRule = (ruleId, conversationId = null) =>
  client
    .delete(`/settings/permission-rules/${encodeURIComponent(ruleId)}`, {
      params: conversationId ? { conversation_id: conversationId } : {},
    })
    .then((res) => res.data)

/** 撤销审批卡刚记住的命令规则（按命令+作用域反查，撤销 toast 用） */
export const revokeRememberedCommandRule = (payload) =>
  client
    .post('/settings/permission-rules/revoke-command', payload)
    .then((res) => res.data)

export const importPermissionAllowlist = () =>
  client.post('/settings/permission-rules/import-allowlist').then((res) => res.data)

export const listPermissionAudit = (limit = 50, filters = {}) =>
  client
    .get('/settings/permission-audit', {
      params: {
        limit,
        ...(filters.decision ? { decision: filters.decision } : {}),
        ...(filters.tool ? { tool: filters.tool } : {}),
        ...(filters.policy_source ? { policy_source: filters.policy_source } : {}),
        ...(filters.conversation_id != null && filters.conversation_id !== ''
          ? { conversation_id: filters.conversation_id }
          : {}),
      },
    })
    .then((res) => res.data)

/** MCP 只读工具信任清单（C6 mcp_trust）：查看 / 信任 / 撤销 */
export const listMcpTrust = () => client.get('/mcp/trust').then((res) => res.data)

export const trustMcpServer = (payload) =>
  client.post('/mcp/trust', payload || {}).then((res) => res.data)

export const revokeMcpTrust = (serverId) =>
  client
    .delete('/mcp/trust', { params: { server_id: serverId } })
    .then((res) => res.data)

/** 聊天页快捷切换当前对话供应商的思考开关/强度（low/medium/high/max） */
export const switchChatThinking = (payload) =>
  client.post('/settings/chat-provider-thinking', payload).then((res) => res.data)

/** 列出本机某个路径下的子目录（设置页目录选择器用；仅本机可访问） */
export const browseDirs = (path = '') =>
  client.get('/fs/browse', { params: { path }, timeout: 15000 }).then((res) => res.data)

/** 列出本机可复用的 Agent 技能（include_hidden=true 时同时返回已隐藏项） */
export const listSkills = (includeHidden = false) =>
  client
    .get('/skills', { params: { include_hidden: includeHidden } })
    .then((res) => res.data)

/** 语义检索技能 */
export const searchSkills = (q) =>
  client.get('/skills/search', { params: { q } }).then((res) => res.data)

/** 保存技能偏好：enabled=本助手启用的技能，hidden=从本助手移除的技能 */
export const saveSkillPrefs = (enabled, hidden) =>
  client.put('/skills', { enabled, hidden }).then((res) => res.data)

/** 恢复默认精选手集 */
export const resetSkillPrefs = () =>
  client.post('/skills/reset').then((res) => res.data)

export const shareAgentSkill = (dirName, category = '') =>
  client.post('/skills/agent/share', { dir_name: dirName, category }).then((res) => res.data)
export const unshareAgentSkill = (dirName, category = '') =>
  client.post('/skills/agent/unshare', { dir_name: dirName, category }).then((res) => res.data)
export const deleteAgentSkill = (dirName, category = '') =>
  client
    .delete(`/skills/agent/${encodeURIComponent(dirName)}`, { params: { category } })
    .then((res) => res.data)
export const getAgentSkillContent = (dirName, category = '') =>
  client
    .get('/skills/agent/content', { params: { dir_name: dirName, category } })

// ---------------- 高级功能（P0/P1） ----------------

/** MCP 服务器配置 */
export const listMcpServers = () => client.get('/mcp').then((res) => res.data)
export const saveMcpServers = (servers) =>
  client.put('/mcp', { servers }).then((res) => res.data)
export const testMcpServer = (cfg) =>
  client.post('/mcp/test', cfg).then((res) => res.data)
export const connectMcpServers = (ids) =>
  client.post('/mcp/connect', { ids }).then((res) => res.data)

/** 受控执行工具（设置页测试） */
export const executeTool = (payload) =>
  client.post('/tools/execute', payload).then((res) => res.data)

/** 技能沙箱：预览/执行技能命令 */
export const getSkillCommands = (name) =>
  client.get(`/skills/${encodeURIComponent(name)}/commands`).then((res) => res.data)
export const runSkillCommand = (name, command) =>
  client.post(`/skills/${encodeURIComponent(name)}/run`, { command }).then((res) => res.data)

/** 工具生命周期 Hooks（PreToolUse / PostToolUse 本地脚本，配置存 app_meta） */
export const listHooks = () => client.get('/hooks').then((res) => res.data)
export const saveHooks = (hooks) =>
  client.put('/hooks', { hooks }).then((res) => res.data)

/** 密钥 OS 凭据库（Windows DPAPI / 可选 keyring）：状态、迁移、迁回明文 */
export const getSecretStoreStatus = () =>
  client.get('/settings/secret-store').then((res) => res.data)
export const migrateSecretStore = () =>
  client.post('/settings/secret-store/migrate').then((res) => res.data)
export const revertSecretStore = () =>
  client.post('/settings/secret-store/revert').then((res) => res.data)
