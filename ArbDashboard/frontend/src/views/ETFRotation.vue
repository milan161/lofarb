<template>
  <div class="etf-rotation">
    <!-- 顶部：美元在岸价 + 更新信息 -->
    <n-grid :cols="24" :x-gap="10" :y-gap="10" style="margin-bottom: 10px;">
      <n-gi :span="24">
        <n-card size="small" :bordered="false" class="fx-card">
          <div class="fx-bar">
            <div class="fx-item">
              <span class="fx-label">美元/人民币 (在岸价)</span>
              <span class="fx-value">{{ fxSpot || '获取中...' }}</span>
              <span class="fx-time">ETF 用</span>
              <span class="fx-fetch-time" title="在岸价实际抓取时刻（每 15 秒刷新，秒数跳动说明汇率在实时更新）">
                <span class="fx-pulse"></span>{{ fxSpotTime || '--:--:--' }}
              </span>
            </div>
            <div class="fx-item">
              <span class="fx-label">美元/人民币 (中间价)</span>
              <span class="fx-value">{{ fxMid || '-' }}</span>
              <span class="fx-time">LOF 用</span>
            </div>
            <div class="fx-item">
              <span class="fx-label">数据源</span>
              <n-tag size="tiny" type="info" round>在岸价 新浪</n-tag>
              <n-tag size="tiny" type="warning" round style="margin-left: 4px;">中间价 PBOC 国家外汇管理局</n-tag>
            </div>
          </div>
        </n-card>
      </n-gi>
    </n-grid>

    <!-- 主内容区 -->
    <n-card :bordered="false" class="main-card" content-style="padding: 0;">
      <!-- 目标选择面板（溢价锁定卖出） -->
      <div class="target-panel" :class="{ 'has-target': targetFund }">
        <div v-if="!targetFund" class="target-empty">
          在下方列表中点击「设为卖出」锁定目标
        </div>
        <div v-else class="target-content">
          <div class="target-info">
            <div class="target-badge">
              <div class="target-name">{{ targetFund.name }}</div>
              <div class="target-code">{{ targetFund.code }}</div>
            </div>
            <div class="target-stats">
              <div class="ts-item">
                <span class="ts-label">盘口价格</span>
                <span class="ts-value mono">{{ fundPrice(targetFund.code) }}</span>
              </div>
              <div class="ts-item">
                <span class="ts-label">建议数量</span>
                <span class="ts-value mono primary">{{ suggestedQty }}</span>
              </div>
              <div class="ts-item">
                <span class="ts-label">实时溢价率</span>
                <span :class="['ts-value', 'mono', fundPremium(targetFund.code) > 0 ? 'up' : 'down']">
                  {{ fundPremiumText(targetFund.code) }}
                </span>
              </div>
            </div>
          </div>
          <n-button size="small" type="error" ghost @click="clearTarget">取消锁定</n-button>
        </div>
      </div>

      <!-- TAB 导航 -->
      <div class="tab-bar">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          :class="['tab-btn', { active: activeTab === tab.key }]"
          @click="switchTab(tab.key)"
        >{{ tab.label }}</button>
      </div>

      <!-- 分组内容 -->
      <div v-for="g in groups" :key="g.group_id" v-show="activeTab === 'g' + g.group_id" class="tab-content">
        <n-data-table
          :columns="tableColumns"
          :data="groupFunds(g.group_id)"
          :bordered="false"
          :single-line="false"
          size="small"
          class="rotation-table"
        />
      </div>

      <!-- 历史分析 TAB -->
      <div v-show="activeTab === 'history'" class="tab-content" style="padding: 16px;">
        <div class="history-toolbar">
          <n-select
            v-model:value="historyGroupId"
            :options="groupSelectOptions"
            style="width: 200px;"
            size="small"
          />
          <n-button size="small" type="primary" @click="fetchHistory" :loading="historyLoading">
            刷新数据
          </n-button>
        </div>
        <div v-if="historyLoading" class="history-loading">加载中...</div>
        <div v-else-if="historyData.length === 0" class="history-empty">请选择分组并点击刷新</div>
        <div v-else class="history-table-wrap">
          <table class="history-table">
            <thead>
              <tr>
                <th>日期</th>
                <th>基金代码</th>
                <th>类型</th>
                <th>收盘价</th>
                <th>T-1净值</th>
                <th>溢价率</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="day in historyData" :key="day.date">
                <tr v-for="(fd, fi) in day.funds" :key="fd.fund_code + fi">
                  <td v-if="fi === 0" :rowspan="day.funds.length" class="date-cell">{{ day.date }}</td>
                  <td class="mono">{{ fd.fund_code }}</td>
                  <td>
                    <n-tag :type="fd.type === 'LOF' ? 'info' : 'success'" size="tiny" round>
                      {{ fd.type }}
                    </n-tag>
                  </td>
                  <td class="mono">{{ fd.price > 0 ? fd.price.toFixed(3) : '-' }}</td>
                  <td class="mono">{{ fd.nav > 0 ? fd.nav.toFixed(4) : '-' }}</td>
                  <td :class="['mono', getPremiumColor(fd.premium)]">
                    {{ fd.premium !== null && fd.premium !== undefined ? (fd.premium > 0 ? '+' : '') + fd.premium.toFixed(2) + '%' : '-' }}
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </div>
    </n-card>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, h } from 'vue'
