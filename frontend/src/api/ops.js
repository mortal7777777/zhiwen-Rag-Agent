/** 运维接口：运行自检、存储占用与保留策略清理。 */

import client from './client.js'

/** 运行自检（依赖/索引/OCR/模型/供应商/磁盘/认证 + 存储快照） */
export const getDoctor = () => client.get('/doctor').then((res) => res.data)

/** 存储占用：磁盘 + 分类大小 + 当前保留配置 */
export const getStorage = () => client.get('/storage').then((res) => res.data)

/** OCR Worker 手动启动 / 预热（action: start | warm；首次加载模型约 40–100 秒） */
export const controlOcr = (action = 'start') =>
  client.post('/ocr/control', { action }, { timeout: 30000 }).then((res) => res.data)

/** OCR Worker 实时状态（只读探活） */
export const getOcrStatus = () => client.get('/ocr/status').then((res) => res.data)

/** 当月成本护栏状态：预算、已用估算、比例、动作与是否拦截 */
export const getCostSummary = () => client.get('/cost/summary').then((res) => res.data)

/** 按保留策略清理；dryRun=true 只统计不删除 */
export const runStorageCleanup = (dryRun = false) =>
  client.post('/storage/cleanup', { dry_run: dryRun }).then((res) => res.data)

/** 导出脱敏诊断包（版本 / 健康 / 自检 / 设置脱敏 / 最近运行摘要 / 日志尾部） */
export const exportDiagnostics = (payload = {}) =>
  client.post('/diagnostics/export', payload, { timeout: 90000 }).then((res) => res.data)
