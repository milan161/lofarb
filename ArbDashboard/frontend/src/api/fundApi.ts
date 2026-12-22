/**
 * 基金数据 API
 */
import client from './client'

/** 看板统一数据 */
export function getDashboard(
  params?: { watchlist?: string; category?: string },
  signal?: AbortSignal
) {
  return client.get('/api/dashboard', { params, signal })
}

/** 基金历史对账数据 */
export function getFundHistory(code: string) {
  return client.get(`/api/fund/${code}/history`)
}

/** [2026-12-06 东哥拍板] 详情页实时折价曲线单帧快照：砸单口径（LOF卖一/Safe−1、LOF买一/Peg−1） */
export function getRtPremiumTick(code: string) {
  return client.get(`/api/fund/${code}/rt_premium_tick`)
}

/** [2026-12-07 东哥拍板] 商品基金历史折价曲线回放（最近交易日分钟快照，实时无数据时用） */
export function getHistoryCurve(code: string) {
  return client.get(`/api/fund/${code}/history_curve`)
}

/** [2026-12-06 东哥拍板] 持仓穿透页实时折价曲线单帧快照：砸单口径、分母=HRV（新浪 CL 批量取价） */
export function getHoldingRtTick(code: string, contract: string = '') {
  return client.get(`/api/fund/${code}/holding_rt_tick${contract ? `?contract=${contract}` : ''}`)
}

/** [AI-2026-08-04] 单基金「核对静态估值」：补采近 days 个交易日价格/净值（级联底层ETF日价）并重算静态估值 */
export function reconcileStaticVal(code: string, days: number = 10) {
  return client.post(`/api/fund/${code}/reconcile_static_val?days=${days}`)
}

/** 动态基金分类（主看板 TAB 用） */
export function getCategories() {
  return client.get('/api/config/categories')
}

/** 基金分时数据（曲线图用，支持多日） */
export function getFundIntraday(code: string, date?: string, days?: number) {
  return client.get(`/api/fund/${code}/intraday`, { params: { date, days } })
}

/** [2026-12-08 东哥拍板] 详情页两条曲线统一读 ARM 分钟点（后端按基金类型组装口径，内置盘中按需同步）
 *  curve='woody'（图1详情弹窗，四只穿透基金走 USO/INDA）/'holding'（图2持仓穿透，默认 HRV） */
export function getMinuteCurve(code: string, days: number = 1, curve: 'woody' | 'holding' = 'holding') {
  return client.get(`/api/fund/${code}/minute_curve`, { params: { days, curve }, headers: { 'Cache-Control': 'no-cache' } })
}

/** 基金篮子权重 */
export function getFundBasket(code: string) {
  return client.get(`/api/fund/${code}/basket`)
}

/** [2026-12-16 东哥定] QDII日本日频套利机会面板（表观溢价/误差/底层偏离/真实溢价 + 5/10/20 日分位） */
export function getJapanOpportunity(code: string, days: number = 40) {
  return client.get(`/api/fund/${code}/japan_opportunity`, { params: { days }, headers: { 'Cache-Control': 'no-cache' } })
}

/** 基金估值元数据（深度分析页用） */
export function getFundValuationMeta(code: string) {
  return client.get(`/api/fund/${code}/valuation_meta`)
}

/** 季报持仓分析：可用报告期列表 */
export function getFundHoldingPeriods(code: string) {
  return client.get(`/api/fund/${code}/holding-periods`)
}

/** 季报持仓分析：某报告期持仓明细、地区分布、变动 */
export function getFundHoldings(code: string, period: string) {
  return client.get(`/api/fund/${code}/holdings`, { params: { period } })
}

/** 季报持仓分析：季报持仓法实时估值 */
export function getFundHoldingValuation(code: string, period: string) {
  return client.get(`/api/fund/${code}/holding-valuation`, { params: { period } })
}

/** 季报持仓分析：持仓静态估值核心列（读本地缓存 holding_static_val，B方案）
 *  [2026-12-02 东哥需求] 加 no-cache + 时间戳：此前浏览器缓存旧 GET 响应，
 *  后端补了 hrv_bz 字段后页面仍显示空，必须硬刷新才出 ⇒ 根治缓存。 */
export function getFundHoldingRecalc(code: string, period: string = '2026H1', start: string = '2026-07-01') {
  return client.get(`/api/fund/${code}/holding-recalc`, {
    params: { period, start, _: Date.now() },
    headers: { 'Cache-Control': 'no-cache', Pragma: 'no-cache', Expires: '0' },
  })
}

/** 季报持仓分析：持仓静态估值全量诊断（etf_prices/fill_warning/note，按需从 ARM 取） */
export function getFundHoldingRecalcDetail(code: string, period: string = '2026H1', start: string = '2026-07-01') {
  return client.get(`/api/fund/${code}/holding-recalc-detail`, {
    params: { period, start, _: Date.now() },
    headers: { 'Cache-Control': 'no-cache', Pragma: 'no-cache', Expires: '0' },
  })
}

