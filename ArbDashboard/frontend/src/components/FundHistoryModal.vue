<template>
  <!-- 历史记录弹窗（静态估值）：2026-10-07 从 Dashboard.vue 抽为共享组件，
       主看板与实时估值页（TradeWorkbench → LazyMode/Analysis）共用，逻辑与样式保持一致 -->
  <n-modal :show="show" preset="card" :title="modalTitle" style="width: 96vw; max-width: 96vw; height: 90vh;" @update:show="(v: boolean) => emit('update:show', v)">
    <div class="history-modal-body">
      <n-tabs v-model:value="historyView" type="segment" size="small" style="margin-bottom: 10px;">
        <!-- [AI-2026-10-08 东哥拍板] TAB 名随内容改：表已换成带实时价的持仓表 -->
        <!-- [AI-2026-10-12 重做] tab 文案「持仓估值」→「模拟持仓估值」；[2026-12-06 东哥拍板] →「woody估值」（与持仓穿透页区分，避免歧义） -->
        <n-tab-pane name="detail" tab="woody估值" />
        <n-tab-pane name="error" tab="历史误差" />
      </n-tabs>

      <!-- 视图A：基金详情 -->
      <div v-if="historyView === 'detail'">
        <!-- 估值基准日提示：= 静态估值公式所用基准净值日期（≠T，T是实盘交易日） -->
        <div class="hd-tbar" v-if="baseDateLabel">估值基准日 <b>{{ baseDateLabel }}</b></div>
        <!-- 基础信息条：复现主看板该行关键字段 -->
        <div class="hd-baseinfo" v-if="fundRow">
          <div class="hd-bi-cell"><span class="hd-bi-k">现价</span><span class="hd-bi-v">{{ fmtPrice(curPrice(fundRow)) }}</span></div>
          <div class="hd-bi-cell"><span class="hd-bi-k">涨跌</span><span class="hd-bi-v" :style="{ color: priceColor(fundRow.chg ?? 0) }">{{ fmtChg(fundRow.chg) }}</span></div>
          <div class="hd-bi-cell"><span class="hd-bi-k">成交额</span><span class="hd-bi-v">{{ fmtAmount(fundRow.amount) }}</span></div>
          <div class="hd-bi-cell"><span class="hd-bi-k">{{ navLabel }}</span><span class="hd-bi-v">{{ fmtVal(fundRow.nav) }}</span></div>
          <div class="hd-bi-cell"><span class="hd-bi-k">{{ valLabel }}</span><span class="hd-bi-v">{{ fmtVal(fundRow.static_val) }}</span></div>
          <div class="hd-bi-cell"><span class="hd-bi-k">{{ premLabel }}</span><span class="hd-bi-v" :style="{ color: priceColor(fundRow.static_premium ?? 0) }">{{ fmtPrem(fundRow.static_premium) }}</span></div>
          <div class="hd-bi-cell"><span class="hd-bi-k">{{ rtValLabel }}</span><span class="hd-bi-v">{{ fmtVal(fundRow.rt_val) }}</span></div>
          <div class="hd-bi-cell"><span class="hd-bi-k">{{ rtPremLabel }}</span><span class="hd-bi-v" :style="{ color: priceColor(fundRow.rt_premium ?? 0) }">{{ fmtPrem(fundRow.rt_premium) }}</span></div>
          <!-- 汇率组：并入同一行，竖线分隔、间距加大 -->
          <div class="hd-bi-fx" v-if="!isCashManagementFund && fxRows.length">
            <span class="hd-fx-label">汇率 · {{ fxCcyText }}</span>
            <div class="hd-fx-cell" v-for="fx in fxRows" :key="fx.tag">
              <span class="hd-fx-tag">{{ fx.tag }}</span>
              <span class="hd-fx-val">{{ fx.rate }}</span>
              <span class="hd-fx-chg" :style="{ color: priceColor(fx.chg) }">{{ fx.chgTxt }}</span>
            </div>
          </div>
        </div>

        <!-- [2026-12-06 东哥拍板] 实时折价曲线（砸单口径）：3 条线 = LOF价格 / 砸单开仓(卖一/Safe−1) / 砸单平仓(买一/Peg−1)。
             [2026-12-07 东哥拍板] 商品(161226/159985) 改画参考/官方口径：3 条线 = LOF价格 / 参考溢价 / 官方溢价。
             商品跟国内期货、无 ETF 双档盘口，Safe/Peg 恒空 ⇒ 直接用主看板两条溢价线，一眼看蓝黑差判套利。
             无 Smart 线（Smart 两条在 8001 实盘页）。弹窗打开期间 15s 轮询，关窗即停。 -->
        <div class="hd-rt-curve">
          <div class="hd-rt-head">
            <span class="hd-rt-title">{{ curveTitle }}</span>
            <span class="hd-rt-sub">{{ curveSub }}</span>
          </div>
          <v-chart v-if="chartTicks.length" class="hd-rt-chart" :option="rtChartOption" autoresize />
          <div v-else class="hd-rt-empty">等待数据（盘中 15s 刷新，盘后/休市无实时点）</div>
        </div>

        <!-- woody实时估值（2026-10-08 东哥拍板：替换原「估值明细」表；[2026-12-06 东哥拍板] 标题「持仓实时估值」→「woody实时估值」，
             本页两处称呼统一指向 woody 范畴（表1 套利看板），与持仓穿透页的季报持仓实时估值划清界限。
             数据源 = useValuationCalculator.holdingRows（valuation_meta 现成字段，含 realtime_quotes），
             表格 = 共享组件 RtHoldingTable，与「实时估值」页那张表**同一个组件**（格式/配色永不走偏）。
             [AI-2026-10-12 重做] hint 分子「实时价」→「实时成交价」（旧 dist 逐字，与组件默认一致）。 -->
        <RtHoldingTable
          :rows="rtHoldingRows"
          title="woody实时估值"
          hint="盘中涨跌 = 实时成交价 ÷ T-1收盘 − 1 · 估值影响 = 占比 × 盘中涨跌"
          show-empty
        />

        <!-- 估值算法：直接展示公式（不折叠，单行紧凑）
             [AI-2026-10-12 重做] 硬编码静态串 → algoFormula computed（商品/QDII日本/其他三元分支，旧 dist 逐字） -->
        <div class="hd-algo">
          <span class="hd-algo-title">估值算法</span>
          <span class="hd-algo-body">{{ algoFormula }}</span>
        </div>

        <!-- [AI-2026-10-07 方案A·东哥拍板] 补采=应急入口，收进维护折叠，平时不挡眼 -->
        <n-collapse style="margin-top: 12px;">
          <n-collapse-item title="维护 · 补采历史并重算静态估值（应急）" name="maint">
            <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap;">
              <n-button size="small" type="primary" :loading="reconciling" @click="reconcileStaticValHandler">核对静态估值（补采近10日+重算）</n-button>
              <span style="font-size: 12px; color: #6b7d70;">补采该基金历史价格/净值，并级联补底层ETF日价后重算静态估值；仅在自动采集缺数时使用</span>
            </div>
          </n-collapse-item>
        </n-collapse>
      </div>

      <!-- 视图B：历史误差（极简四列，每页15天） -->
      <div v-else>
        <!-- [AI-2026-10-12 重做 统一字体/表头] 历史误差表挂紧凑样式 class：行距对齐 RtHoldingTable 的 3px 8px 口径 -->
        <n-data-table
          class="hist-compact"
          :columns="errorColumns"
          :data="pagedErrorRows"
          size="small"
          bordered
          :row-props="errorRowProps"
          style="width: 100%;"
        />
        <div class="hd-error-foot">
          <n-pagination
            v-model:page="errorPage"
            :page-size="errorPageSize"
            :item-count="errorRows.length"
            :page-slot="7"
            size="small"
          />
          <span class="hd-note" style="margin: 0;">共 {{ errorRows.length }} 天 · 每页 {{ errorPageSize }} 天 · 点击任意一行 → 弹出该日各估值标的变动明细</span>
        </div>
      </div>
    </div>
  </n-modal>

  <!-- 视图B 行点击：某日各持仓股变动弹窗 -->
  <n-modal v-model:show="showDayModal" preset="card" :title="`估值标的变动 · ${dayDetailRow?.date || ''}`" style="width: 70vw; max-width: 900px;">
    <!-- [AI-2026-10-12 重做 统一字体/表头] 日明细弹窗表挂同一紧凑样式 class（scoped :deep，不外泄其他页面） -->
    <n-data-table v-if="dayDetailRow" class="hist-compact" :columns="dayHoldColumns" :data="dayHoldRows" size="small" bordered :row-key="(r: any) => r.sym" style="width: 100%;" />
  </n-modal>
