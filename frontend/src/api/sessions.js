/** 会话、提示词模板。 */

import client from './client.js'

// ---------------- 会话（MySQL 记忆） ----------------

/** 会话列表（最近更新在前；默认不含已归档） */
export const listConversations = () =>
  client.get('/conversations').then((res) => res.data)

/** 已归档会话列表（软隐藏可恢复；按更新时间倒序） */
export const listArchivedConversations = () =>
  client.get('/conversations', { params: { archived: 1 } }).then((res) => res.data)

/** 批量会话操作：action = archive | unarchive | delete（运行中的会话删除会被跳过） */
export const batchConversations = (ids, action) =>
  client
    .post('/conversations/batch', { ids, action })
    .then((res) => res.data)

/** 回答质量反馈：rating = 1 👍 / -1 👎 / 0 撤销；reason 可选 */
export const setMessageFeedback = (messageId, payload) =>
  client
    .put(`/messages/${messageId}/feedback`, payload)
    .then((res) => res.data)

/** 会话搜索：标题 / 工作区 / 消息正文（返回命中片段与命中数） */
export const searchConversations = (q, limit = 20) =>
  client.get('/conversations/search', { params: { q, limit } }).then((res) => res.data)

/** 新建会话 */
export const createConversation = (payload = {}) =>
  client
    .post(
      '/conversations',
      typeof payload === 'string' ? { title: payload } : payload,
    )
    .then((res) => res.data)

/** 更新会话：重命名 / 绑定模板 / 置顶 / 工作区（project_dir；"" 清除） */
export const updateConversation = (id, payload) =>
  client.patch(`/conversations/${id}`, payload).then((res) => res.data)

/** 更新会话：重命名 / 绑定模板 */
export const renameConversation = (id, payload) =>
  client
    .patch(
      `/conversations/${id}`,
      typeof payload === 'string' ? { title: payload } : payload,
    )
    .then((res) => res.data)

/** 置顶 / 取消置顶（置顶组排列表最前，组内仍按更新时间） */
export const pinConversation = (id, pinned) =>
  client.patch(`/conversations/${id}`, { pinned }).then((res) => res.data)

/** 删除会话 */
export const deleteConversation = (id) =>
  client.delete(`/conversations/${id}`).then((res) => res.data)

/** 加载某个会话的历史消息 */
export const getConversationMessages = (id) =>
  client.get(`/conversations/${id}/messages`).then((res) => res.data)

/** 已知工作区列表（含用户设置的正式名称；默认名为文件夹名） */
export const listWorkspaces = () => client.get('/workspace/list').then((res) => res.data)

/** 设置工作区正式名称（空字符串恢复文件夹名） */
export const setWorkspaceName = (path, name) =>
  client.put('/workspace/name', { path, name }).then((res) => res.data)

/** 已信任工作区列表（只读查看 + 设置页管理） */
export const listWorkspaceTrust = () => client.get('/workspace/trust').then((res) => res.data)

/** 信任一个工作区（写入 app_meta.workspace_trust；默认工作区自动受信） */
export const trustWorkspace = (path) =>
  client.post('/workspace/trust', { path }).then((res) => res.data)

/** 撤销工作区信任（写入/命令恢复逐次确认，工作区接口回到 403） */
export const untrustWorkspace = (path) =>
  client.delete('/workspace/trust', { params: { path } }).then((res) => res.data)

/** 工作区 Git 信息：分支 / 最近提交 / 脏状态 / 领先落后（refresh=true 绕过短缓存） */
export const getWorkspaceInfo = (path, { refresh = false } = {}) =>
  client
    .get('/workspace/info', {
      params: { path, ...(refresh ? { refresh: true } : {}) },
      timeout: 15000,
    })
    .then((res) => res.data)

/** 工作区本地分支列表（当前分支 + branches 列表） */
export const getWorkspaceBranches = (path) =>
  client
    .get('/workspace/branches', { params: { path }, timeout: 15000 })
    .then((res) => res.data)

/** 切换工作区当前 Git 分支（仅本地已有分支；冲突时后端 409） */
export const checkoutWorkspaceBranch = (workspace, branch) =>
  client
    .post('/workspace/checkout', { workspace, branch }, { timeout: 30000 })
    .then((res) => res.data)

/** 工作区内单个文本文件内容（撤销改动前读取当前内容；仅本机/Token） */
export const readWorkspaceFile = (workspace, path) =>
  client
    .get('/workspace/file', { params: { workspace, path }, timeout: 15000 })
    .then((res) => res.data)

/** 写回工作区内文件（撤销改动；路径必须落在工作区内） */
export const writeWorkspaceFile = (workspace, path, content) =>
  client
    .post('/workspace/file', { workspace, path, content }, { timeout: 15000 })
    .then((res) => res.data)

/** 删除工作区内文件（撤销新建文件的改动） */
export const deleteWorkspaceFile = (workspace, path) =>
  client
    .post('/workspace/file/delete', { workspace, path }, { timeout: 15000 })
    .then((res) => res.data)

/** 列出工作区内文件（@ 候选「工作区文件」组用；最多 limit 条） */
export const listWorkspaceFiles = (workspace, limit = 200) =>
  client
    .get('/workspace/files', { params: { workspace, limit }, timeout: 15000 })
    .then((res) => res.data)

/** 导出单个会话（md | json，附件下载） */
export const exportConversation = (id, format = 'md', includeTool = false) =>
  client.get(`/conversations/${id}/export`, {
    params: { format, include_tool: includeTool ? 1 : 0 },
    responseType: 'blob',
  })

/** 导出全部会话（JSON 附件，含消息与来源） */
export const exportConversations = (limit = 200) =>
  client.get('/conversations/export', {
    params: { format: 'json', limit },
    responseType: 'blob',
  })

/** 会话级分支：复制目标消息（含）之前的消息到新会话（保留模板/工作区/提示词锁） */
export const forkConversation = (id, messageId) =>
  client
    .post(`/conversations/${id}/fork`, { message_id: messageId })
    .then((res) => res.data)

/** 输入框「下一步建议」：按最新一轮问答生成 3 条追问（小模型，30 分钟缓存） */
export const getNextSuggestions = (id) =>
  client
    .post(`/conversations/${id}/next-suggestions`)
    .then((res) => res.data?.items || [])

// ---------------- 提示词模板 ----------------

/** 模板列表 */
export const listTemplates = () =>
  client.get('/templates').then((res) => res.data)

/** 新建自定义模板 */
export const createTemplate = (payload) =>
  client.post('/templates', payload).then((res) => res.data)

/** 编辑自定义模板 */
export const updateTemplate = (id, payload) =>
  client.patch(`/templates/${id}`, payload).then((res) => res.data)

/** 删除自定义模板 */
export const deleteTemplate = (id) =>
  client.delete(`/templates/${id}`).then((res) => res.data)