import { NButton, NCard, NGrid, NGi, NTag, NSelect, NDataTable, NIcon } from 'naive-ui'
import type { DataTableColumn } from 'naive-ui'

// ─── 类型 ────────────────────────────────────────

interface Fund {
  group_id: number
  code: string
  name: string
  type: 'LOF' | 'ETF'
}

interface Group {
  group_id: number
  group_name: string
  funds: Fund[]
}

interface FundData {
  price: number
  nav: number
  position: number
  hedge: number | null
  // [2026-12-11] 估值/溢价读主看板同源值，盘后无卖一/取不到时可能为 null
  // [2026-12-12] 透传主看板「为什么没有值」，前端直接显示「休」等短标签，不再自创「无基准」
  rt_val: number | null
  rt_premium: number | null
  rt_status?: string | null
  rt_status_text?: string | null
  rt_unavailable?: string | null
  type: string
  group_id: number
  us_symbol: string
  val_src?: string | null
}

interface PricesResponse {
  funds: Record<string, FundData>
  fx_spot: number
  fx_spot_time?: string | null
  fx_mid: number
  us_prices: Record<string, number>
  update_time: string
}

interface HistoryFund {
  fund_code: string
  type: string
  price: number
  nav: number
  premium: number | null
}

interface HistoryDay {
  date: string
  funds: HistoryFund[]
}

// ─── 状态 ────────────────────────────────────────

const GROUP_NAMES: Record<number, string> = { 1: '油气', 2: '生物科技', 3: '标普500', 4: '纳指100' }

const groups = ref<Group[]>([])
const fundDataMap = ref<Record<string, FundData>>({})
const fxSpot = ref('')
const fxSpotTime = ref('')
const fxMid = ref('')
const updateTime = ref('')
const activeTab = ref('g1')
const targetFund = ref<{ code: string; name: string; groupId: number } | null>(null)
const suggestedQty = ref('')
const capital = ref(100000)
const historyGroupId = ref(1)
const historyData = ref<HistoryDay[]>([])
const historyLoading = ref(false)

let refreshTimer: any = null

const tabs = computed(() => [
  ...groups.value.map(g => ({ key: 'g' + g.group_id, label: g.group_name })),
  { key: 'history', label: '历史分析' }
])

const groupSelectOptions = computed(() =>
  groups.value.map(g => ({ label: g.group_name, value: g.group_id }))
)

// ─── 数据处理 ────────────────────────────────────

function groupFunds(groupId: number): any[] {
  const g = groups.value.find(x => x.group_id === groupId)
  if (!g) return []
  return g.funds.map(f => ({
    ...f,
    ...fundDataMap.value[f.code] || {},
    _price: fundDataMap.value[f.code]?.price || 0,
    _rt_val: fundDataMap.value[f.code]?.rt_val || 0,
    _rt_val_basis: fundDataMap.value[f.code]?.rt_val_basis || null,
    _rt_premium: fundDataMap.value[f.code]?.rt_premium || null,
    _rt_status: fundDataMap.value[f.code]?.rt_status || null,
    _rt_status_text: fundDataMap.value[f.code]?.rt_status_text || null,
    _rt_unavailable: fundDataMap.value[f.code]?.rt_unavailable || null,
    _hedge: fundDataMap.value[f.code]?.hedge || null,
    _nav: fundDataMap.value[f.code]?.nav || 0,
  }))
}

function fundPrice(code: string): string {
  const d = fundDataMap.value[code]
  return d ? d.price.toFixed(3) : '-'
}

