/** 知识库文档与版本、索引维护、预览/元数据、运行统计与建议。 */

import client from './client.js'

// ---------------- 知识库（原有功能） ----------------

/** 获取知识库文件列表 */
export const listDocuments = () =>
  client.get('/documents').then((res) => res.data)

/** 上传多个文件（multipart/form-data）
 *  options: { dryRun, conflictPolicy: 'ask'|'proceed', archiveVersionNo, archiveNote }
 *  冲突时后端返回 409：detail={code:'upload_conflict', files:[{would_replace, suggested_version_no, conflicts}]}
 *  默认 asyncIngest=true：落盘即返回，解析+嵌入转后台线程（indexAsync=true 标记），
 *  进度轮询 getIndexHealth() 的 ingest 字段。
 */
export const uploadDocuments = (files, options = {}) => {
  const form = new FormData()
  files.forEach((file) => form.append('files', file))
  if (options.dryRun) form.append('dry_run', 'true')
  if (options.conflictPolicy) form.append('conflict_policy', options.conflictPolicy)
  if (options.archiveVersionNo) form.append('archive_version_no', options.archiveVersionNo)
  if (options.archiveNote) form.append('archive_note', options.archiveNote)
  form.append(
    'async_ingest',
    options.asyncIngest === false ? 'false' : 'true',
  )
  return client.post('/documents/upload', form).then((res) => ({
    documents: res.data,
    // 解析器升级待重建：文件已保存但本次未进入索引（后端响应头标记）
    indexPending: res.headers?.['x-zhiwen-index-pending'] === '1',
    // 增量索引已转后台：调 getIndexHealth() 轮询 ingest 状态
    indexAsync: res.headers?.['x-zhiwen-index-async'] === '1',
  }))
}

/** 网页剪藏：抓取 URL 正文存为 Markdown，后台增量索引。
 *  payload: { url, title?, archiveNote? }
 *  返回 { status: 'imported'|'replaced'|'duplicate', relative_path, title, char_count, ... }
 *  indexAsync=true 时调 getIndexHealth() 轮询 ingest 状态。
 */
export const importWebPage = (payload) =>
  client.post('/documents/import-url', payload).then((res) => ({
    ...res.data,
    indexAsync: res.headers?.['x-zhiwen-index-async'] === '1',
  }))

/** 粘贴导入：浏览器复制得到的 HTML/纯文本直接入库（不经过服务端抓取）。
 *  payload: { url?, title?, html?, text? }（html/text 至少一项）
 */
export const importWebHtml = (payload) =>
  client.post('/documents/import-html', payload).then((res) => ({
    ...res.data,
    indexAsync: res.headers?.['x-zhiwen-index-async'] === '1',
  }))

/** 回答笔记保存选项（入库目标的知识库数据目录） */
export const getNoteOptions = () =>
  client.get('/notes/options').then((res) => res.data)

/** 把助手回答存为 Markdown 笔记（storage=knowledge 入库；storage=disk 仅存盘） */
export const saveAnswerNote = (payload) =>
  client.post('/notes', payload, { timeout: 30000 }).then((res) => res.data)

/** 删除知识库文件；purgeVersions=true 时同时删除其全部历史版本 */
export const deleteDocument = (relativePath, purgeVersions = false) =>
  client
    .delete(`/documents/${encodeURIComponent(relativePath)}`, {
      params: purgeVersions ? { purge_versions: true } : {},
    })
    .then((res) => res.data)

/** 重命名知识库文档（重名 / 非法名后端会拒绝） */
export const renameDocument = (relativePath, newName) =>
  client
    .post('/documents/rename', { relative_path: relativePath, new_name: newName })
    .then((res) => res.data)

/** 某文档的版本列表（当前版本 + 历史版本） */
export const listDocumentVersions = (relativePath) =>
  client
    .get('/documents/versions', { params: { path: relativePath } })
    .then((res) => res.data)

/** 把 source_path 文档归档为 target_path 文档的历史版本 */
export const archiveDocumentVersion = (payload) =>
  client.post('/documents/versions/archive', payload).then((res) => res.data)

/** 恢复某历史版本为当前（当前版本归档为 new_version_no） */
export const restoreDocumentVersion = (versionId, payload) =>
  client.post(`/documents/versions/${versionId}/restore`, payload).then((res) => res.data)

