/**
 * 原油 LOF 持仓实时估值（HRV / Model B）—— 唯一逻辑源
 *
 * [2026-12-06 东哥拍板] 8000 持仓穿透页 与 8001 实盘下单页 共用本模块，
 * 消灭此前"三份复制品"：8000 HoldingAnalysis.vue、8001 OilHrvCard.vue、
 * 8001 OilHrvDetailModal.vue 各写一份 perLotShares/contractMonthLabel，已出现漂移。
 *
 * 铁律：
 *  1. 本文件**只放纯函数与常量**——不 import vue、不碰 DOM、不发请求、不写库。
 *     这样 8001 跨工程引用（vite alias @lofarb）时零副作用。
 *  2. 数据唯一源仍是 8000 `/api/fund/{code}/holding-realtime` + `/hedge-exposure`，
 *     两边只是展示层复用，口径不可能再分叉。
 *  3. 命名以 8000 既有实现为准（perLotShares / lofSrcLabel / mixedValuation…），
 *     8001 侧的旧名 lofSharesPerLot / sharesForMclOf 收敛到 perLotShares / sharesForMcl。
 */

/** 单合约（或印度单 HRV 顶层）估值对象的最小字段集，其余字段透传不校验 */
export interface HrvContract {
  hrv?: number | null
  valid_weight_sum?: number | null
  cl_now?: number | null
  fx_now?: number | null
  /** 基准日汇率（今日中间价缺失时后端 fx_status='today_mid_missing'，份数反算退它） */
  fx_point?: number | null
  lof_price?: number | null
  lof_price_source?: string | null
  realtime_premium?: number | null
  base_date?: string | null
  freeze_trade_date?: string | null
  base_nav?: number | null
  cl_time?: string | null
  freeze_points?: Record<string, { price?: number | string; trade_date?: string }> | null
  /** BZ（Brent 近月连续）冻点：不分合约月，仅 Brent 腿（BNO/BRNT/BRNG）HRV 分母用；
   *  本机未同步 / 基准日早于 BZ 采样启用（2026-11-30）时为 null，前端显 - 不代填 CL */
  bz_freeze_points?: Record<string, { price?: number | string; trade_date?: string }> | null
  bz_symbol?: string | null
  bz_note?: string | null
  [k: string]: any
}

/** 三只原油 LOF 与赎回费（东哥 2026-09-18 定：160723/501018=0.5%、161129=0.365%）
 *  只呈报数值，不标"最优"、不标绿底 —— 选标由东哥自行判断。 */
export const OIL_FUNDS = [
  { code: '160723', name: '嘉实原油', redeemFee: 0.005 },
  { code: '161129', name: '易方达原油', redeemFee: 0.00365 },
  { code: '501018', name: '南方原油', redeemFee: 0.005 },
] as const

/** 印度基金判定：后端返回顶层 hrv/lof_price 等（valuation_kind='india'），无 CL 合约月结构 */
export function isIndiaValuation(valuation: any): boolean {
  return valuation?.valuation_kind === 'india'
}

/** 合约 key 列表，按 YYMM 数值排序（2611/2612/2701），保证展示顺序稳定 */
export function contractKeysOf(valuation: any): string[] {
  const ks = Object.keys(valuation?.contracts || {})
  return ks.sort((a, b) => parseInt(a, 10) - parseInt(b, 10))
}

/**
 * 取某合约的估值对象。
 * 印度基金：单一 HRV，直接把 valuation 顶层当合约用（东哥 2026-11-28 定）。
 */
export function cDataOf(valuation: any, isIndia: boolean, contract: string): HrvContract | null {
  if (isIndia) return valuation || null
  return valuation?.contracts?.[contract] || null
}

/** 首个合约（基础数据条 / 弹窗标题现价都取它） */
export function firstContractOf(valuation: any, isIndia: boolean): HrvContract | null {
  if (isIndia) return valuation || null
  const ks = contractKeysOf(valuation)
  return ks.length ? cDataOf(valuation, false, ks[0]) : null
}

/** 非选中合约列表（灰字副行显示） */
export function otherContractsOf(shown: string[], selected: string): string[] {
  return (shown || []).filter((c) => c !== selected)
}

/** YYMM → 可读月份，如 '2610'→'10月'、'2701'→'1月' */
export function contractMonthLabel(yymm: string): string {
  if (!yymm || yymm.length < 4) return yymm
  return `${parseInt(yymm.slice(2), 10)}月`
}

/** 小数 → 百分比文本（realtime_premium 是小数，如 -0.0123 → '-1.230%'） */
export function pctText(v: any, d = 3): string {
  return v != null ? (Number(v) * 100).toFixed(d) + '%' : '-'
}

/**
 * LOF 价格来源标签。非交易时段腾讯返回的是最近收盘价，
 * 必须区分标"昨收"/"收盘(今日)"，避免把昨收误显成实时误导决策（AI-2026-09-23）。
 */
export function lofSrcLabel(src: string | null | undefined): string {
  if (!src) return ''
  if (src === 'close') return '收盘(盘后)'
  if (src === '昨收') return '昨收'
  if (src === '收盘') return '收盘(今日)'
  return src.replace('realtime:', '')
}

/** 弹窗标题里的「· 现价 x.xxx（来源）」段；无 lof_price 返回 null 不渲染 */
export function modalPriceSegOf(first: HrvContract | null): { price: string; src: string } | null {
  if (first?.lof_price == null) return null
  return { price: Number(first.lof_price).toFixed(3), src: lofSrcLabel(first.lof_price_source) }
}

