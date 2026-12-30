/** 扩展包管理 API（阶段 3）：列表 / 安装 / 升级 / 卸载 / 任务状态。 */
import client from './client.js'

/** 查询扩展目录、已安装扩展元数据、catalog 与任务状态。 */
export const getExtensions = () =>
  client.get('/extensions', { timeout: 15000 }).then((res) => res.data)

/** 查询单个扩展最近一次安装/升级/卸载任务进度。 */
export const getExtensionStatus = (extensionId, probe = false) =>
  client
    .get(`/extensions/${encodeURIComponent(extensionId)}/status`, {
      params: probe ? { probe: 1 } : undefined,
      timeout: 10000,
    })
    .then((res) => res.data)

/** 安装扩展（source: catalog | local | url；大包下载可能较慢，不设超时）。 */
export const installExtension = (extensionId, payload) =>
  client
    .post(`/extensions/${encodeURIComponent(extensionId)}/install`, payload || {}, {
      timeout: 0,
    })
    .then((res) => res.data)

/** 升级扩展（同上；后端要求新版本高于已安装版本）。 */
export const upgradeExtension = (extensionId, payload) =>
  client
    .post(`/extensions/${encodeURIComponent(extensionId)}/upgrade`, payload || {}, {
      timeout: 0,
    })
    .then((res) => res.data)

/** 补齐知识库本地 BGE / reranker 模型（官方源配方，大文件下载不设超时）。 */
export const downloadKnowledgeBaseModels = (payload = {}) =>
  client
    .post('/extensions/knowledge_base/download-models', payload || {}, { timeout: 0 })
    .then((res) => res.data)

/** 卸载扩展（后端先停自有服务再删除扩展目录，并按需关闭开关）。 */
export const uninstallExtension = (extensionId) =>
  client
    .delete(`/extensions/${encodeURIComponent(extensionId)}`, { timeout: 60000 })
    .then((res) => res.data)

/** 请求取消正在运行的安装/升级/下载模型任务（下载断点保留供续传）。 */
export const cancelExtension = (extensionId) =>
  client
    .post(`/extensions/${encodeURIComponent(extensionId)}/cancel`, {}, { timeout: 15000 })
    .then((res) => res.data)

/** 探测本机已有服务/资源（OpenSearch / OCR Worker / 本地 BGE 模型与解释器）。 */
export const discoverExtensions = (payload = {}) =>
  client
    .post('/extensions/discover', payload || {}, { timeout: 60000 })
    .then((res) => res.data)

/** 接入已有服务为扩展（复用本机 OpenSearch / OCR / 本地模型，不重新下载）。 */
export const attachExistingExtensions = (payload = {}) =>
  client
    .post('/extensions/attach-existing', payload || {}, { timeout: 120000 })
    .then((res) => res.data)

function uploadPackage(extensionId, file, sha256, upgrade) {
  const form = new FormData()
  form.append('file', file, (file && file.name) || 'package.zip')
  if (sha256) form.append('sha256', sha256)
  const action = upgrade ? 'upgrade-upload' : 'install-upload'
  return client
    .post(`/extensions/${encodeURIComponent(extensionId)}/${action}`, form, {
      timeout: 0,
    })
    .then((res) => res.data)
}

/** Web 端上传扩展包安装（sha256 由浏览器计算后随表单提交）。 */
export const installExtensionUpload = (extensionId, file, sha256) =>
  uploadPackage(extensionId, file, sha256, false)

/** Web 端上传扩展包升级。 */
export const upgradeExtensionUpload = (extensionId, file, sha256) =>
  uploadPackage(extensionId, file, sha256, true)
