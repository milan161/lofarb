/**
 * 系统 API
 */
import client from './client'

/** 系统运行里程碑日志 */
export function getMilestones() {
  return client.get('/api/system/milestones')
}

/** 重新连接 IB */
export function reconnectIB() {
  return client.post('/api/system/reconnect_ib')
}

/** 重启国内行情引擎 */
export function reconnectEngine() {
  return client.post('/api/system/reconnect_engine')
}

/** 重连通达信 */
export function reconnectTdx() {
  return client.post('/api/system/reconnect_tdx')
}

/** 重连银河QMT */
export function reconnectGalaxy() {
  return client.post('/api/system/reconnect_galaxy')
}

/** 重连国金QMT */
export function reconnectGuojin() {
  return client.post('/api/system/reconnect_guojin')
}

/** 重连富途 */
export function reconnectFutu() {
  return client.post('/api/system/reconnect_futu')
}

/** 触发后台任务（011/012 等） */
export function triggerTask(task: string) {
  return client.post(`/api/system/trigger/${task}`)
}

/** 获取净值更新状态 */
export function getNavStatus() {
  return client.get('/api/system/nav-status')
}

/** 获取数据同步状态（Woody/汇率/期货/份额） */
export function getDataStatus() {
  return client.get('/api/system/data-status')
}

/** [2026-12-19 东哥拍板] 启动门禁清单（客户端探活 + 今日数据实时查库） */
export function getStartupReadiness() {
  return client.get('/api/system/startup-readiness')
}

/** 启动门禁页手动按钮：action = 'morning'（重跑清晨刷新）| 'pull_arm'（立即从 ARM 拉 hsv/冻结价） */
export function startupAction(action: 'morning' | 'pull_arm') {
  return client.post('/api/system/startup-action', { action })
}

/** 获取交易账号列表 */
export function getAccounts() {
  return client.get('/api/system/accounts')
}

/** 保存交易账号列表 */
export function saveAccounts(accounts: Record<string, string>) {
  return client.post('/api/system/accounts', { accounts })
}
