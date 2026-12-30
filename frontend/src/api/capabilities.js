/** 扩展能力 API：查询 / 启用关闭（P1 能力注册表）。 */
import client from './client.js'

/** 查询核心与扩展状态；probe=true 时实时探测 MySQL / OpenSearch / OCR Worker。 */
export const getCapabilities = (probe = false) =>
  client
    .get('/capabilities', { params: probe ? { probe: 1 } : undefined, timeout: 8000 })
    .then((res) => res.data)

/** 启用 / 关闭扩展（knowledge_base / ocr）。 */
export const setCapabilityEnabled = (capabilityId, enabled) =>
  client
    .put(`/capabilities/${encodeURIComponent(capabilityId)}`, { enabled: !!enabled }, { timeout: 15000 })
    .then((res) => res.data)