function fundPremium(code: string): number {
  const d = fundDataMap.value[code]
  return d?.rt_premium || 0
}

function fundPremiumText(code: string): string {
  const d = fundDataMap.value[code]
  if (!d || d.rt_premium === null || d.rt_premium === 0) return '-'
  const sign = d.rt_premium > 0 ? '+' : ''
  return `${sign}${d.rt_premium.toFixed(3)}%`  // [2026-12-11 临时] 与主看板屏幕精度一致
}

function getPremiumColor(premium: number | null): string {
  if (premium === null || premium === undefined) return ''
  return premium > 0 ? 'up' : 'down'
}

// [2026-12-12 东哥定] 实时估值空值短标签与主看板 Dashboard.vue 逐字一致：
//   周末/节假日显示「休」，不再显示用户看不懂的「无基准」；技术原因放 hover。
function rtValCell(row: any) {
  if (row._rt_val > 0) {
    // [2026-12-14 东哥拍板 C] EARLY 单边卖盘用卖一 ask 估值，估值旁标橙色「ask」小字。
    if (row._rt_val_basis === 'ask') {
      return h('span', { class: 'mono' }, [
        row._rt_val.toFixed(4),
        h('span', {
          style: 'font-size:9px;color:#ea580c;margin-left:2px;',
          title: '买一盘口缺失（EARLY 单边卖盘），本估值按卖一 ask 价计算，非买一 bid 口径'
        }, 'ask')
      ])
    }
    // [2026-12-16 东哥拍板] 无 bid/ask 退成交价(last)，红字「last」明示口径，同主看板。
    if (row._rt_val_basis === 'last') {
      return h('span', { class: 'mono' }, [
        row._rt_val.toFixed(4),
        h('span', {
          style: 'font-size:9px;color:#dc2626;margin-left:2px;font-weight:bold;',
          title: '盘口 bid/ask 均缺失（夜盘流动性差），本估值按最近成交价 last 计算，非盘口买一价'
        }, 'last')
      ])
    }
    return h('span', { class: 'mono' }, row._rt_val.toFixed(4))
  }
  const st = row._rt_status || ''
  const why = row._rt_status_text || ''
  let label = '-'
  let color = '#9ca3af'
  let title = why || '无实时估值'
  if (st === 'a_closed' || st === 'target_closed') {
    label = '休'
    title = `${why} · 开市后自动恢复，非故障`
  } else if (row._rt_unavailable === 'FUTU') {
    label = '未连接富途'
    color = '#f59e0b'
    title = `${why} · 富途行情源未连接`
  } else if (st === 'futu_stale') {
    label = '报价污染'
    color = '#f59e0b'
  } else if (st === 'unsubscribed') {
    label = '暂取消订阅'
    color = '#9ca3af'
    title = `${why} · 已主动暂停行情订阅，非故障`
  } else if (st === 'missing_quote') {
    label = '缺行情'
    color = '#9ca3af'
    title = `${why} · 缺少对应股指期货行情，非链路故障`
  } else if (st === 'no_quote' || st === 'unknown') {
    label = '无取价源'
    color = '#f59e0b'
  }
  return h('span', { style: { color, fontSize: label.length > 2 ? '10px' : '11px', whiteSpace: 'nowrap' }, title }, label)
}

function calculateQty(code: string): number {
  const d = fundDataMap.value[code]
  if (!d || d.price <= 0 || !d.hedge || d.hedge <= 0) return 0
  const temp = capital.value / d.price
  const usHedge = Math.round(temp / d.hedge)
  return Math.max(Math.round(usHedge * d.hedge / 100) * 100, 100)
}

// ─── API 调用 ────────────────────────────────────

async function fetchList() {
  try {
    const res = await fetch('/api/etf-rotation/list')
    const json = await res.json()
    if (json.status === 'ok') {
      groups.value = json.data || []
    }
  } catch (e) {
    console.error('获取ETF轮动列表失败', e)
  }
}

async function fetchPrices() {
  try {
    const res = await fetch('/api/etf-rotation/prices')
    const json = await res.json()
    if (json.status === 'ok') {
      const data: PricesResponse = json.data
      fundDataMap.value = data.funds || {}
      fxSpot.value = data.fx_spot > 0 ? data.fx_spot.toFixed(4) : '获取中...'
      fxSpotTime.value = data.fx_spot_time || ''
      fxMid.value = data.fx_mid > 0 ? data.fx_mid.toFixed(4) : '-'
      updateTime.value = data.update_time
      if (targetFund.value) {
        suggestedQty.value = String(calculateQty(targetFund.value.code) || '-')
      }
    }
  } catch (e) {
    console.error('获取ETF轮动价格失败', e)
  }
}

