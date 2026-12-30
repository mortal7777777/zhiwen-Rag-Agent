/** axios 实例（统一 baseURL / 超时）。所有域的模块都从这里取 client。 */

import axios from 'axios'

// 统一的后端请求封装：前端只管调用函数，不关心 URL 细节
const client = axios.create({
  baseURL: '/api',
  timeout: 600000, // 大文档解析/长工具轮可能较慢，给足超时时间
})

// ---- 全局 API Token（C3：默认开启，中间件保护全部 /api/*，探针除外）----
// 桌面端：令牌由 Electron 主进程每次启动随机生成（仅内存），经 preload/IPC
// 同步提供（window.zhiwenShell.getApiToken），不再写入 localStorage / config.json。
// 网页版：部署方配置 ZHIWEN_API_TOKEN 或后端自动生成 data_dir/.api_token 后，
// 用户首次访问通过 401 弹窗输入一次并保存在 localStorage。

const API_TOKEN_KEY = 'zhiwen_api_token'

/** 读取桌面壳注入的运行时令牌（仅桌面端有；网页版返回空串）。 */
function readRuntimeApiToken() {
  try {
    if (
      typeof window !== 'undefined' &&
      window.zhiwenShell &&
      typeof window.zhiwenShell.getApiToken === 'function'
    ) {
      const value = window.zhiwenShell.getApiToken()
      return value ? String(value).trim() : ''
    }
  } catch {
    // preload/IPC 不可用时回退 localStorage（网页版）
  }
  return ''
}

/** 读取当前令牌（桌面端 IPC 优先；网页版读 localStorage）。 */
export function getStoredApiToken() {
  const runtime = readRuntimeApiToken()
  if (runtime) return runtime
  try {
    return localStorage.getItem(API_TOKEN_KEY) || ''
  } catch {
    // 非浏览器环境（Node 逻辑检查）忽略
    return ''
  }
}

/** 保存令牌（空串等同清除）。桌面端令牌由 IPC 提供，不落 localStorage。 */
export function setStoredApiToken(token) {
  if (readRuntimeApiToken()) return
  try {
    const value = String(token || '').trim()
    if (value) localStorage.setItem(API_TOKEN_KEY, value)
    else localStorage.removeItem(API_TOKEN_KEY)
  } catch {
    // ignore
  }
}

export function clearStoredApiToken() {
  setStoredApiToken('')
}

/** 给请求加 Authorization 头（sse.js 的 fetch 与本实例共用；未存令牌则空）。 */
export function apiTokenHeaders() {
  const token = getStoredApiToken()
  return token ? { Authorization: `Bearer ${token}` } : {}
}

/** 弹窗索取一次全局令牌并保存（并发 401 共用同一次弹窗；取消则抛错）。 */
let tokenPrompting = null
export function ensureApiToken() {
  if (!tokenPrompting) {
    tokenPrompting = (async () => {
      // 动态导入：client.js 会被 Node 侧逻辑检查加载，不能在顶层引入组件库。
      // 必须走深路径——`import('element-plus')` 平铺入口会把整库拖进依赖图
      // （实测 vendor-element +620KB）；message-box 本体与其样式已在 main.js 全局引入。
      const { ElMessageBox } = await import(
        'element-plus/es/components/message-box/index'
      )
      const { value } = await ElMessageBox.prompt(
        '后端已启用 API Token 认证，请输入访问令牌（由部署方在环境变量 ZHIWEN_API_TOKEN 中设置）',
        'API Token',
        { confirmButtonText: '保存', cancelButtonText: '取消', closeOnClickModal: false },
      )
      const target = String(value || '').trim()
      if (!target) throw new Error('未输入令牌')
      setStoredApiToken(target)
      return target
    })().finally(() => {
      tokenPrompting = null
    })
  }
  return tokenPrompting
}

client.interceptors.request.use((config) => {
  try {
    const token = localStorage.getItem('zhiwen_prompt_admin_token')
    if (token) config.headers['X-Prompt-Admin-Token'] = token
  } catch {
    // 非浏览器环境忽略
  }
  Object.assign(config.headers, apiTokenHeaders())
  return config
})

client.interceptors.response.use(undefined, async (error) => {
  const status = error.response?.status
  const config = error.config
  // 只响应"全局 token 401"（响应头标记区分提示词管理 401）
  const marked = error.response?.headers?.['x-zhiwen-unauthorized'] === 'api-token'
  if (status === 401 && marked && config && !config._zhiwenTokenRetry) {
    try {
      await ensureApiToken()
      config._zhiwenTokenRetry = true
      Object.assign(config.headers, apiTokenHeaders())
      return client.request(config)
    } catch {
      // 用户取消输入：按原 401 抛出
    }
  } else if (status === 401 && marked) {
    // 重试仍是 401：令牌不对，清掉避免后续请求被坏令牌卡死（下次会重新弹窗）
    clearStoredApiToken()
  }
  return Promise.reject(error)
})

export default client
