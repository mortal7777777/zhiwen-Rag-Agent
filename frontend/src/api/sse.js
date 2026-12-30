/** Agent SSE 传输层：帧解析 + 统一的流式请求封装（三个流式入口共用）。 */

import { apiTokenHeaders, ensureApiToken } from './client.js'
import { desktopShell } from '../utils/desktopShell.js'

/** 消费一条 Agent SSE 响应体（/agent/stream 与 /agent/resume 事件协议一致）。
 *
 * 导出以便单测（frontend/scripts/check_api_sse.mjs）：帧解析对"半帧"很敏感，
 * 历史上是靠肉眼观测发现的（后端聚合推送 + 分片），现在有测试守着。
 */
export async function consumeAgentStream(response, handlers = {}) {
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    // SSE 帧之间用空行分隔，解析完整帧、保留半帧
    const frames = buffer.split('\n\n')
    buffer = frames.pop()
    for (const frame of frames) {
      if (!frame.startsWith('data: ')) continue
      let payload
      try {
        payload = JSON.parse(frame.slice(6))
      } catch {
        continue
      }
      const { event, data } = payload
      if (event === 'session' && handlers.onSession) {
        handlers.onSession(data)
      } else if (event === 'title' && handlers.onTitle) {
        handlers.onTitle(data)
      } else if (event === 'status' && handlers.onStatus) {
        handlers.onStatus(data)
      } else if (event === 'reasoning_delta' && handlers.onReasoningDelta) {
        handlers.onReasoningDelta(data)
      } else if (event === 'plan_progress' && handlers.onPlanProgress) {
        handlers.onPlanProgress(data)
      } else if (event === 'plan' && handlers.onPlan) {
        // 计划步骤（prepare 播种 / 计划确认后重发）：渲染消息卡片里的步骤清单
        handlers.onPlan(data)
      } else if (event === 'vision' && handlers.onVision) {
        handlers.onVision(data)
      } else if (event === 'tool_start' && handlers.onToolStart) {
        handlers.onToolStart(data)
      } else if (event === 'tool_result' && handlers.onToolResult) {
        handlers.onToolResult(data)
      } else if (event === 'subagent_start' && handlers.onSubagentStart) {
        // 并行子代理分支真正开始执行（tool_start 只建占位卡）
        handlers.onSubagentStart(data)
      } else if (event === 'subagent_progress' && handlers.onSubagentProgress) {
        // 分支进度：当前轮次 / 正在调用的工具（卡片实时更新）
        handlers.onSubagentProgress(data)
      } else if (event === 'subagent_result' && handlers.onSubagentResult) {
        // 分支收尾：状态（done/error/cancelled）/轮数/耗时/tokens
        handlers.onSubagentResult(data)
      } else if (event === 'run_suspended' && handlers.onSuspended) {
        // 敏感操作挂起：本条流到此结束（后端等待决定），前端收齐决定后走 resume
        handlers.onSuspended(data)
      } else if (event === 'hook' && handlers.onHook) {
        handlers.onHook(data)
      } else if (event === 'todos' && handlers.onTodos) {
        handlers.onTodos(data)
      } else if (event === 'stream_delta' && handlers.onStreamDelta) {
        // 正文增量推送（后端按窗口聚合；工具轮会再发 stream_end 撤回）
        handlers.onStreamDelta(data)
      } else if (event === 'stream_end' && handlers.onStreamEnd) {
        // keep=true：增量文本即最终正文（随后的 token 是全文，需跳过避免重复）
        // keep=false：工具轮过渡文本，撤回已推送的部分
        handlers.onStreamEnd(data)
      } else if (event === 'token' && handlers.onToken) {
        handlers.onToken(data)
      } else if (event === 'done' && handlers.onDone) {
        handlers.onDone(data)
      } else if (event === 'error') {
        const err = new Error(data?.message || '请求失败')
        // 结构化错误码（会话闸门类，如 conversation_busy）：调用方按码恢复 UI；
        // 错误卡片按 code/status 分类（empty_answer / 429 / cost_budget_exceeded…）
        if (data?.code) err.code = data.code
        if (data?.status != null) err.status = Number(data.status) || 0
        if (data?.phase) err.phase = data.phase
        throw err
      }
    }
  }
}

/**
 * 统一的流式请求：POST JSON → 交给 consumeAgentStream 分派事件。
 *
 * 三个流式入口（问答 / 恢复挂起 / 续跑中断）共用本函数，避免各写一遍
 * fetch + 错误解析（此前是三份近似重复的代码，改错误提示要改三处）。
 */
export async function streamRequest(url, payload = {}, handlers = {}, options = {}) {
  const doFetch = () =>
    fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...apiTokenHeaders() },
      body: JSON.stringify(payload ?? {}),
      signal: options.signal,
    })
  let response = await doFetch()
  // 全局 API Token 401（后端启用 ZHIWEN_API_TOKEN）：弹窗索取后重试一次
  if (
    response.status === 401 &&
    response.headers?.get?.('x-zhiwen-unauthorized') === 'api-token' &&
    !options._tokenRetried
  ) {
    try {
      await ensureApiToken()
    } catch {
      // 用户取消：按 401 报错走统一错误分支
    }
    options._tokenRetried = true
    response = await doFetch()
  }
  if (!response.ok || !response.body) {
    const detail = await response.json().catch(() => null)
    const err = new Error(detail?.detail || `HTTP ${response.status}，请确认后端已启动`)
    // 后端会话闸门（409）带 X-Zhiwen-Code（pending_approval / run_interrupted /
    // conversation_busy…）：调用方按码恢复挂起卡/中断条，不再匹配中文文案
    const code = response.headers?.get?.('x-zhiwen-code')
    if (code) err.code = code
    err.status = Number(response.status) || 0
    throw err
  }
  // 桌面端运行态：任务栏进度 + 阻止显示器休眠（浏览器/Node 环境自动 no-op）
  desktopShell.setBusy(true)
  try {
    return await consumeAgentStream(response, handlers)
  } finally {
    desktopShell.setBusy(false)
  }
}
