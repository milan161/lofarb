<template>
  <div class="silver-ratio-page">
    <n-card :bordered="false" class="shadow-soft" size="small">
      <template #header>
        <div style="display: flex; align-items: center; gap: 12px;">
          <n-icon size="20" color="#d97706"><TrendingUp /></n-icon>
          <span style="font-size: 16px; font-weight: bold; color: #d97706;">白银比价监控 (161226)</span>
          <n-tag :type="silverRatioData.length > 0 ? 'success' : 'warning'" size="small" round>
            {{ silverRatioData.length }} 条数据
          </n-tag>
        </div>
      </template>

      <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 0 0 12px 0;">
        <p style="font-size: 12px; color: #6b7d70; margin: 0;">
          比价公式: (AG_settle ÷ 1000 × 31.1035 ÷ USDCNY) ÷ SI_close &nbsp;|&nbsp;
          31.1035 = 金衡盎司/克转换系数 &nbsp;|&nbsp;
          汇率：在岸价 (USDCNY)，同步 Woody 算法
        </p>
        <!-- [AI-2026-12-06] 表格按需展开：默认只看比价曲线，点此按钮才显示历史比价数据表（覆盖图表） -->
        <n-button size="small" secondary type="primary" @click="toggleTable" style="flex-shrink: 0;">
          {{ showTable ? '收起数据' : '历史比价数据' }}
        </n-button>
      </div>

      <div v-if="silverRatioLoading" style="text-align: center; padding: 40px; color: #8f9d90;">
        <n-spin size="small" />
        <span style="margin-left: 8px;">加载中...</span>
      </div>

      <template v-else>
        <!-- 比价趋势图：[AI-2026-12-06] 与表格互斥——点「历史比价数据」后表格覆盖此图 -->
        <div v-if="!showTable && chartData.dates.length > 0" style="height: calc(85vh - 190px); min-height: 280px;">
          <v-chart :option="chartOption" autoresize style="height: 100%; width: 100%;" />
        </div>

        <!-- 数据表格：[AI-2026-12-06] 点击按钮后覆盖图表位置，撑满弹窗高度 -->
        <div v-if="showTable" style="overflow-x: auto; height: calc(85vh - 190px); min-height: 280px; overflow-y: auto;">
          <n-empty v-if="silverRatioData.length === 0" description="暂无比价数据" />
          <!-- [AI-2026-10-12 重做 表头统一蓝底/字体token] 表头行背景 #fbf8f1→#efeae0、表头文字→#2f5d7a（tr 上设 color 继承给全部 th）；内联裸 monospace 字体 → var(--co-font-mono)；padding 6px 8px 不变 -->
          <!-- [AI-2026-10-12 重做] 旧 dist 形态：tr 去掉 color 继承，7 个 th 各自内联表头蓝（「比价」列保留 color+bold） -->
          <table v-else style="width: 100%; border-collapse: collapse; font-size: 12px; font-family: var(--co-font-mono);">
            <thead>
              <tr style="background: #efeae0; border-bottom: 2px solid #e2dac7; position: sticky; top: 0; z-index: 1;">
                <th style="padding: 6px 8px; text-align: left; color: #2f5d7a;">日期</th>
                <th style="padding: 6px 8px; text-align: right; color: #2f5d7a;">AG收盘(¥/kg)</th>
                <th style="padding: 6px 8px; text-align: right; color: #2f5d7a;">成交量(手)</th>
                <th style="padding: 6px 8px; text-align: right; color: #2f5d7a;">AG结算(¥/kg)</th>
                <th style="padding: 6px 8px; text-align: right; color: #2f5d7a;">SI($/oz)</th>
                <th style="padding: 6px 8px; text-align: right; color: #2f5d7a;">USDCNY(在岸)</th>
                <th style="padding: 6px 8px; text-align: right; color: #2f5d7a; font-weight: bold;">比价</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, idx) in silverRatioData" :key="idx"
                  :style="{ background: row.ratio ? '#fffbeb' : '#fbf8f1', borderBottom: '1px solid #f8f4ec' }">
                <td style="padding: 4px 8px;">{{ row.date ? row.date.substring(5) : '-' }}</td>
                <td style="padding: 4px 8px; text-align: right;">{{ row.ag_close != null ? row.ag_close.toFixed(2) : '-' }}</td>
                <td style="padding: 4px 8px; text-align: right;">{{ row.ag_volume != null ? row.ag_volume.toLocaleString() : '-' }}</td>
                <td style="padding: 4px 8px; text-align: right;">{{ row.ag_settle != null ? row.ag_settle.toFixed(2) : '-' }}</td>
                <td style="padding: 4px 8px; text-align: right;">{{ row.si_close != null ? row.si_close.toFixed(2) : '-' }}</td>
                <td style="padding: 4px 8px; text-align: right;">{{ row.usd_cny_spot != null ? row.usd_cny_spot.toFixed(4) : '-' }}</td>
                <td style="padding: 4px 8px; text-align: right; font-weight: bold; color: #d97706;">
                  {{ row.ratio != null ? row.ratio.toFixed(4) : '-' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </n-card>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { NCard, NTag, NIcon, NEmpty, NSpin, NButton } from 'naive-ui'
import { TrendingUp } from 'lucide-vue-next'
import { use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { LineChart } from 'echarts/charts'
import { TitleComponent, TooltipComponent, GridComponent, LegendComponent, DataZoomComponent } from 'echarts/components'
import VChart from 'vue-echarts'
import { getSilverRatio } from '../api'

use([CanvasRenderer, LineChart, TitleComponent, TooltipComponent, GridComponent, LegendComponent, DataZoomComponent])

const silverRatioData = ref<any[]>([])
const silverRatioLoading = ref(false)
// [AI-2026-12-06] 历史数据表按需展开：默认只看比价曲线，点右上角按钮才显示表格
const showTable = ref(false)
const toggleTable = () => { showTable.value = !showTable.value }

const chartData = computed(() => {
  const dates: string[] = []
  const ratios: number[] = []
  const agPrices: number[] = []
  const siPrices: number[] = []

  // 倒序：从旧到新
  const sorted = [...silverRatioData.value].reverse()
  for (const row of sorted) {
    if (row.ratio != null) {
      dates.push(row.date ? row.date.substring(5) : '')
      ratios.push(row.ratio)
      agPrices.push(row.ag_settle ?? row.ag_close ?? 0)
      siPrices.push(row.si_close ?? 0)
    }
  }
  return { dates, ratios, agPrices, siPrices }
})

const chartOption = computed(() => ({
  tooltip: {
    trigger: 'axis',
    backgroundColor: 'rgba(255,255,255,0.95)',
    borderColor: '#e2dac7',
    textStyle: { fontSize: 12 },
    formatter: (params: any[]) => {
      if (!params || params.length === 0) return ''
      const date = params[0].axisValue
      let html = `<strong>${date}</strong><br/>`
      for (const p of params) {
        html += `${p.marker} ${p.seriesName}: ${p.value}`
        if (p.seriesName === '比价') html += 'x'
        if (p.seriesName.startsWith('SI')) html += '$'
        html += '<br/>'
      }
      return html
    }
  },
  legend: {
    // [AI-2026-12-06] 只留比价+SI 两条线（AG 绝对价~15000 与另两者量级差万倍，叠图难读）
    data: ['比价', 'SI($/oz)'],
    top: 0,
    textStyle: { fontSize: 11 }
  },
  grid: { left: 50, right: 55, top: 30, bottom: 30 },
  xAxis: {
    type: 'category',
    data: chartData.value.dates,
    axisLabel: { rotate: 30, fontSize: 10 }
  },
  yAxis: [
    {
      type: 'value',
      name: '比价',
      nameTextStyle: { fontSize: 10 },
      axisLabel: { fontSize: 10 },
      splitLine: { lineStyle: { type: 'dashed', color: '#e2dac7' } }
    },
    {
      // [AI-2026-12-06] SI 独立右轴：SI≈40~70 自适应量级，黑色实线，与左轴比价各自清晰
      type: 'value',
      name: 'SI($/oz)',
      position: 'right',
      nameTextStyle: { fontSize: 10, color: '#000' },
      axisLabel: { fontSize: 10, color: '#000' },
      axisLine: { show: true, lineStyle: { color: '#000' } },
      splitLine: { show: false },
      scale: true
    }
  ],
  dataZoom: [
    { type: 'inside', start: 0, end: 100 },
    { type: 'slider', start: 0, end: 100, height: 20, bottom: 0 }
  ],
  series: [
    {
      name: '比价',
      type: 'line',
      data: chartData.value.ratios,
      smooth: true,
      symbol: 'circle',
      symbolSize: 4,
      lineStyle: { width: 2, color: '#d97706' },
      itemStyle: { color: '#d97706' },
      areaStyle: {
        color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
          colorStops: [{ offset: 0, color: 'rgba(217,119,6,0.25)' }, { offset: 1, color: 'rgba(217,119,6,0.02)' }] }
      }
    },
    {
      name: 'SI($/oz)',
      type: 'line',
      yAxisIndex: 1,  // [AI-2026-12-06] 独立 SI 右轴，黑色实线；AG 曲线已删（量级差万倍叠图难读）
      data: chartData.value.siPrices,
      smooth: true,
      symbol: 'none',
      lineStyle: { width: 1.5, color: '#000000', type: 'solid' },
      itemStyle: { color: '#000000' }
    }
  ]
}))

const fetchSilverRatio = async () => {
  silverRatioLoading.value = true
  try {
    const res = await getSilverRatio()
    if (res.data.status === 'ok') {
      silverRatioData.value = res.data.data || []
    }
  } catch (e) {
    silverRatioData.value = []
  } finally {
    silverRatioLoading.value = false
  }
}

onMounted(() => {
  fetchSilverRatio()
})
</script>

<style scoped>
/* [AI-2026-11-14] 加 height/overflow：本组件既可能独立成页，也被塞进 n-modal（高 85vh）。
   固定高度 + 内部滚动，弹窗才不会撑出视口、看起来像常驻卡片。 */
.silver-ratio-page { padding: 12px; height: 100%; overflow-y: auto; box-sizing: border-box; }
.shadow-soft { box-shadow: 0 4px 20px rgba(0, 0, 0, 0.04); border-radius: 12px; }
</style>
