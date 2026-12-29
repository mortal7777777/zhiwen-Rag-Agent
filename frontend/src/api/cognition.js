/** 认知库与学习闭环 V2：学习记录/动作、认知节点/索引、技能消化。 */

import client from './client.js'

// ---------------- 学习闭环 ----------------

/** 学习记录列表（conversation_id / message_id / message_ids / status / limit / offset） */
export const listLearningRecords = (params = {}) =>
  client.get('/learning/records', { params }).then((res) => res.data)

/** 单条学习记录（轮询用：question / status / actions / error） */
export const getLearningRecord = (id) =>
  client.get(`/learning/records/${id}`).then((res) => res.data)

/** 回答 asked 追问（≤2000 字；仅用于学习记录，不进入对话上下文） */
export const answerLearningRecord = (id, answer) =>
  client.post(`/learning/records/${id}/answer`, { answer }).then((res) => res.data)

/** 跳过追问 / 放弃待处理记录 */
export const dismissLearningRecord = (id) =>
  client.post(`/learning/records/${id}/dismiss`).then((res) => res.data)

/** 失败重试（冷却后且 <3 次） */
export const retryLearningRecord = (id) =>
  client.post(`/learning/records/${id}/retry`).then((res) => res.data)

/** 应用 proposed 动作（幂等） */
export const applyLearningAction = (id) =>
  client.post(`/learning/actions/${id}/apply`).then((res) => res.data)

/** 撤销已落地动作（冲突/已撤销 409） */
export const revertLearningAction = (id) =>
  client.post(`/learning/actions/${id}/revert`).then((res) => res.data)

/** 学习动作列表（status / trigger / action_type / limit / offset） */
export const listLearningActions = (params = {}) =>
  client.get('/learning/actions', { params }).then((res) => res.data)

/** 批量应用 proposed 动作（逐条隔离错误） */
export const bulkApplyLearningActions = (ids) =>
  client.post('/learning/actions/bulk-apply', { ids }).then((res) => res.data)

/** 批量拒绝 proposed 动作（置 cancelled；逐条隔离错误） */
export const bulkRejectLearningActions = (ids) =>
  client.post('/learning/actions/bulk-reject', { ids }).then((res) => res.data)

/** 手动触发当前会话复盘（不受每日上限；空增量返回 noop） */
export const triggerManualReview = (conversationId) =>
  client.post(`/learning/conversations/${conversationId}/review`).then((res) => res.data)

/** 学习总览（今日复盘次数、最近记录、待处理追问/proposed、worker 状态） */
export const getLearningOverview = () =>
  client.get('/learning/overview').then((res) => res.data)

/** 认识能力周/月只读报告（advice_only） */
export const getLearningReport = (days = 7) =>
  client.get('/learning/report', { params: { days } }).then((res) => res.data)

// ---------------- 认知库 ----------------

/** 认知库总览（计数/解析错误/索引字符/digest 覆盖/stale/备份） */
export const getCognitionOverview = () =>
  client.get('/cognition/overview').then((res) => res.data)

/** 索引预览（与 prepare 同一渲染器；只读） */
export const getCognitionIndex = (projectDir = null) =>
  client
    .get('/cognition/index', { params: projectDir ? { project_dir: projectDir } : {} })
    .then((res) => res.data)

/** 节点列表（type/scope/status/provenance/q/limit/offset） */
export const listCognitionNodes = (params = {}) =>
  client.get('/cognition/nodes', { params }).then((res) => res.data)

/** 节点详情（含正文、来源、版本 hash 与可撤销动作） */
export const getCognitionNode = (id) =>
  client.get(`/cognition/nodes/${encodeURIComponent(id)}`).then((res) => res.data)

/** 手动新增节点 */
export const createCognitionNode = (payload) =>
  client.post('/cognition/nodes', payload).then((res) => res.data)

/** 手动编辑节点（version = 乐观锁 hash） */
export const updateCognitionNode = (id, payload) =>
  client.patch(`/cognition/nodes/${encodeURIComponent(id)}`, payload).then((res) => res.data)

/** 显式确认复核（stale→active，刷新 verified/review_after，可加 verified_in） */
export const confirmCognitionNode = (id, payload = {}) =>
  client.post(`/cognition/nodes/${encodeURIComponent(id)}/confirm`, payload).then((res) => res.data)

/** 重建派生索引与 INDEX.md（不动正文） */
export const rebuildCognitionIndex = () =>
  client.post('/cognition/rebuild-index').then((res) => res.data)

// ---------------- 技能消化 ----------------

/** 触发技能消化任务（后台运行；运行中 409） */
export const triggerSkillDigest = (payload = { mode: 'changed' }) =>
  client.post('/cognition/skills/digest', payload).then((res) => res.data)

/** digest 列表/进度/错误/原则归属（不暴露模型原文） */
export const listSkillDigests = () =>
  client.get('/cognition/skills/digests').then((res) => res.data)
