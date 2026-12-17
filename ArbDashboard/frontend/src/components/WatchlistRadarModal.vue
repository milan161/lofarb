<template>
  <!-- [2026-12-15 东哥拍板] 自选机会雷达：点主看板 TAB 行「机会雷达」按键弹出。
       只读主看板现有行数据（volume=成交额万元 / shares_added=新增份额万份），不发新接口、不改估值。
       目的：一眼发现「交易量大、申购多」的自选基金 —— 套利机会信号。默认成交额降序，点表头可切换。 -->
  <n-modal :show="show" preset="card" title="自选机会雷达 · 成交额 / 新增份额"
           style="width: 92vw; max-width: 960px;" @update:show="(v: boolean) => emit('update:show', v)">
    <div class="radar-tip">
      <span class="radar-tip-main">发现交易活跃 / 份额净增的自选基金</span>
      <span class="radar-tip-sub">成交额单位万元、新增单位万份；数据源自主看板当日行，非实时成交明细。标红 = 大额成交(≥5000万) 或 净申购。</span>
    </div>
    <n-data-table :columns="columns" :data="rows" :pagination="false"
                 :bordered="false" size="small" :row-key="(r: any) => r.fund_code" />
    <div class="radar-empty" v-if="!rows || rows.length === 0">「我的自选」暂无基金，请先在表格 ★ 列加入自选。</div>
  </n-modal>
</template>

<script setup lang="ts">
import { h, computed } from 'vue'
import { NModal, NDataTable } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'
import { formatPrice, formatVolume, formatShares, formatSharesChange, formatPremium, priceColor, cleanFundName } from '../utils'

const props = defineProps<{ show: boolean; rows: any[] }>()
const emit = defineEmits<{ 'update:show': [v: boolean] }>()

const BIG_VOLUME = 5000  // 万元：自选里 5000万以上算大额，红色加粗
const isBigVolume = (r: any) => Number(r.volume || 0) >= BIG_VOLUME

const columns = computed<DataTableColumns<any>>(() => [
  {
    title: '代码', key: 'fund_code', width: 78,
    render: (r: any) => h('span', { class: 'radar-code' }, r.fund_code)
  },
  {
    title: '名称', key: 'fund_name',
    render: (r: any) => h('span', { class: 'radar-name' }, cleanFundName(r.fund_name || ''))
  },
  {
    title: '成交额(万)', key: 'volume', width: 112, align: 'right',
    sorter: (a: any, b: any) => Number(a.volume || 0) - Number(b.volume || 0),
    defaultSortOrder: 'descend',
    render: (r: any) => h('span', {
      class: 'radar-num' + (isBigVolume(r) ? ' radar-hot' : ''),
      title: '成交额(万元) · 当日'
    }, formatVolume(r.volume))
  },
  {
    title: '新增(万)', key: 'shares_added', width: 100, align: 'right',
    sorter: (a: any, b: any) => Number(a.shares_added || 0) - Number(b.shares_added || 0),
    render: (r: any) => {
      const v = Number(r.shares_added || 0)
      return h('span', {
        class: 'radar-num' + (v > 0 ? ' radar-hot' : ''),
        style: { color: priceColor(v) },
        title: '新增份额(万份) · 正=净申购、负=净赎回'
      }, formatSharesChange(r.shares_added))
    }
  },
  {
    title: '份额(万)', key: 'shares', width: 96, align: 'right',
    render: (r: any) => h('span', { class: 'radar-num muted' }, formatShares(r.shares))
  },
  {
    title: '现价', key: 'realtime_price', width: 80, align: 'right',
    render: (r: any) => {
      const p = Number((r.realtime_price > 0 ? r.realtime_price : r.price) || 0)
      return h('span', { class: 'radar-num' }, p > 0 ? formatPrice(p) : '-')
    }
  },
  {
    title: '实时溢价', key: 'rt_premium', width: 96, align: 'right',
    render: (r: any) => h('span', {
      class: 'radar-num', style: { color: priceColor(Number(r.rt_premium || 0)) }
    }, r.rt_premium != null ? formatPremium(r.rt_premium) : '-')
  }
])
</script>

<style scoped>
.radar-tip { display: flex; flex-direction: column; gap: 3px; margin-bottom: 10px; }
.radar-tip-main { font-size: 13px; font-weight: 700; color: #1f2937; }
.radar-tip-sub { font-size: 12px; color: #6b7280; }
.radar-empty { padding: 18px 0; text-align: center; font-size: 12px; color: #9ca3af; }
.radar-code { font-variant-numeric: tabular-nums; color: #374151; }
.radar-name { font-size: 12px; }
.radar-num { font-variant-numeric: tabular-nums; }
.radar-hot { font-weight: 700; color: #b91c1c; }
.muted { color: #9ca3af; }
</style>