/** 彻底删除某历史版本 */
export const deleteDocumentVersion = (versionId) =>
  client.delete(`/documents/versions/${versionId}`).then((res) => res.data)

/** 强制重建索引（X-Zhiwen-Rebuild 为显式确认，防止脚本/误触）
 *  model：只构建指定嵌入模型条目的索引（构建期间当前服务索引不受影响） */
export const rebuildIndex = (model = '') =>
  client
    .post(
      '/index/rebuild',
      {},
      {
        headers: { 'X-Zhiwen-Rebuild': 'confirm' },
        params: model ? { model } : {},
      },
    )
    .then((res) => res.data)

/** 获取索引状态 */
export const getIndexStatus = () =>
  client.get('/index/status').then((res) => res.data)

/** 索引健康：账本指纹 vs 当前目录（待增量/已删除/最近构建） */
export const getIndexHealth = () =>
  client.get('/index/health').then((res) => res.data)

/** 索引分布：按文档块数 Top N + 解析后端分布（OpenSearch 聚合，只读） */
export const getIndexStats = (top = 20) =>
  client.get('/index/stats', { params: { top } }).then((res) => res.data)

/** 相关文档：OpenSearch more_like_this，按文档折叠取最佳片段 */
export const getRelatedDocuments = (relativePath, limit = 5) =>
  client
    .get('/documents/related', { params: { path: relativePath, limit } })
    .then((res) => res.data)

/** 智能标签建议：OpenSearch significant_text 显著词 */
export const getTagSuggestions = (relativePath, size = 10) =>
  client
    .get('/documents/tag-suggestions', { params: { path: relativePath, size } })
    .then((res) => res.data)

/** 应用增量索引（按指纹 diff 重嵌新增/变化文件并清理删除项） */
export const refreshIndex = () =>
  client.post('/index/refresh').then((res) => res.data)

/** 只读检索（不调用生成模型），用于检查命中与改写效果
 *  paths：可选，限定在这些文档相对路径内检索（知识库页「检索测试」的范围选项） */
export const searchIndex = (question, paths = null) =>
  client
    .post('/index/search', paths && paths.length ? { paths } : {}, {
      params: { question },
    })
    .then((res) => res.data)

/** 只重新解析/重嵌单个文件（缓存优先；用于重试 fallback 页或单文件修复） */
export const reparseIndex = (path) =>
  client
    .post('/index/reparse', null, { params: { path }, timeout: 0 })
    .then((res) => res.data)

/** 索引任务历史（重建/入库/单文件重解析，最近 N 条） */
export const listIndexJobs = (limit = 50) =>
  client.get('/index/jobs', { params: { limit } }).then((res) => res.data)

/** 请求取消运行中的索引任务（协作式：下一个解析/嵌入检查点退出） */
export const cancelIndexJob = (jobId) =>
  client.post(`/index/jobs/${encodeURIComponent(jobId)}/cancel`).then((res) => res.data)

/** 删除一条已结束的索引任务记录（运行中的任务后端返回 409） */
export const deleteIndexJob = (jobId) =>
  client.delete(`/index/jobs/${encodeURIComponent(jobId)}`).then((res) => res.data)

/** 清空已结束的索引任务记录（运行中的任务保留） */
export const clearIndexJobs = () =>
  client.delete('/index/jobs').then((res) => res.data)

/** 预览知识库文档（md 按原文，pdf/docx/epub 等提取文本） */
export const previewDocument = (relativePath) =>
  client
    .get('/documents/preview', { params: { path: relativePath } })
    .then((res) => res.data)

/** 单页文字：扫描版 PDF 没有文本层时，取解析阶段的 OCR 页文字（复制/文字面板用） */
export const getDocumentPageText = (relativePath, page) =>
  client
    .get('/documents/page-text', { params: { path: relativePath, page } })
    .then((res) => res.data)

/** 文档原始字节地址（旧直链，无鉴权头；保留导出兼容，组件请用 fetchDocumentFileBlobUrl） */
export const getDocumentFileUrl = (relativePath) =>
  `/api/documents/file/${relativePath
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/')}`

const encodeDocumentPath = (relativePath) =>
  String(relativePath || '')
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/')

/**
 * 取文档原始字节（带鉴权的 axios 请求；C3 默认开启 API Token 后直链 URL 拿不到
 * Authorization 头会 401，pdf.js / epub.js / docx-preview 统一改用 blob/字节）。
 */