/** [2026-12-13] 对冲备忘录：读 hedge_beta_daily 逐日留痕（空单月/β/份手） */
export function getFundHedgeBeta(code: string, limit: number = 60) {
  return client.get(`/api/fund/${code}/hedge-beta`, {
    params: { limit, _: Date.now() },
    headers: { 'Cache-Control': 'no-cache', Pragma: 'no-cache', Expires: '0' },
  })
}

/** B方案：手动触发 本地←ARM 拉取原油三基金 holding_static_val */
export function syncOilStatic(code: string) {
  return client.post(`/api/fund/${code}/sync-oil-static`)
}

/** 季报持仓分析：持仓实时估值（Model B，季报持仓法 + CL 期货实时价） */
export function getFundHoldingRealtime(code: string) {
  return client.get(`/api/fund/${code}/holding-realtime`)
}

/** 对冲穿透：底层 ETF 实际持有合约月 + 归一化 CL 对冲分布（对冲页表1/表2） */
export function getFundHedgeExposure(code: string) {
  return client.get(`/api/fund/${code}/hedge-exposure`)
}

/** 从 ARM 拉 CL 冻结价到本地（盘前手动触发一次即可） */
export function syncFuturesFreeze() {
  return client.post(`/api/fund/sync-freeze`)
}

/** 从 ARM 拉美股/伦敦/港股 ETF 日 K（usa_etf_daily_prices）全表到本地（手动触发） */
export function syncUsaEtf() {
  return client.post(`/api/fund/sync-usa-etf`)
}

// [AI-2026-09-24 东哥需求] ARM 美股价新鲜度检测（只读）：ARM 是否已抓到新浪口径的最新美股收盘日
export function getOilPriceFreshness() {
  return client.get(`/api/fund/oil-price-freshness`)
}

// [AI-2026-09-24 东哥需求] 一键闭环：本地重抓新浪 → 推 ARM → ARM 重算 → 拉回本地
export function refetchOilPrices() {
  return client.post(`/api/fund/oil-refetch-prices`)
}

// [AI-2026-11-21 东哥需求] 季报更新一键闭环：检测最新未入库季报 → 下载解析入库 → 推 ARM → 重算 hsv → 拉回
export function refreshQuarterly(code: string) {
  return client.post(`/api/oil_quarter/refresh?code=${code}`)
}

/** 市场概览（汇率、活跃数据源、统计） */
export function getMarketOverview() {
  return client.get('/api/market/overview')
}

/** 单只标的实时行情 */
export function getRealtimeQuote(code: string) {
  return client.get(`/api/market/realtime/${code}`)
}

/** 历史净值 */
export function getHistoricalNav(code: string, startDate?: string) {
  return client.get(`/api/market/historical/nav/${code}`, { params: { start_date: startDate } })
}

/** 历史价格 */
export function getHistoricalPrice(code: string, startDate?: string) {
  return client.get(`/api/market/historical/price/${code}`, { params: { start_date: startDate } })
}

/** 债券ETF - 设置手动BP覆盖 */
export function postBpOverride(code: string, bp7y: number, bp10y: number) {
  return client.post('/api/bond/bp-override', { code, bp_7y: bp7y, bp_10y: bp10y })
}

/** 债券ETF - 获取今日BP覆盖 */
export function getBpOverride(code: string) {
  return client.get('/api/bond/bp-override', { params: { code } })
}

/** 债券ETF - 清除BP覆盖 */
export function clearBpOverride(code: string) {
  return client.post('/api/bond/bp-override/clear', { code })
}

/** 白银比价数据（161226 沪银/SI 比价） */
export function getSilverRatio() {
  return client.get('/api/silver/ratio')
}

/** 底层资产穿透分析 */
export function getFundPenetration(code: string, period: string) {
  return client.get(`/api/penetration/${code}/${period}`)
}

// [2026-11-28 东哥定] 自研 india 估值 API 已废弃：164824 走统一 getFundHoldingRealtime
// （后端按 holding_kind 分支），季报持仓走通用 getFundHoldings，不再有独立 india 端点。

/**
 * [AI-2026-08-05] 单基金实时估值封装入口（ETF/篮子），包后端 analyze_realtime。
 * 供沙盘估值计算器 / LazyMode 统一走 canonical 引擎。
 */
export function getRealtimeCalc(params: {
  code: string
  lof_price?: number
  fx?: number
  etfs?: string
  lof_qty?: number
}) {
  return client.get('/api/funds/realtime_calc', { params })
}

/** [2026-12-22 东哥拍板] 成分 ETF 分红事件 + 同步器健康状态（持仓穿透入口页横幅） */
export function getDividendStatus(days = 45) {
  return client.get('/api/dividends/status', { params: { days } })
}
