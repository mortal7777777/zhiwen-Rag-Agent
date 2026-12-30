/** 会话进程登记 API（桌面本地终端上报 / 待通知横幅 / 会话运行态）。 */
import client from './client.js'

/** 登记终端进程（幂等 upsert：同 id 再次登记恢复 running）。 */
export const registerSessionProcess = (payload) =>
  client.post('/session-processes', payload, { timeout: 4000 }).then((res) => res.data)

/** 批量追加输出（单次 ≤32KB；服务端保留 2MB 尾部）。 */
export const appendSessionProcessOutput = (id, chunk, seq) =>
  client
    .post(
      `/session-processes/${encodeURIComponent(id)}/output`,
      { chunk, seq },
      { timeout: 4000 },
    )
    .then((res) => res.data)

/** 写入终态（幂等，首个终态生效）。 */
export const finishSessionProcess = (id, payload) =>
  client
    .post(`/session-processes/${encodeURIComponent(id)}/finish`, payload, {
      timeout: 4000,
    })
    .then((res) => res.data)

/** 启动对账：把非当前实例/不在存活列表的 terminal running 行标 interrupted。 */
export const reconcileSessionProcesses = (payload) =>
  client
    .post('/session-processes/reconcile', payload, { timeout: 6000 })
    .then((res) => res.data)

/** 查询会话进程（conv_id / status / pending=1）。 */
export const listSessionProcesses = (params = {}) =>
  client
    .get('/session-processes', { params, timeout: 8000 })
    .then((res) => res.data)

/** 按会话分组的运行中进程（本地终端 + 后端 bash_bg）。 */
export const getRunningSessionProcesses = () =>
  client.get('/session-processes/running').then((res) => res.data)

/** 用户忽略待处理通知。 */
export const dismissSessionProcess = (id) =>
  client
    .post(`/session-processes/${encodeURIComponent(id)}/dismiss`)
    .then((res) => res.data)

/** 已随消息告知模型（标记 delivered，避免 D 块重复注入）。 */
export const deliverSessionProcess = (id) =>
  client
    .post(`/session-processes/${encodeURIComponent(id)}/deliver`)
    .then((res) => res.data)

/** 中断匹配的运行中进程（按会话/ids），并终止后端后台任务。 */
export const interruptSessionProcesses = (payload) =>
  client
    .post('/session-processes/interrupt', payload, { timeout: 6000 })
    .then((res) => res.data)