async function fetchHistory() {
  historyLoading.value = true
  try {
    const res = await fetch(`/api/etf-rotation/history/${historyGroupId.value}`)
    const json = await res.json()
    if (json.status === 'ok') {
      historyData.value = json.data || []
    }
  } catch (e) {
    console.error('获取历史轮动数据失败', e)
  } finally {
    historyLoading.value = false
  }
}

// ─── 操作 ────────────────────────────────────────

function switchTab(key: string) {
  activeTab.value = key
  if (key === 'history') {
    if (historyData.value.length === 0) fetchHistory()
  }
}

function setAsTarget(code: string, name: string, groupId: number) {
  targetFund.value = { code, name, groupId }
  suggestedQty.value = String(calculateQty(code) || '-')
}

function clearTarget() {
  targetFund.value = null
  suggestedQty.value = ''
}

// ─── 表格列定义 ──────────────────────────────────

const tableColumns: DataTableColumn[] = [
  { title: '基金代码', key: 'code', width: 100, className: 'mono' },
  { title: '基金简称', key: 'name', width: 140,
    render: (row: any) => [
      h(NTag, { size: 'tiny', type: row.type === 'LOF' ? 'info' : 'success', round: true }, { default: () => row.type }),
      ' ' + row.name
    ]
  },
  { title: '盘口价格', key: '_price', width: 100, className: 'mono',
    render: (row: any) => row._price > 0 ? row._price.toFixed(3) : '-'
  },
  { title: 'T-1净值', key: '_nav', width: 100, className: 'mono',
    render: (row: any) => row._nav > 0 ? row._nav.toFixed(4) : '-'
  },
  // [2026-12-12] 对冲值直接读 DB，本页不再现场推演，缺失统一显 '-'（不再误导为「计算中」）
  { title: '对冲值', key: '_hedge', width: 100, className: 'mono',
    render: (row: any) => row._hedge ? row._hedge.toFixed(4) : '-'
  },
  { title: '实时估值', key: '_rt_val', width: 110, className: 'mono',
    render: (row: any) => rtValCell(row)
  },
  { title: '实时溢价率', key: '_rt_premium', width: 110,
    render: (row: any) => {
      if (row._rt_premium === null || row._rt_premium === 0) return h('span', { class: 'mono' }, '-')
      // [2026-12-12] 3 位小数；值直读主看板快照 rt_premium（砸单开·在岸价），与主看板同源
      const color = row._rt_premium > 0 ? '#dc2626' : '#16a34a'
      const sign = row._rt_premium > 0 ? '+' : ''
      return h('span', { class: 'mono', style: { color, fontWeight: 'bold' } }, `${sign}${row._rt_premium.toFixed(3)}%`)
    }
  },
  { title: '建议数量', key: 'code', width: 100,
    render: (row: any) => {
      const qty = calculateQty(row.code)
      return h('span', { class: 'mono', style: { color: '#2f6f8f', fontWeight: 'bold' } }, qty > 0 ? String(qty) : '-')
    }
  },
  { title: '操作', key: 'action', width: 110,
    render: (row: any) => {
      const isTarget = targetFund.value?.code === row.code
      return h(NButton, {
        size: 'tiny',
        type: isTarget ? 'error' : 'default',
        ghost: !isTarget,
        onClick: () => isTarget ? clearTarget() : setAsTarget(row.code, row.name, row.group_id)
      }, { default: () => isTarget ? '已锁定' : '设为卖出' })
    }
  },
]

// ─── 生命周期 ────────────────────────────────────

onMounted(() => {
  fetchList().then(() => {
    fetchPrices()
  })
  refreshTimer = setInterval(fetchPrices, 3000)
})

onUnmounted(() => {
  if (refreshTimer) clearInterval(refreshTimer)
})
</script>

<style scoped>
.etf-rotation { padding: 0; }