/**
 * 每 1 手 MCL → 应买 LOF 份数 = 100桶 × CL实时价 × 汇率 ÷ (实时估值 × β)
 *
 * [2026-12-06 修复] 汇率必须与 hrv 分母同口径，否则整列空白：
 *   后端 hrv = base_nav × (1 + total_change)，其中 total_change 含 r_fx_rt = fx_now/fx_point − 1。
 *   - fx_now 有值（fx_status='ok'）⇒ hrv 已含汇率变动 ⇒ 分子用 fx_now（原行为不变）
 *   - fx_now 缺失（fx_status='today_mid_missing'，周末 / DB 未刷今日 usd_cny_mid）⇒
 *     后端强制 r_fx_rt=0、hrv 不含汇率变动 ⇒ 分子必须退基准日汇率 fx_point
 *     （若仍要求 fx_now，周末"每手MCL→份数"整列显示 `-`，东哥 2026-12-06 报障）。
 * 缺任一必需输入返回 null（宁缺毋假，不兜底猜）。
 */
export function perLotShares(c: HrvContract | null | undefined): number | null {
  if (!c || c.hrv == null || c.valid_weight_sum == null || c.valid_weight_sum <= 0) return null
  const cl = c.cl_now
  const fxNow = c.fx_now != null && Number(c.fx_now) > 0 ? Number(c.fx_now) : null
  const fxPoint = c.fx_point != null && Number(c.fx_point) > 0 ? Number(c.fx_point) : null
  const fx = fxNow ?? fxPoint
  if (cl == null || Number(cl) <= 0 || fx == null) return null
  return Math.round((100 * Number(cl) * fx) / (c.hrv * c.valid_weight_sum))
}

/** N 手 MCL → 份数 */
export function sharesForMcl(c: HrvContract | null | undefined, lots: number): number | null {
  const one = perLotShares(c)
  return one != null ? one * lots : null
}

/** Brent 同月 CL 合约集合（从穿透配置派生，用于对比表标注跨品种对冲） */
export function brentMonthSetOf(hedgeExposure: any): Set<string> {
  return new Set(((hedgeExposure?.brent?.months || []) as any[]).map((m) => m.month as string))
}

/**
 * 混合估值（WTI 动态加权）：V_mix = Σ(weights[i]% × hrv(months[i]))
 * 用进阶对冲方案的真实月份占比，抹平"单月估值 vs 基金真实混合持仓"的基差残余。
 * 仅当 hedge_plan 存在且每个月都能取到 hrv 时返回，否则 null（不兜底）。
 */
export function mixedValuationOf(
  hedgeExposure: any,
  getContract: (k: string) => HrvContract | null,
): number | null {
  const hp = hedgeExposure?.hedge_plan
  if (!hp || !hp.months || !hp.weights || hp.months.length !== hp.weights.length) return null
  let sum = 0
  for (let i = 0; i < hp.months.length; i++) {
    const c = getContract(hp.months[i])
    if (!c || c.hrv == null) return null
    sum += (hp.weights[i] / 100) * c.hrv
  }
  return sum
}

/** 混合估值对应的实时持仓溢价（分子用同一 LOF 市价，与三合约行同口径） */
export function mixedPremiumOf(mixed: number | null, lofPrice: number | null | undefined): number | null {
  if (mixed == null) return null
  if (lofPrice == null || lofPrice <= 0) return null
  return lofPrice / mixed - 1
}

/**
 * 净折溢价（东哥 2026-09-28 定口径·终2）—— 两条路各算各的，用不上的那支留空：
 *   · 溢价 > 0 → 场内卖出：本列【留空】（与赎回费无关，看左侧溢价列即可）
 *   · 溢价 < 0 → 场内买入 → 赎回：net = |溢价| − 赎回费
 * 赎回费在程序里是【正数】。不做排序推荐、不标"最优"。
 */
export function cmpNet(row: { data?: HrvContract | null; redeemFee: number } | null | undefined): number | null {
  const p = row?.data?.realtime_premium
  if (p == null) return null
  return p > 0 ? null : Math.abs(p) - row!.redeemFee
}

/** —— 三基金横评展示 helper（吸收 TS 断言噪音）—— */
export const cmpBeta = (c: HrvContract | null | undefined) =>
  c?.valid_weight_sum != null ? (c.valid_weight_sum * 100).toFixed(2) + '%' : '-'
export const cmpNav = (c: HrvContract | null | undefined) =>
  c?.hrv != null ? Number(c.hrv).toFixed(4) : '-'
export const cmpPremium = (c: HrvContract | null | undefined) =>
  c?.realtime_premium != null ? (c.realtime_premium * 100).toFixed(3) + '%' : '-'
export const cmpPrice = (c: HrvContract | null | undefined) =>
  c?.lof_price != null ? Number(c.lof_price).toFixed(3) : '-'
export const cmpPriceSrc = (c: HrvContract | null | undefined) => lofSrcLabel(c?.lof_price_source)
export const cmpShares = (c: HrvContract | null | undefined) => {
  const s = perLotShares(c)
  return s != null ? s.toLocaleString() : '-'
}
export const cmpNetLabel = (row: { data?: HrvContract | null; redeemFee: number } | null | undefined) => {
  const n = cmpNet(row)
  return n != null ? (n * 100).toFixed(3) + '%' : '-'
}

/** 溢价正负 → 颜色（中国习惯：正=红、负=绿；缺失用默认深色） */
export function premiumColor(v: number | null | undefined, fallback = '#1e293b'): string {
  if (v == null) return fallback
  return v >= 0 ? '#dc2626' : '#16a34a'
}