</template>

<script setup lang="ts">
import { ref, computed, watch, onUnmounted, h } from 'vue'
import { storeToRefs } from 'pinia'
import { NModal, NTabs, NTabPane, NDataTable, NPagination, NButton, NCollapse, NCollapseItem, useMessage } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'
import { use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { LineChart } from 'echarts/charts'
import { TooltipComponent, GridComponent, LegendComponent } from 'echarts/components'
import VChart from 'vue-echarts'
import { useFundStore } from '../store'
import { formatPrice, formatValuation, formatPremium, formatVolume, priceColor, shortDate } from '../utils'
import { reconcileStaticVal, getRtPremiumTick, getHistoryCurve } from '../api'
import { useValuationCalculator } from '../composables/useValuationCalculator'
// [AI-2026-10-08] 持仓实时价表 = 与「实时估值」页同一个组件（格式/配色/排版唯一来源）
import { RtHoldingTable } from './shared'

use([CanvasRenderer, LineChart, TooltipComponent, GridComponent, LegendComponent])

const props = defineProps<{
  show: boolean
  fundCode: string
  /** 可选：主看板行（含 price/nav/static_val/rt_val 等全量字段）。
   *  实时估值页等无看板行的场景可传 {fund_code, fund_name}，组件内部会尝试从
   *  看板 store 查找完整行并用历史行兜底，缺的字段显示 '-'。 */
  fund?: any
}>()

const emit = defineEmits<{
  (e: 'update:show', v: boolean): void
}>()

const fundStore = useFundStore()
const message = useMessage()
const { fundHistory, fundHistoryToday, fundHistoryTradingToday, tableData } = storeToRefs(fundStore)

// [AI-2026-08-03] 「现价」优先显示盘中 LOF 实时价(realtime_price)，非交易时段回退收盘价。
const curPrice = (row: any): number => {
  const rp = row?.realtime_price
  if (rp && rp > 0) return rp
  return row?.price || 0
}

// 基金行解析：优先用调用方传入的完整行；否则从看板 store 查找，再用历史首行补 nav/static_val。
const fundRow = computed<any>(() => {
  if (props.fund && props.fund.price != null) return props.fund
  const board = (tableData.value || []).find((r: any) => r.fund_code === props.fundCode)
  const hist: any = (fundHistory.value || [])[0] || {}
  const merged: any = { ...(board || {}), ...(props.fund || {}), fund_code: props.fundCode }
  if ((merged.nav == null) && hist.nav != null) merged.nav = hist.nav
  if ((merged.static_val == null) && hist.static_val != null) merged.static_val = hist.static_val
  if ((merged.static_premium == null) && hist.static_premium != null) merged.static_premium = hist.static_premium
  return merged
})

const modalTitle = computed(() => {
  const name = fundRow.value?.fund_name ? ` - ${fundRow.value.fund_name}` : ''
  // [AI-2026-10-08 东哥拍板] 「[历史记录]」→「基金详情」（这已不是纯历史表，含实时持仓）
  return `[基金详情] ${props.fundCode}${name}`
})

const isCashManagementFund = computed(() => {
  return ['511880', '511360', '511520'].includes(props.fundCode)
})

// [AI-2026-10-06] 历史弹窗重构：视图A(基金详情) / 视图B(历史误差) 两视图切换
const historyView = ref<'detail' | 'error'>('detail')
const showDayModal = ref(false)
const dayDetailRow = ref<any>(null)
// 详情视图本地格式化助手（复用 utils 已有 formatter）
const fmtPrice = (v: any) => (v == null ? '-' : formatPrice(v))
// [AI-2026-10-07 东哥要求] 顶部信息条 净值/估值/实时估值 保留 4 位小数
const fmtVal = (v: any) => (v == null ? '-' : formatValuation(v))
const fmtPrem = (v: any) => (v == null ? '-' : formatPremium(v))
const fmtChg = (v: any) => (v == null ? '-' : (v >= 0 ? '+' : '') + Number(v).toFixed(2) + '%')
const fmtAmount = (v: any) => (v == null ? '-' : formatVolume(v))

// [AI-2026-10-07] 估值来源持仓：以基金配置 valuation_portfolio + 跟踪指数 related_index 为权威，
// 不再扫描历史行 *_price 键（指数法基金无篮子→空白/错显、且会串显其它基金标的）。
// 指数行取 index_close/index_pct（跟踪指数点位与日涨跌），参考ETF行取 {sym}_price/{sym}_price_chg
// （篮子基金有值，指数法基金为 '-'）。即：指数占 100% 为估值基准，ETF 作参考，符合 woody 口径。
const holdingSource = computed<any[]>(() => {
  const rows = fundHistory.value || []
  const r0 = rows[0] || {}
  const vp: any[] = Array.isArray(r0.valuation_portfolio) ? r0.valuation_portfolio : []
  const relIdx: string = (r0.related_index && r0.related_index !== '-') ? String(r0.related_index) : ''
  const out: any[] = []
  if (relIdx) {
    out.push({
      sym: relIdx,
      weight: 100,
      kind: '指数',
      t_price: r0.index_close ?? null,
      t_chg: r0.index_pct ?? null,
    })
  }
  for (const item of vp) {
    const s = item?.symbol || ''
    if (!s || s === relIdx) continue
    out.push({
      sym: s,
      weight: item.weight ?? null,
      kind: '参考',
      t_price: r0[`${s}_price`] ?? null,
      t_chg: r0[`${s}_price_chg`] ?? null,
    })
  }
  return out
})
// [AI-2026-10-08 东哥拍板] 「估值明细」→「持仓实时估值」
// 数据源不复用本文件原有的 fundHistory 派生（那是 T 日收盘口径、盘中不跳动），
// 改为复用 useValuationCalculator.holdingRows —— 与「实时估值」页同一 composable，
// 其 rt 来自 valuation_meta.realtime_quotes（LOFarb 从 IB/FUTU 读），
// ⇒ 盘中跳动，且两处口径必然一致。
// [AI-2026-10-08 东哥二次拍板] 表格**格式/颜色/字体/排版**也要与实时估值页完全一致
//   ⇒ 不再自建 n-data-table（那是另一套视觉语言），直接用共享组件 RtHoldingTable，
//      与 ValuationCalculator.vue 共用同一实现 ⇒ 以后改样式只改一处，不会漂移。
const vc = useValuationCalculator()
const rtHoldingRows = computed<any[]>(() => {
  if (!props.fundCode) return []
  if (vc.fundCode.value !== props.fundCode) {
    vc.fundCode.value = props.fundCode
    vc.fetchValuationMeta()
  }
  return vc.holdingRows.value as any[]
})

// [AI-2026-10-12 重做] 估值算法公式三元分支（旧 dist 逐字）：商品(或 valuation_method=futures) / QDII日本 / 其他。
// category 看板行优先、valuation_meta.fund_config 兜底；method 取 fund_config.valuation_method；
// else 分支 = 原 L50 硬编码静态公式原文，逐字保留。
const algoFormula = computed(() => {
  const cat = String(fundRow.value?.category || vc.meta.value?.fund_config?.category || '')
  const method = String(vc.meta.value?.fund_config?.valuation_method || '')
  if (cat === '商品' || method === 'futures') {
    return '参考估值 = 基准日净值 × ( 实时成交价 ÷ 昨结算价 )（收盘后分子用收盘价）；官方估值 = 基准日净值 × ( 当日VWAP ÷ 昨结算价 )（收盘后分子用当日结算价）'
  }
  if (cat === 'QDII日本') {
    return '参考估值 = 基准日净值 × ( 1 + 占净值 × ( NK期货实时 ÷ NK基准 × 日元 ÷ 日元基准 − 1 ) )；官方估值 = 基准日净值 × ( 1 + 占净值 × ( 日经225涨跌 × 日元汇率涨跌 − 1 ) )'
  }
  return '静态估值 = 基准日净值 × ( 1 + Σᵢ 占净值ᵢ × 人民币口径涨跌ᵢ )，其中 人民币口径涨跌ᵢ = ( 1 + 标的涨跌ᵢ ) × ( 1 + 汇率涨跌ᵢ ) − 1'
})

// [2026-12-07 东哥拍板] 商品特例基金（仅白银 161226 / 豆粕 159985，其他分类一律不动）：
//   · 溢价口径 = 同日价格 ÷ 同日净值 − 1（其他分类沿用 11-14 口径：价格 ÷ T-1净值 − 1）
//   · 结算价列 = AG0/M0 官方结算价（后端 history_and_meta.py 按 fund_code 注入）
// 按 fund_code 精确匹配，白银/豆粕同属「商品」，按 category 判断会错挂其它基金。
const isCommodityFund = computed(() => ['161226', '159985'].includes(props.fundCode))
// [2026-12-07 东哥需求] QDII日本 4 只日经225基金 → 最右「NKY价格」列。
//   ⚠️ NKY = N225 现货指数收盘价（静态估值用的价，woody 截图同口径），不是 NK 期货结算价。
//   按 fund_code 精确匹配：513800=TOPIX 走 TOPIX 现货，故不含；日本 5 只同属一类，按 category 会错挂。
const isJapanNkFund = computed(() => ['513000', '513520', '159866', '513880'].includes(props.fundCode))
// [2026-12-07 东哥拍板] QDII日本 全 5 只（含 513800 TOPIX）：溢价 = 本行价格 ÷ **本行净值** − 1（同日口径，与商品一致）。
//   按 fund_code 精确匹配，避免 category 在部分调用场景（实时估值页无看板行）缺失导致口径不一致。
const isJapanFund = computed(() => ['513000', '513520', '159866', '513880', '513800'].includes(props.fundCode))

// 视图B：历史误差四列（日期/净值/估值/误差），每页15天（东哥拍板 2026-10-07）
const errorPage = ref(1)
const errorPageSize = 15
// [AI-2026-10-07 修复] 必须 ...r 展开整行：点行弹窗（dayHoldRows）要从同一对象读 {sym}_price/_price_chg/_weight，
// 只留四列会导致弹窗全"-"（估值标的现由 valuation_portfolio/related_index 派生，故行对象须展开整行）
const errorRows = computed<any[]>(() => {
  const rows = (fundHistory.value || []).map((r: any) => ({
    ...r,
    date: r.date,
    nav: r.nav,
    val: r.static_val,
    err: (r.static_val != null && r.nav != null) ? r.static_val - r.nav : null
  }))
  // [2026-12-07 东哥拍板] 同日口径特例（商品 白银161226/豆粕159985 + QDII日本 全5只）：
  //   溢价 = 本行「价格」÷ **本行「净值」** − 1，同一天，不看 T-1 净值。
  //   其余分类保持 11-14 口径（本行价格 ÷ 下一行/T-1净值 − 1）。
  //   后端 SQL 是 ORDER BY date DESC（最新在前）⇒ rows[i+1] 是更早交易日。
  //   必须在这里基于整表算：表格分页每页 15 天，render 里看不到下一行。
  const sameDayNav = isCommodityFund.value || isJapanFund.value
  rows.forEach((r: any, i: number) => {
    const nav = sameDayNav ? r.nav : rows[i + 1]?.nav
    r.premium = (r.price != null && nav) ? (r.price / nav - 1) * 100 : null
  })
  return rows
})
const pagedErrorRows = computed(() => {
  const start = (errorPage.value - 1) * errorPageSize
  return errorRows.value.slice(start, start + errorPageSize)
})
watch(fundHistory, () => { errorPage.value = 1 })

// [2026-12-07 东哥需求] 详情页最右「结算价」列：后端按 date 从 futures_daily 注入
//   ag0_settle(161226→AG0) / m0_settle(159985→M0)，DB 权威、缺日显 '-'，不回填不兜底。
//   10-07 抽本组件时旧 Dashboard.historyColumns 的结算价列漏带，现补回。
const renderSettleCell = (v: any, chg: any) => {
  if (v == null) return h('span', { style: 'color: var(--co-neutral)' }, '-')
  const valStr = Number(v).toFixed(0)   // [2026-12-07 东哥] 期货结算价恒为整数，不带小数
  if (chg == null || chg === 0) return h('span', { class: 'num-cell' }, valStr)
  const color = chg > 0 ? 'var(--co-up)' : 'var(--co-down)'
  const chgStr = (chg > 0 ? '+' : '') + Number(chg).toFixed(2) + '%'
  return h('span', {}, [
    h('span', { class: 'num-cell' }, valStr),
    h('span', { style: `color: ${color}; font-size: 11px; margin-left: 3px;` }, chgStr)
  ])
}
const errorColumns = computed<DataTableColumns<any>>(() => [
  { title: '日期', key: 'date', width: 100, align: 'center', render: (r: any) => h('span', { class: 'num-cell' }, shortDate(r.date)) },
  // [AI-2026-11-14 东哥需求] 价格列：LOF 历史收盘价（后端 SQL 一直有查 h.price，此前未展示）
  { title: '价格', key: 'price', width: 110, align: 'center', render: (r: any) => h('span', { class: 'num-cell' }, formatValuation(r.price)) },
  // [AI-2026-10-07 东哥要求] 净值列保留 4 位小数（与估值列同精度）
  { title: '净值', key: 'nav', width: 120, align: 'center', render: (r: any) => h('span', { class: 'num-cell' }, formatValuation(r.nav)) },
  // [AI-2026-11-14 东哥需求] 溢价 = 本行价格 ÷ 上一交易日净值 − 1（在 errorRows 里基于整表算好）
  { title: '溢价', key: 'premium', width: 110, align: 'center', render: (r: any) => {
    if (r.premium == null) return h('span', { style: 'color: var(--co-neutral)' }, '-')
    const color = r.premium > 0 ? 'var(--co-up)' : (r.premium < 0 ? 'var(--co-down)' : 'var(--co-text)')
    return h('span', { style: `color:${color};font-weight:600;` }, (r.premium >= 0 ? '+' : '') + Number(r.premium).toFixed(2) + '%')
  } },
  { title: '估值', key: 'val', width: 120, align: 'center', render: (r: any) => h('span', { class: 'num-cell' }, formatValuation(r.val)) },
  { title: '误差', key: 'err', width: 110, align: 'center', render: (r: any) => {
    if (r.err == null) return h('span', { style: 'color: var(--co-neutral)' }, '-')
    const color = r.err > 0 ? 'var(--co-up)' : (r.err < 0 ? 'var(--co-down)' : 'var(--co-text)')
    return h('span', { style: `color:${color};font-weight:600;` }, (r.err >= 0 ? '+' : '') + Number(r.err).toFixed(4))
  } },
  // [AI-2026-10-07 东哥要求] 误差比例 = 误差 ÷ 净值，红正绿负，百分比 2 位小数
  { title: '误差比例', key: 'errPct', width: 110, align: 'center', render: (r: any) => {
    if (r.err == null || !r.nav) return h('span', { style: 'color: var(--co-neutral)' }, '-')
    const pct = (r.err / r.nav) * 100
    const color = pct > 0 ? 'var(--co-up)' : (pct < 0 ? 'var(--co-down)' : 'var(--co-text)')
    return h('span', { style: `color:${color};font-weight:600;` }, (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%')
  } },
  // [2026-12-07 东哥需求] 最右列「结算价」：白银 161226→AG0 / 豆粕 159985→M0
  ...(isCommodityFund.value ? [{
    title: '结算价', key: 'fut_settle', width: 130, align: 'center' as const,
    render: (r: any) => renderSettleCell(
      r.ag0_settle != null ? r.ag0_settle : r.m0_settle,
      r.ag0_settle != null ? r.ag0_settle_chg : r.m0_settle_chg
    )
  }] : []),
  // [2026-12-07 东哥需求] 最右列「NKY价格」：QDII日本日经225 4 只 → N225 现货指数收盘价（静态估值同口径）
  //   有小数（woody 显示 2 位，如 59944.68），故用独立 render 保留 2 位，不用整数的 renderSettleCell。
  ...(isJapanNkFund.value ? [{
    title: 'NKY价格', key: 'nky_close', width: 130, align: 'center' as const,
    render: (r: any) => {
      if (r.nky_close == null) return h('span', { style: 'color: var(--co-neutral)' }, '-')
      const valStr = Number(r.nky_close).toFixed(2)
      const chg = r.nky_close_chg
      if (chg == null || chg === 0) return h('span', { class: 'num-cell' }, valStr)
      const color = chg > 0 ? 'var(--co-up)' : 'var(--co-down)'
      return h('span', {}, [
        h('span', { class: 'num-cell' }, valStr),
        h('span', { style: `color: ${color}; font-size: 11px; margin-left: 3px;` }, (chg > 0 ? '+' : '') + Number(chg).toFixed(2) + '%')
      ])
    }
  }] : []),
])
const errorRowProps = (row: any) => ({ onClick: () => { dayDetailRow.value = row; showDayModal.value = true } })

// 视图B 行点击：该日各持仓股变动
const dayHoldRows = computed<any[]>(() => {
  const r = dayDetailRow.value
  if (!r) return []
  return holdingSource.value.map((s, i) => ({
    idx: i + 1, sym: s.sym, kind: s.kind,
    weight: s.weight,
    // [AI-2026-10-07 东哥抓错] 指数行只认 index_close/index_pct；`{sym}_price` 会被同名美股 ETF 污染
    // （DAX 指数 ~25266 vs Global X DAX ETF 44.71，历史 ETF 数据只到 09-24 ⇒ 越往前越错）。
    price: s.kind === '指数' ? (r.index_close ?? null) : (r[`${s.sym}_price`] ?? null),
    chg: s.kind === '指数' ? (r.index_pct ?? null) : (r[`${s.sym}_price_chg`] ?? null),
  })).sort((a, b) => (b.weight ?? -1) - (a.weight ?? -1))
    .map((r, i) => ({ ...r, idx: i + 1 }))
})
const dayHoldColumns = computed<DataTableColumns<any>>(() => [
  { title: '序号', key: 'idx', width: 52, align: 'center', render: (r: any) => h('span', { style: 'color:#8f9d90;' }, r.idx) },
  { title: '估值标的', key: 'sym', width: 110, align: 'center', render: (r: any) => h('span', { style: 'font-weight:600;color:#1f3b2a;' }, r.sym) },
  { title: '类型', key: 'kind', width: 64, align: 'center', render: (r: any) => h('span', { style: `font-size:12px;padding:1px 6px;border-radius:4px;${r.kind === '指数' ? 'background:#ECFDF5;color:#059669;' : 'background:#F8F4EC;color:#6b7d70;'}` }, r.kind) },
  { title: '占比', key: 'weight', width: 90, align: 'center', render: (r: any) => pctCell(r.weight) },
  { title: '收盘价', key: 'price', width: 110, align: 'center', render: (r: any) => priceCell(r.price) },
  { title: '涨跌幅', key: 'chg', width: 100, align: 'center', render: (r: any) => chgCell(r.chg) },
])

// 汇率行 T-2 → T-1 → T
// [AI-2026-10-07 二修·东哥抓出错位] 标签跟数据走：净值/估值取自 fundHistory 哪一行，就算出相对 T 的 offset 动态命名。
// 盘中活日：最新已公布净值=nav(T-2)、最新预测=static_val(T-1) → 自动显示 T-2净值/T-1估值（与主看板口径一致）；
// 净值公布后/节假日冻结：净值前移一行 → 自动变 T-1净值/T日估值，不再错位。fundHistory 为降序（[0]=T 日）。
const _US_T = ['黄金原油', 'QDII欧美']
const _ASIA_T = ['QDII日本', 'QDII亚洲', '国内LOF', '商品', '白银']
const _offTxt = (i: number) => (i <= 0 ? 'T日' : `T-${i}`)
// [AI-2026-10-09 方案A·东哥拍板] 锚点校验：所有 T-x 前缀都假设 rows[0]=当日(T)行。
// 后端 /api/fund/{code}/history 已附带 today/trading_today（A股日历 market_calendar.is_trading_day 判定，
// 东哥："程序能判断交易日，直接那里用"）：今天是交易日但 rows[0].date < today ⇒ 当日行缺失、
// 下标全体左移 ⇒ anchorOk=false，T-x 前缀降级为该行真实日期(MM-DD)——不冒充 T-x、也不隐藏数据。
// 今天非交易日（周末/假期）⇒ rows[0]=上一交易日即最新交易日，T 语义成立，保留 T-x。
const anchorOk = computed(() => {
  const rows = fundHistory.value || []
  if (!rows.length || !rows[0]?.date) return true
  if (fundHistoryTradingToday.value !== true) return true // 非交易日 / 信号缺失：保持原 T-x 行为
  return String(rows[0].date) >= String(fundHistoryToday.value || '')
})
// T-x 前缀：锚点成立用相对偏移（T日/T-1/T-2）；断锚降级为该行真实日期(MM-DD)
const _pref = (i: number) => {
  if (anchorOk.value) return _offTxt(i)
  const r = (fundHistory.value || [])[i]
  return r?.date ? String(r.date).slice(5) : ''
}
const navRowIdx = computed(() => (fundHistory.value || []).findIndex(r => r.nav != null && r.nav > 0))
const valRowIdx = computed(() => (fundHistory.value || []).findIndex(r => r.static_val != null && r.static_val > 0))
const navLabel = computed(() => {
  const i = navRowIdx.value
  if (i >= 0) return `${_pref(i)}净值`
  const c = fundRow.value?.category
  if (_US_T.includes(c)) return 'T-2净值'
  if (_ASIA_T.includes(c)) return 'T-1净值'
  return '净值'
})
const valLabel = computed(() => {
  // [2026-12-07 东哥拍板] 商品(161226/159985)：static_val = 官方估值(期货结算口径)，术语禁叫"实时/静态"
  if (isCommodityFund.value) return '官方估值'
  const i = valRowIdx.value
  if (i >= 0) return `${_pref(i)}估值`
  const c = fundRow.value?.category
  if (_US_T.includes(c)) return 'T-1估值'
  if (_ASIA_T.includes(c)) return 'T日估值'
  return '估值'
})
// 溢价的分母=上面显示的那条估值，标签随 valLabel 同步
const premLabel = computed(() => {
  // [2026-12-07 东哥拍板] 商品：static_premium = 官方溢价；rt_premium = 参考溢价（见 rtPremLabel）
  if (isCommodityFund.value) return '官方溢价'
  const i = valRowIdx.value
  if (i >= 0) return `${_pref(i)}溢价`
  return 'T-1溢价'
})
// [2026-12-07 东哥拍板] 商品 rt_val/rt_premium 原硬编码"实时估值/实时溢价"→ 参考估值/参考溢价；其它分类不动
const rtValLabel = computed(() => isCommodityFund.value ? '参考估值' : '实时估值')
const rtPremLabel = computed(() => isCommodityFund.value ? '参考溢价' : '实时溢价')
// [AI-2026-10-09 方案A·东哥拍板] 估值基准日 = 静态估值公式所用基准净值日期（step10/step11 的 prev_nav：
// 严格早于 rows[0] 的首个有净值行），弃用固定 off(黄金原油/QDII欧美恒=2、其余恒=1)：
// - 欧美盘中基准=T-2、晚间 nav(T-1) 公布后前移 T-1 —— 与 navLabel 同步前移，不再"净值已前移、基准还停 T-2"打架；
// - 亚洲 rows[0] 有 nav 时 navRowIdx=0，但 static_val(T) 的基准仍是 rows[1]，故取 ≥1 首个有净值行
//   （rows[0] 无 nav 的状态与 navRowIdx 完全等价）。
// 锚点断时去 T-x 前缀、只显真实日期；无基准行返回空串（模板 v-if 隐藏，不冒充）。
const baseRowIdx = computed(() => (fundHistory.value || []).findIndex((r, i) => i >= 1 && r.nav != null && r.nav > 0))
const baseDateLabel = computed(() => {
  const rows = fundHistory.value || []
  const i = baseRowIdx.value
  if (i < 0 || !rows[i]?.date) return ''
  const d = String(rows[i].date).slice(5)
  return anchorOk.value ? `${_offTxt(i)} = ${d}` : d
})
const fxCcy = computed<string>(() => {
  const rows = fundHistory.value || []
  const c = rows[0]?.fx_currency
  return c || 'USD'
})
const fxCcyText = computed<string>(() => ({ USD: '美元', EUR: '欧元', JPY: '日元', HKD: '港币' } as Record<string, string>)[fxCcy.value] || fxCcy.value)
const fxRows = computed<any[]>(() => {
  if (isCashManagementFund.value) return []
  const rows = fundHistory.value || []
  if (!rows.length) return []
  // [AI-2026-10-09 方案A·东哥拍板] 标签跟锚点走：断锚(当日行缺失、下标左移)时 T-2/T-1/T 前缀
  // 会冒充错误相对日 ⇒ 降级为该行真实日期(MM-DD)；锚点成立保留原 T-x（与 navLabel/valLabel 同口径）。
  const tags = anchorOk.value
    ? ['T-2', 'T-1', 'T']
    : [2, 1, 0].map(idx => (rows[idx]?.date ? String(rows[idx].date).slice(5) : ''))
  const ccy = fxCcy.value
  return [2, 1, 0].map((idx, i) => {
    const r = rows[idx]
    if (!r) return null
    const rate = r.usd_cny_mid
    const chg = r.usd_cny_mid_chg
    return {
      tag: tags[i],
      ccy,
      rate: rate != null ? Number(rate).toFixed(4) : '-',
      chg: chg ?? 0,
      chgTxt: chg == null ? '-' : (chg >= 0 ? '+' : '') + Number(chg).toFixed(2) + '%'
    }
  }).filter(Boolean) as any[]
})

// ── 实时折价曲线（砸单口径，2026-12-06 东哥拍板）──
// 3 条线：LOF价格 / 砸单开仓(LOF卖一/Safe−1) / 砸单平仓(LOF买一/Peg−1)，无 Smart 线（那两条在 8001）。
// 弹窗打开期间 15s 轮询 /rt_premium_tick，关窗即停；点值变化才推点（盘后不动就不堆重复点），
// localStorage 按基金+日期持久化，刷新页面曲线不丢。
// [2026-12-07] 商品基金用 ref(参考溢价)/off(官方溢价) 两个字段；其它基金沿用 open(砸单开仓)/close(砸单平仓)
interface RtTick { t: string; price: number | null; open: number | null; close: number | null; ref?: number | null; off?: number | null; prem?: number | null }
// [2026-12-07 晚 东哥拍板] QDII日本历史溢价曲线：无分钟点，走 unified_fund_history 每日15:00一行，
//   X 轴=近30交易日日期、Y 左=LOF收盘价、Y 右=同日溢价(price/nav−1)。盘后复盘用，非盘中实时。
const rtTicks = ref<RtTick[]>([])
// [2026-12-07 东哥拍板] 商品基金历史折价曲线回放：盘后/未开盘无实时点时，
//   回放 fund_intraday_quotes 最近交易日分钟快照（口径与实时完全一致），让曲线始终可见。
//   实时点一到（≥2点）自动切回实时；回放点不入 localStorage（历史数据稳定，每次现拉）。
const replayTicks = ref<RtTick[]>([])
const replayDate = ref('')
let rtTimer: ReturnType<typeof setInterval> | null = null
let rtLastPushAt = 0
const RT_LS_KEY = 'lofarb_rt_prem_curve_v1'
const RT_MAX_TICKS = 1200

// 商品基金：只有 A 股交易时段(工作日 09:30–15:00)且有≥2点才算"实时曲线"；
//   盘后实时端点仍返回单点(LOF收盘盘口保留)，单点画不出线且会盖住回放 ⇒ 盘后一律用历史回放。
const inASHareSession = () => {
  const n = new Date()
  const day = n.getDay()
  if (day === 0 || day === 6) return false
  const hm = n.getHours() * 100 + n.getMinutes()
  return hm >= 930 && hm <= 1500
}
// [2026-12-07 东哥拍板] 日本与商品统一：盘中≥2点且在A股时段用实时；盘后/无实时点回退历史回放。
//   （日本 rtTicks 由 getRtPremiumTick 的 rt_premium 装 open 位；盘后该值 None ⇒ 自然回退）
const hasLiveCurve = computed(() => rtTicks.value.length >= 2
  && (!isCommodityFund.value && !isJapanFund.value || inASHareSession()))
const _useReplay = computed(() => (isCommodityFund.value || isJapanFund.value) && !hasLiveCurve.value)
const chartTicks = computed<RtTick[]>(() => _useReplay.value ? replayTicks.value : rtTicks.value)
const isReplay = computed(() => _useReplay.value && replayTicks.value.length > 0)
const curveTitle = computed(() => {
  if (isJapanFund.value) return isReplay.value
    ? `历史溢价曲线回放 · ${replayDate.value}`
    : '实时溢价曲线（期货成交价）'
  if (isCommodityFund.value) return isReplay.value
    ? `历史折价曲线回放（参考/官方口径）· ${replayDate.value}`
    : '实时折价曲线（参考/官方口径）'
  return '实时折价曲线（砸单口径）'
})
const curveSub = computed(() => {
  if (isJapanFund.value) return isReplay.value
    ? '实时溢价 = 现价/期货估值−1 · 历史回放（ARM分钟或近30日日线）'
    : '实时溢价 = LOF卖一/NK·TOPIX期货估值−1（右轴） · 15s/点'
  if (isCommodityFund.value) return isReplay.value
    ? '参考溢价 = 现价/参考估值−1 · 官方溢价 = 现价/官方估值−1 · 分钟快照回放'
    : '参考溢价 = 现价/参考估值−1 · 官方溢价 = 现价/官方估值−1 · 15s/点'
  return '开仓 = LOF卖一/Safe−1 · 平仓 = LOF买一/Peg−1 · 15s/点'
})

const _todayStr = () => {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}
const rtSaveLS = () => {
  try {
    localStorage.setItem(RT_LS_KEY, JSON.stringify({ code: props.fundCode, date: _todayStr(), ticks: rtTicks.value.slice(-RT_MAX_TICKS) }))
  } catch {}
}
const rtLoadLS = () => {
  rtTicks.value = []
  rtLastPushAt = 0
  try {
    const raw = localStorage.getItem(RT_LS_KEY)
    if (!raw) return
    const obj = JSON.parse(raw)
    if (obj?.code === props.fundCode && obj?.date === _todayStr() && Array.isArray(obj.ticks)) {
      rtTicks.value = obj.ticks.slice(-RT_MAX_TICKS)
      if (rtTicks.value.length) rtLastPushAt = Date.now()
    }
  } catch {}
}
const rtFetch = async () => {
  if (!props.fundCode) return
  try {
    const res = await getRtPremiumTick(props.fundCode)
    const d = res.data?.data
    if (!d) return
    if (d.fund_code && d.fund_code !== props.fundCode) return // 切换基金竞态：旧请求丢弃
    // [2026-12-07 东哥拍板] 商品看 ref/off 两条；日本只有一条实时溢价（后端装 ref_premium）；
    //   其它看 open/close。三者全空才算空帧。
    const _cmd = isCommodityFund.value
    const _jp = isJapanFund.value
    const _v1 = (_cmd || _jp) ? d.ref_premium : d.open_premium
    const _v2 = _cmd ? d.off_premium : (_jp ? null : d.close_premium)
    if (d.lof_price == null && _v1 == null && _v2 == null) return // 空帧不推点
    const last = rtTicks.value[rtTicks.value.length - 1]
    const changed = !last || last.price !== d.lof_price || last.open !== _v1 || last.close !== _v2
    if (changed || Date.now() - rtLastPushAt > 120000) {
      rtTicks.value.push({ t: d.time, price: d.lof_price, open: _v1, close: _v2 })
      rtLastPushAt = Date.now()
      if (rtTicks.value.length > RT_MAX_TICKS) rtTicks.value.splice(0, rtTicks.value.length - RT_MAX_TICKS)
      rtSaveLS()
    }
  } catch {}
}
// [2026-12-07 东哥拍板] 拉历史曲线回放：商品=最近交易日分钟快照；日本=优先ARM分钟(12-08起)、无则近30日日线。
//   两种日本模式(japan_minute/japan)都返回 prem 字段，前端统一装 open 位画一条溢价线。
const replayFetch = async () => {
  replayTicks.value = []
  replayDate.value = ''
  if (!(isCommodityFund.value || isJapanFund.value) || !props.fundCode) return
  try {
    const res = await getHistoryCurve(props.fundCode)
    const d = res.data?.data
    if (d?.ok && Array.isArray(d.points) && d.points.length) {
      replayDate.value = d.date || ''
      const _japan = d.mode === 'japan' || d.mode === 'japan_minute'
      replayTicks.value = d.points.map((p: any) => ({
        // 复用 open/close 数据位：商品装参考/官方溢价，日本（分钟/日线两模式）装溢价(→open)、close 置空
        t: p.t, price: p.price,
        open: _japan ? p.prem : p.ref,
        close: _japan ? null : p.off,
        prem: _japan ? p.prem : null,
      }))
    }
  } catch {}
}
const rtStop = () => { if (rtTimer) { clearInterval(rtTimer); rtTimer = null } }
const rtStart = () => {
  rtStop()
  rtLoadLS()
  replayFetch()   // 商品基金拉历史回放（盘后无实时点时兜底显示）
  rtFetch()
  rtTimer = setInterval(rtFetch, 15000)
}

const rtChartOption = computed(() => ({
  grid: { left: 56, right: 56, top: 28, bottom: 24 },
  legend: { top: 0, left: 56, itemWidth: 14, itemHeight: 2, textStyle: { fontSize: 11, color: '#4b5d52' } },
  tooltip: { trigger: 'axis', textStyle: { fontSize: 11 } },
  xAxis: { type: 'category', data: chartTicks.value.map(p => p.t), axisLabel: { fontSize: 10, color: '#6b7d70' }, axisLine: { lineStyle: { color: '#cfd8d2' } } },
  yAxis: [
    { type: 'value', scale: true, axisLabel: { fontSize: 10, color: '#6b7d70' }, splitLine: { lineStyle: { color: '#eef2ef' } } },
    { type: 'value', scale: true, position: 'right', axisLabel: { fontSize: 10, color: '#6b7d70', formatter: (v: number) => v.toFixed(2) + '%' }, splitLine: { show: false } },
  ],
  // [2026-12-07 东哥拍板] 商品画「参考溢价(红)/官方溢价(绿)」两线、其它画「砸单开仓(红)/砸单平仓(绿)」——
  //   数据位复用 open/close（rtFetch 已按基金分支装入 ref/off），仅图例名与配色按口径切换。
  //   [2026-12-07 晚 东哥] 商品两线原为蓝/黑，改红/绿便于区分（红=参考溢价现行价口径、绿=官方溢价结算口径）。
  series: [
    { name: 'LOF价格', type: 'line', yAxisIndex: 0, data: chartTicks.value.map(p => p.price), showSymbol: false, connectNulls: false, lineStyle: { width: 1.6, color: '#3b82f6' }, itemStyle: { color: '#3b82f6' } },
    ...(isJapanFund.value
      // [2026-12-07 东哥拍板] QDII日本只画一条溢价线：盘中=实时溢价(期货成交价)、盘后=历史溢价，
      //   期货流动性好不区分开/平仓，无参考/官方双口径（区别于商品）。
      ? [{ name: isReplay.value ? '历史溢价' : '实时溢价', type: 'line', yAxisIndex: 1, data: chartTicks.value.map(p => p.open), showSymbol: false, connectNulls: false, lineStyle: { width: 1.6, color: '#d92b2b' }, itemStyle: { color: '#d92b2b' } }]
      : [
          isCommodityFund.value
            ? { name: '参考溢价', type: 'line', yAxisIndex: 1, data: chartTicks.value.map(p => p.open), showSymbol: false, connectNulls: false, lineStyle: { width: 1.6, color: '#d92b2b' }, itemStyle: { color: '#d92b2b' } }
            : { name: '砸单开仓线', type: 'line', yAxisIndex: 1, data: chartTicks.value.map(p => p.open), showSymbol: false, connectNulls: false, lineStyle: { width: 1.4, type: 'dashed', color: '#ef4444' }, itemStyle: { color: '#ef4444' } },
          isCommodityFund.value
            ? { name: '官方溢价', type: 'line', yAxisIndex: 1, data: chartTicks.value.map(p => p.close), showSymbol: false, connectNulls: false, lineStyle: { width: 1.6, color: '#16a34a' }, itemStyle: { color: '#16a34a' } }
            : { name: '砸单平仓线', type: 'line', yAxisIndex: 1, data: chartTicks.value.map(p => p.close), showSymbol: false, connectNulls: false, lineStyle: { width: 1.4, type: 'dashed', color: '#22c55e' }, itemStyle: { color: '#22c55e' } },
        ]),
  ],
}))

// 弹窗打开/切换基金：重置视图 + 拉历史；切换 fundCode 也重拉，避免沿用上一支基金的持仓/汇率（串显）
watch([() => props.show, () => props.fundCode], ([v]) => {
  if (!v) {
    // 弹窗关闭：停轮询（否则定时器泄漏 + 后台白刷 valuation_meta）
    vc.stopPolling()
    rtStop()
    return
  }
  historyView.value = 'detail'
  if (props.fundCode) fundStore.fetchFundHistory(props.fundCode)
  if (!(props.fund && props.fund.price != null) && tableData.value.length === 0) {
    fundStore.fetchDashboard(true).catch(() => {})
  }
  // [AI-2026-10-08] 「T 实时价」要盘中跳动 ⇒ 开轮询（composable 自带，关闭时由上面 stopPolling 收回）
  if (props.fundCode) {
    vc.fundCode.value = props.fundCode
    vc.fetchValuationMeta()
    vc.startPolling()
    rtStart()   // [2026-12-06] 实时折价曲线 15s 轮询随弹窗开关
  }
})

// 组件卸载兜底停轮询
onUnmounted(() => { vc.stopPolling(); rtStop() })

// [AI-2026-08-04] 单基金「核对静态估值」：补采该基金近10日历史价格/净值
// （级联底层ETF如VGT日价）并重算静态估值，仅影响当前基金。
const reconciling = ref(false)
const reconcileStaticValHandler = async () => {
  if (!props.fundCode) return
  reconciling.value = true
  try {
    const res = await reconcileStaticVal(props.fundCode, 10)
    if (res.data?.status === 'ok') {
      const s = res.data.data?.stats || {}
      message.success(`「${props.fundCode}」核对完成：价格${s.lof_price || 0}天 / 净值${s.lof_nav || 0}天 / 底层ETF${Object.keys(s.etf || {}).join(',') || '无'}已补采，静态估值已重算`)
      await fundStore.fetchFundHistory(props.fundCode)
      errorPage.value = 1
    } else {
      message.error(`核对失败: ${res.data?.message || '未知错误'}`)
    }
  } catch (e: any) {
    message.error(`核对失败: ${e?.message || e}`)
  } finally {
    reconciling.value = false
  }
}
</script>

<style scoped>
.history-modal-body {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  width: 100%;
}
/* [AI-2026-10-07] 历史弹窗：T基准日提示 / 估值算法卡片 */
.hd-tbar {
  font-size: var(--co-fs-sm); color: var(--co-text-3); margin-bottom: 8px;
}
.hd-tbar b {
  color: var(--co-text); font-weight: 700; font-variant-numeric: tabular-nums;
  background: var(--co-accent-soft); padding: 1px 7px; border-radius: 5px; margin-left: 2px;
}
.hd-algo {
  margin-top: 12px; background: var(--co-surface-2); border: 1px solid var(--co-border);
  border-radius: var(--co-radius); padding: 7px 12px;
  display: flex; align-items: baseline; gap: 10px; white-space: nowrap;
}
.hd-algo-title { font-size: var(--co-fs-sm); font-weight: 700; color: var(--co-text); flex-shrink: 0; }
.hd-algo-body {
  font-size: var(--co-fs-sm); color: var(--co-text-2);
  font-variant-numeric: tabular-nums; overflow: hidden; text-overflow: ellipsis;
}
/* [AI-2026-10-06] 历史弹窗重构：视图A 基础信息条 / 汇率行 / 持仓标题 / 注释 */
.hd-baseinfo {
  display: flex; flex-wrap: wrap; gap: 6px 18px;
  background: var(--co-surface-2); border: 1px solid var(--co-border); border-radius: var(--co-radius);
  padding: 8px 12px; margin-bottom: 8px;
}
.hd-bi-cell { display: flex; align-items: baseline; gap: 5px; }
.hd-bi-k { font-size: var(--co-fs-xs); color: var(--co-text-3); }
.hd-bi-v { font-size: var(--co-fs-base); font-weight: 700; color: var(--co-text); font-variant-numeric: tabular-nums; }
.hd-bi-fx {
  display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap;
  margin-left: 14px; padding-left: 22px;
  border-left: 1px solid var(--co-border);
}
.hd-fx-label { font-size: var(--co-fs-xs); color: var(--co-text-3); font-weight: 600; }
.hd-fx-cell { display: flex; align-items: baseline; gap: 5px; }
.hd-fx-tag { font-size: var(--co-fs-xs); color: var(--co-text-2); font-weight: 600; }
.hd-fx-val { font-size: var(--co-fs-base); font-weight: 700; color: var(--co-text); font-variant-numeric: tabular-nums; }
.hd-fx-chg { font-size: var(--co-fs-xs); font-weight: 600; font-variant-numeric: tabular-nums; }
/* [AI-2026-10-08] .hd-hold-title 已随持仓表迁到共享组件 RtHoldingTable 内（其 .rt-hold-head） */
.hd-note { font-size: var(--co-fs-xs); color: var(--co-text-3); margin-top: 8px; }
/* [2026-12-06] 实时折价曲线（砸单口径）区块 */
.hd-rt-curve {
  background: var(--co-surface-2); border: 1px solid var(--co-border); border-radius: var(--co-radius);
  padding: 8px 10px 4px; margin-bottom: 8px;
}
.hd-rt-head { display: flex; align-items: baseline; gap: 10px; margin-bottom: 2px; }
.hd-rt-title { font-size: var(--co-fs-sm); font-weight: 700; color: var(--co-text); }
.hd-rt-sub { font-size: var(--co-fs-xs); color: var(--co-text-3); }
.hd-rt-chart { width: 100%; height: 200px; }
.hd-rt-empty { height: 60px; display: flex; align-items: center; justify-content: center; font-size: var(--co-fs-sm); color: var(--co-text-3); }
.hd-error-foot {
  display: flex; align-items: center; gap: 12px;
  margin-top: 8px; flex-wrap: wrap;
}
/* 表格数值单元格：n-data-table render 函数元素带本组件 scopeId，scoped 可命中 */
.num-cell {
  /* [AI-2026-10-12 重做 统一字体/表头] 数字单元改引用 sans 字体 token（原硬编码 Inter/FiraCode 栈废弃） */
  font-family: var(--co-font-sans);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: #1f3b2a;
}
/* [AI-2026-10-12 重做 统一字体/表头] 历史误差/日明细两表行距紧凑（A5：padding/font-size/line-height 三者均必填，
   对齐参照表 RtHoldingTable 的 3px 8px；scoped :deep 只作用于本组件内带 class 的表，不泄漏到其他页面） */
.hist-compact :deep(th), .hist-compact :deep(td) {
  padding: 3px 8px;
  font-size: 12px;
  line-height: 1.4;
}
</style>