.fx-card { background: #f2f4f0; border: 1px solid #cbd8dc !important; }
.fx-bar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }
.fx-item { display: flex; align-items: center; gap: 8px; }
.fx-label { font-size: 12px; color: #24596f; font-weight: 600; }
.fx-value { font-size: 20px; font-weight: 800; color: #1f3b2a; /* [AI-2026-10-12 重做 字体统一token] Consolas/monospace 旧栈 → var(--co-font-mono) */ font-family: var(--co-font-mono); }
.fx-time { font-size: 11px; color: #8f9d90; }
/* [2026-12-15 东哥拍板] 在岸价抓取时刻：呼吸点 + 等宽绿字，秒数跳动即汇率在实时刷新 */
.fx-fetch-time { display: inline-flex; align-items: center; gap: 4px; font-size: 11px; font-family: var(--co-font-mono); color: #2e7d4f; font-weight: 600; }
.fx-pulse { width: 6px; height: 6px; border-radius: 50%; background: #2e7d4f; box-shadow: 0 0 0 0 rgba(46, 125, 79, .6); animation: fx-pulse 2s infinite; }
@keyframes fx-pulse {
  0%   { box-shadow: 0 0 0 0 rgba(46, 125, 79, .6); }
  70%  { box-shadow: 0 0 0 6px rgba(46, 125, 79, 0); }
  100% { box-shadow: 0 0 0 0 rgba(46, 125, 79, 0); }
}

.main-card { border-radius: 8px; }

.target-panel {
  background: #fdf9ef; border: 2px solid #e8d5a8; border-radius: 8px;
  margin: 12px; padding: 16px; min-height: 60px;
  display: flex; align-items: center; justify-content: center;
  transition: all 0.3s;
}
.target-panel.has-target { justify-content: space-between; }
.target-empty { color: #8f9d90; font-size: 13px; }
.target-content { display: flex; align-items: center; gap: 24px; width: 100%; justify-content: space-between; }
.target-info { display: flex; align-items: center; gap: 24px; }
.target-badge { text-align: center; }
.target-name { font-size: 16px; font-weight: bold; color: #dc2626; }
.target-code { font-size: 12px; color: #6b7d70; }
.target-stats { display: flex; gap: 24px; }
.ts-item { text-align: center; }
.ts-label { font-size: 11px; color: #8f9d90; display: block; }
.ts-value { font-size: 16px; font-weight: bold; }
.ts-value.primary { color: #2f6f8f; }
.ts-value.up { color: #dc2626; }
.ts-value.down { color: #16a34a; }

.tab-bar {
  display: flex; background: #fbf8f1; border-bottom: 1px solid #e2dac7;
  padding: 0 12px; gap: 0;
}
.tab-btn {
  padding: 10px 20px; border: none; background: none;
  font-size: 13px; font-weight: 600; color: #6b7d70;
  cursor: pointer; transition: 0.2s; border-bottom: 2px solid transparent;
}
.tab-btn:hover { color: #2f6f8f; background: #f8f4ec; }
.tab-btn.active { color: #2f6f8f; border-bottom-color: #2f6f8f; background: #fefdfa; }

.tab-content { padding: 0; }

/* [AI-2026-10-12 重做 字体统一token] Consolas/monospace 旧栈 → var(--co-font-mono) */
.rotation-table :deep(td.mono) { font-family: var(--co-font-mono); font-weight: 600; font-size: 13px; }

.history-toolbar { display: flex; gap: 12px; align-items: center; margin-bottom: 16px; }
.history-loading, .history-empty { text-align: center; padding: 40px; color: #8f9d90; }
.history-table-wrap { max-height: 500px; overflow-y: auto; }
.history-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.history-table th {
  /* [AI-2026-10-12 重做 表头统一蓝底/文字] 背景 #fbf8f1→#efeae0、文字 #6b7d70→#2f5d7a（padding 10px 12px 与 sticky 不变） */
  background: #efeae0; padding: 10px 12px; text-align: center;
  color: #2f5d7a; border-bottom: 2px solid #e2dac7; font-weight: 600;
  position: sticky; top: 0; z-index: 10;
}
.history-table td { padding: 10px 12px; text-align: center; border-bottom: 1px solid #e2dac7; }
.history-table tr:hover td { background: var(--co-hover); }
.history-table .date-cell { background: #fef3c7; font-weight: bold; vertical-align: top; padding-top: 14px; }

/* [AI-2026-10-12 重做 字体统一token] Consolas/monospace 旧栈 → var(--co-font-mono) */
.mono { font-family: var(--co-font-mono); }
.up { color: #dc2626; font-weight: bold; }
.down { color: #16a34a; font-weight: bold; }
</style>
