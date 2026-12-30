'use strict'

/**
 * 桌面端启动决策（纯逻辑，便于 scripts/check_startup.cjs 单测）。
 *
 * 规则（2026-12-17 启动优化）：
 * - 首次使用（setupComplete=false）或配置不全：显示启动器，由用户手动点击启动；
 * - 已配置且有效：静默按上次连接方式直接启动，不显示启动器；
 *   - 远程：remoteBaseUrl 必须通过 validateRemoteUrl；
 *   - 本地：需要可用的后端来源（内置冻结核心或仓库 backend）与前端构建产物。
 * 运行期失败（端口占用/后端早退/远程不可达）由主进程回退显示启动器并展示错误。
 */

function resolveStartDecision({
  config,
  lastTarget,
  validateRemoteUrl,
  hasBackend = false,
  hasDist = true,
} = {}) {
  const cfg = config && typeof config === 'object' ? config : {}
  const target =
    lastTarget && typeof lastTarget === 'object' ? lastTarget : null
  const mode =
    target && (target.mode === 'remote' || target.mode === 'local')
      ? target.mode
      : ''

  if (cfg.setupComplete !== true) {
    return { mode: 'boot', reason: 'first_run', target: null }
  }
  if (!mode) {
    return { mode: 'boot', reason: 'missing_last_connection', target: null }
  }
  if (mode === 'remote') {
    const url = String((target && target.remoteBaseUrl) || '').trim()
    const err =
      typeof validateRemoteUrl === 'function' ? validateRemoteUrl(url) : null
    if (!url || err) {
      return { mode: 'boot', reason: 'invalid_remote_url', target: null }
    }
    return {
      mode: 'direct',
      reason: '',
      target: { mode: 'remote', remoteBaseUrl: url },
    }
  }
  if (!hasBackend) {
    return { mode: 'boot', reason: 'missing_backend', target: null }
  }
  if (!hasDist) {
    return { mode: 'boot', reason: 'missing_frontend', target: null }
  }
  return {
    mode: 'direct',
    reason: '',
    target: { mode: 'local', remoteBaseUrl: '' },
  }
}

module.exports = { resolveStartDecision }
