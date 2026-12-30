/** 扩展包状态展示纯逻辑（无浏览器/后端依赖，scripts/check_extensions.mjs 守门）。 */

export const SOURCE_LABELS = {
  catalog: '扩展目录',
  official: '官方源',
  url: 'URL 下载',
  local: '本地安装包',
  upload: '上传安装包',
  extension: '扩展包',
  development: '开发环境',
  external: '外部服务',
  attached: '接入已有服务',
  manual: '手动安装',
}

export function sourceLabel(source) {
  const key = String(source || '').trim()
  if (!key) return '未知来源'
  return SOURCE_LABELS[key] || key
}

/** 后端 ISO 时间 → 本地可读字符串（无法解析时原样返回）。 */
export function formatInstalledAt(value) {
  const text = String(value || '').trim()
  if (!text) return ''
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return text
  const pad = (n) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function isJobRunning(job) {
  return !!(job && job.state === 'running')
}

export function jobPercent(job) {
  const raw = Number(job?.progress)
  if (!Number.isFinite(raw)) return 0
  return Math.max(0, Math.min(100, Math.round(raw * 100)))
}

export function jobMessage(job) {
  if (!job) return ''
  if (job.state === 'failed') return job.error || job.message || '操作失败'
  if (job.state === 'cancelled') return job.message || '任务已取消'
  if (job.state === 'running') return job.message || phaseLabel(job.phase) || '处理中…'
  return job.message || ''
}

export function phaseLabel(phase) {
  const labels = {
    prepare: '准备中',
    download: '下载中',
    upload: '接收上传中',
    hash: '校验中',
    extract: '解压中',
    reuse: '复用组件',
    models: '下载模型',
    pip: '安装依赖',
    validate: '校验清单',
    swap: '写入扩展目录',
    stop: '停止服务',
    remove: '删除文件',
    cancel: '取消中',
    done: '完成',
    failed: '失败',
  }
  return labels[String(phase || '')] || ''
}

export function formatBytes(value) {
  const bytes = Number(value)
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let index = 0
  let size = bytes
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024
    index += 1
  }
  const text = size >= 10 || index === 0 ? String(Math.round(size)) : String(Number(size.toFixed(1)))
  return `${text} ${units[index]}`
}

/**
 * 扩展卡片按钮/状态可用性（纯函数，便于单测）：
 * - 未安装或仍是开发环境旧路径（!managed）时可安装扩展包；
 * - managed 且已安装才可升级/卸载；目录或本地包两种升级路径；
 * - 有任务在跑时禁用开关与操作按钮。
 */
export function extensionActions(ext, job) {
  const info = ext || {}
  const running = isJobRunning(job)
  const installed = !!info.installed
  const managed = !!info.managed
  const catalog = info.catalog_entry || null
  const recipe = info.official_recipe && typeof info.official_recipe === 'object' ? info.official_recipe : null
  const canToggle = installed && info.toggleable !== false && !running
  const repairMode = !installed && !!info.manifest_error
  const officialVersion = recipe?.version ? String(recipe.version) : ''
  const localModelsSupported = recipe?.local_models_supported !== false
  const catalogUpdate = !!info.update_available
  const officialUpdate = installed && managed && !!recipe && !!info.official_update_available
  const updateAvailable = catalogUpdate || officialUpdate
  const availableVersion =
    info.available_version || catalog?.version || (officialUpdate ? officialVersion : '')
  const canInstallOfficial = !running && !!recipe && (!installed || !managed)
  const canUpgradeOfficial = !running && officialUpdate
  const canDownloadModels =
    !running &&
    installed &&
    managed &&
    !!recipe &&
    recipe.models_optional === true &&
    localModelsSupported &&
    info.id === 'knowledge_base' &&
    info.models_installed === false
  return {
    running,
    repairMode,
    badge: updateAvailable
      ? '可升级'
      : installed
        ? managed
          ? '已安装'
          : '开发环境'
        : '未安装',
    canToggle,
    canInstallCatalog: !running && !!catalog && (!installed || !managed),
    canInstallLocal: !running && (!installed || !managed),
    canInstallOfficial,
    canUpgradeCatalog: !running && installed && managed && catalogUpdate && !!catalog,
    canUpgradeLocal: !running && installed && managed,
    canUpgradeOfficial,
    canDownloadModels,
    localModelsSupported,
    officialVersion,
    canUninstall: !running && installed && managed && info.uninstallable !== false,
    availableVersion,
  }
}

/** 浏览器端 SHA-256（十六进制小写）；Node 逻辑检查可注入 subtle。 */
export async function sha256Hex(arrayBuffer, subtleImpl = globalThis.crypto?.subtle) {
  if (!subtleImpl || typeof subtleImpl.digest !== 'function') {
    throw new Error('当前环境不支持计算 sha256，请改用桌面端或提供校验值的来源')
  }
  const digest = await subtleImpl.digest('SHA-256', arrayBuffer)
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('')
}

/** 合并 capabilities 扩展条目与 /api/extensions 详情（以后者覆盖元数据字段）。 */
export function mergeExtensionDetails(capability, detail) {
  const base = capability && typeof capability === 'object' ? capability : {}
  const extra = detail && typeof detail === 'object' ? detail : {}
  return { ...base, ...extra }
}