export const fetchDocumentFileBlob = (relativePath) =>
  client
    .get(`/documents/file/${encodeDocumentPath(relativePath)}`, {
      responseType: 'blob',
      timeout: 600000,
    })
    .then((res) => res.data)

/** 取文档并转成 object URL（调用方负责 URL.revokeObjectURL）。 */
export const fetchDocumentFileBlobUrl = async (relativePath) =>
  URL.createObjectURL(await fetchDocumentFileBlob(relativePath))

/** 取知识库裁剪图片（OCR 图片块）blob（鉴权 fetch，替代直链 <img src="/api/images">）。 */
export const fetchImageBlob = (path) =>
  client
    .get('/images', { params: { path }, responseType: 'blob', timeout: 60000 })
    .then((res) => res.data)

/** 取知识库图片并转成 object URL。 */
export const fetchImageBlobUrl = async (path) =>
  URL.createObjectURL(await fetchImageBlob(path))

/** 更改知识库数据目录（即时生效并持久化） */
export const setDataDir = (path) =>
  client.put('/documents/data-dir', { path }).then((res) => res.data)

/** 全部文档的自定义分类元数据 */
export const getDocumentMeta = () =>
  client.get('/documents/meta').then((res) => res.data)

/** 保存某个文档的分类/标签/备注 */
export const saveDocumentMeta = (payload) =>
  client.put('/documents/meta', payload).then((res) => res.data)

/** 批量维护分类/标签：只对显式传入的字段生效
 *  category: 不传=不改，空串=清空；replaceTags: 不传=不改，[]=清空；
 *  addTags/removeTags 按「先移除、再添加」应用（改名/合并 = 移除旧 + 添加新） */
export const saveDocumentMetaBatch = (payload) =>
  client.put('/documents/meta/batch', payload).then((res) => res.data)

/** 文档 AI 元数据：重新生成单篇（后台队列） */
export const regenerateAiMeta = (relativePath) =>
  client
    .post('/documents/ai-meta/regenerate', { relative_path: relativePath })
    .then((res) => res.data)

/** 文档 AI 元数据：批量补全（默认只补未生成的文档） */
export const backfillAiMeta = (onlyMissing = true, paths = null) =>
  client
    .post('/documents/ai-meta/backfill', {
      only_missing: onlyMissing,
      ...(paths ? { paths } : {}),
    })
    .then((res) => res.data)

/** 文档 AI 元数据：生成进度 */
export const getAiMetaStatus = () =>
  client.get('/documents/ai-meta/status').then((res) => res.data)

/** 采纳 AI 建议分类 */
export const adoptAiCategory = (relativePath) =>
  client
    .post('/documents/meta/adopt-ai-category', { relative_path: relativePath })
    .then((res) => res.data)

/** 忽略 AI 建议分类（只清建议，人工分类不动） */
export const ignoreAiCategory = (relativePath) =>
  client
    .post('/documents/meta/ignore-ai-category', { relative_path: relativePath })
    .then((res) => res.data)

/** 运行统计：tokens / 缓存命中率 / 估算成本 / 每日趋势。
 *  period: today|3d|7d|all（自然日）；不传则按 days 天 */
export const getRunStats = (days = 7, period = '') =>
  client
    .get('/runs/stats', { params: period ? { period } : { days } })
    .then((res) => res.data)

/** 单次运行记录（回放面板：用量/分阶段耗时/逐调用遥测） */
export const getRun = (runId) =>
  client.get(`/runs/${runId}`).then((res) => res.data)

/** 本次运行的操作清单（权限决定 + 可回滚文件操作；会话「自动操作记录」/回放用） */
export const getRunOperations = (runId) =>
  client.get(`/runs/${runId}/operations`).then((res) => res.data)

/** 一键回滚本次运行的文件操作（payload: {steps?: [int], call_ids?: [str]}） */
export const rollbackRun = (runId, payload = {}) =>
  client.post(`/runs/${runId}/rollback`, payload || {}).then((res) => res.data)

/** 每日建议（知识库 / 热点 / 通用） */
export const getSuggestions = () =>
  client.get('/suggestions').then((res) => res.data)

/** Agent 运行记录（决策可观测性） */
export const listRuns = (params = {}) =>
  client.get('/runs', { params }).then((res) => res.data)

/** 读取某次运行的完整 trace */
export const getRunTrace = (runId) =>
  client.get(`/runs/${runId}/trace`).then((res) => res.data)
