<template>
  <n-layout position="absolute" style="height: 100vh; display: flex; flex-direction: column;">
    <!-- [2026-12-20 东哥定] 全局顶栏：ArbTest + 三个主菜单 + 行情源状态灯，全部放同一行 -->
    <div class="app-topbar">
      <div class="logo">
        <n-avatar round :size="30" :color="'var(--primary-color)'"
          style="font-weight: bold; color: white;">ARB</n-avatar>
        <span class="logo-text">ArbTest</span>
      </div>
      <n-menu
        v-model:value="activeKey"
        mode="horizontal"
        :options="menuOptions"
        :theme-overrides="menuThemeOverrides"
        class="top-menu"
      />
      <!-- [2026-12-20 东哥定] 时钟 + 三个汇率中间价放到顶栏空白处（原看板汇率卡已删）。
           汇率随 fetchRates 定时刷新，时钟每秒走；涨红跌绿沿用 --co-up/--co-down token。 -->
      <div class="top-rates">
        <span class="rate-clock">{{ currentDate }} <b>{{ currentTime }}</b></span>
        <span class="rate-item">USD <b>{{ rates.usd_cny_mid || '-' }}</b>
          <i :class="rates.usd_change >= 0 ? 'up' : 'down'">{{ formatChange(rates.usd_change) }}</i></span>
        <span class="rate-item">HKD <b>{{ rates.hkd_cny_mid || '-' }}</b>
          <i :class="rates.hkd_change >= 0 ? 'up' : 'down'">{{ formatChange(rates.hkd_change) }}</i></span>
        <span class="rate-item">JPY <b>{{ rates.jpy_cny_mid || '-' }}</b>
          <i :class="rates.jpy_change >= 0 ? 'up' : 'down'">{{ formatChange(rates.jpy_change) }}</i></span>
      </div>
      <div class="top-right">
        <div v-if="showDataAlert" class="nav-alert-bar">
          <n-icon size="14" color="#a9790f"><AlertTriangle /></n-icon>
          <span>{{ navAlertText }}</span>
        </div>
        <!-- [2026-12-07 东哥定] IB 未买行情订阅 → XOP 等零 tick 属预期，常驻提示 -->
        <div v-if="ibQuoteAlert" class="nav-alert-bar"
          title="IB 行情未订阅，外盘价走富途免费行情；如需 IB 价请自行购买行情订阅">
          <n-icon size="14" color="#a9790f"><AlertTriangle /></n-icon>
          <span>IB 行情未订阅，外盘价走富途</span>
        </div>
        <!-- [2026-12-20 东哥定] 状态灯与 8001 顶栏同款：只显示当前连接状态，不再有可点按键。
             连接由 8000 自动守护完成；客户端没起就显示「未连」，门禁页 /startup 会提示去启动。 -->
        <span class="src-lamp" :class="hasIb ? 'on' : 'off'"
          :title="hasIb ? 'IB 行情已连接（自动守护）' : 'IB Gateway/TWS 未连接：请先启动客户端，程序会自动连'">
          {{ hasIb ? '✓ IB就绪' : '✗ IB未连' }}
        </span>
        <span class="src-lamp" :class="hasFutu ? 'on' : 'off'"
          :title="hasFutu ? '富途行情已连接（自动守护）' : '富途 OpenD 未连接：请先启动客户端，程序会自动连'">
          {{ hasFutu ? '✓ 富途就绪' : '✗ 富途未连' }}
        </span>
      </div>
    </div>

    <!-- [2026-12-20 东哥定] 系统日志卡片已删除；菜单/状态灯全在顶栏，侧栏整体撤掉，内容区铺满全宽 -->
    <n-layout-content
      content-style="padding: 10px; background-color: var(--co-bg); height: calc(100vh - 44px); overflow: auto;"
    >
      <router-view v-slot="{ Component }">
        <transition name="fade" mode="out-in">
          <component :is="Component" />
        </transition>
      </router-view>
    </n-layout-content>
  </n-layout>
</template>

<script setup lang="ts">
import { ref, h, onMounted, onUnmounted, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { storeToRefs } from 'pinia'
import {
  NLayout,
  NLayoutContent,
  NMenu,
  NAvatar,
  NIcon
} from 'naive-ui'
import { AlertTriangle } from 'lucide-vue-next'
import { useMarketStore } from '../store'

// [2026-12-09 东哥反馈] 进入「持仓穿透」后左上阴影仍停在「套利看板」：
//   activeKey 写死 'dashboard'，且菜单 label 用 RouterLink（router-link 点击不触发 n-menu 的 update:value）。
//   改为跟随真实路由派生：/dashboard→套利看板、/penetration 或 /holding-analysis 等→持仓穿透、/etf-rotation→ETF轮动。
const route = useRoute()
const _pathToMenuKey = (p: string): string => {
  if (p.startsWith('/etf-rotation')) return 'etf-rotation'
  if (p.startsWith('/penetration') || p.startsWith('/holding-analysis')) return 'penetration'
  return 'dashboard'
}
const activeKey = ref(_pathToMenuKey(route.path))
watch(() => route.path, (p) => { activeKey.value = _pathToMenuKey(p) })

// [AI-2026-08-07] 压缩菜单行高：naive-ui 菜单项高度由主题变量 itemHeight 控制(默认42px)，
// 单改 padding 无效(项高固定、内容垂直居中)，必须覆写 itemHeight 才能真正变矮。
const menuThemeOverrides = {
  itemHeight: '32px'
}

const showDataAlert = ref(false)
const navAlertText = ref('')
const ibQuoteAlert = ref(false)

const marketStore = useMarketStore()

// [2026-11-24] 通达信/银河QMT/国金QMT 三个按钮已删，对应 hasTdx/hasGalaxy/hasGuojin 不再解构。
const { hasIb, hasFutu } = storeToRefs(marketStore)



// [2026-12-20] IB/富途 侧栏按键已删，重连函数一并移除：
//   行情连接由 market_data_service 的守护线程自动完成（探到客户端端口就连、断线自愈），
//   状态由下方 marketStore.fetchOverview() 每 30s 轮询；客户端没起时看 /startup 门禁页。

// [2026-12-20 东哥定] 侧栏「系统日志」卡片已删除：milestones 轮询与过滤逻辑一并移除。

// [2026-12-20 东哥定] 时钟 + 三个汇率中间价：整块从 Dashboard 搬来，顶栏全局常驻。
const currentDate = ref('')
const currentTime = ref('')
const rates = ref({
  usd_cny_mid: '', hkd_cny_mid: '', jpy_cny_mid: '',
  usd_change: 0, hkd_change: 0, jpy_change: 0
})
let clockTimer: any = null
let ratesTimer: any = null

const updateTime = () => {
  const now = new Date()
  currentDate.value = now.toLocaleDateString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit' })
  currentTime.value = now.toLocaleTimeString('zh-CN', { hour12: false })
}
const formatChange = (val: number) => {
  if (val === undefined || val === null) return '-'
  return `${val >= 0 ? '+' : ''}${val.toFixed(2)}%`
}
const fetchRates = async () => {
  try {
    const res = await fetch('/api/market/overview')
    const data = await res.json()
    if (data.status === 'ok') {
      rates.value.usd_cny_mid = data.data?.rates?.usd_cny_mid || '-'
      rates.value.hkd_cny_mid = data.data?.rates?.hkd_cny_mid || '-'
      rates.value.jpy_cny_mid = data.data?.rates?.jpy_cny_mid || '-'
      rates.value.usd_change = data.data?.usd_change || 0
      rates.value.hkd_change = data.data?.hkd_change || 0
      rates.value.jpy_change = data.data?.jpy_change || 0
    }
  } catch (e) { /* 汇率取失败保留上次值 */ }
}

const fetchNavAlert = async () => {
  try {
    const res = await fetch('/api/system/nav-status')
    const data = await res.json()
    if (data.status === 'ok') {
      const todayUpdated = data.data.today_updated
      const lastTime = data.data.last_updated_time
      const now = new Date()
      const hour = now.getHours()
      const isWeekend = now.getDay() === 0 || now.getDay() === 6
      if (!isWeekend && hour >= 15 && !todayUpdated) {
        showDataAlert.value = true
        navAlertText.value = '今日净值尚未补采，部分基金可能显示过期数据'
      } else if (!isWeekend && hour >= 15 && todayUpdated) {
        showDataAlert.value = true
        navAlertText.value = `今日净值已更新 (${lastTime})`
      } else {
        showDataAlert.value = false
      }
      // [2026-12-07] IB 行情未订阅状态：未买订阅 → 零 tick 属预期，顶部栏常驻提示
      ibQuoteAlert.value = !!(data.data.ib_quote_unavailable && data.data.ib_quote_unavailable.active)
    }
  } catch (e) { /* ignore */ }
}

onMounted(() => {
  fetchNavAlert()
  setInterval(fetchNavAlert, 300000)
  // [AI-2026-07-15] 定期刷新数据源连接状态，避免 IB/富途退出后标签仍显示绿色
  marketStore.fetchOverview()
  setInterval(() => marketStore.fetchOverview(), 30000)
  // [2026-12-20] 顶栏时钟 + 汇率：时钟每秒走，汇率 30s 刷一次
  updateTime()
  clockTimer = setInterval(updateTime, 1000)
  fetchRates()
  ratesTimer = setInterval(fetchRates, 30000)
})
onUnmounted(() => {
  if (clockTimer) clearInterval(clockTimer)
  if (ratesTimer) clearInterval(ratesTimer)
})

const menuOptions = [
  {
    label: () => h(RouterLink, { to: '/dashboard' }, { default: () => '套利看板' }),
    key: 'dashboard'
  },
  // [AI-2026-10-09 东哥拍板] 删除「信号监视(auto-trade)」「盘后对账(ledger)」两项侧边栏入口：
  //   两者均为交易台能力（规则引擎 / 套利账本），按目标架构已归属 LOFTrader(:5174)，
  //   不应出现在 LOFarb(数据/估值/看板)。路由与页面保留未删（后端端点仍供 LOFTrader 透传调用），
  //   仅移除 LOFarb 侧边栏暴露的入口，求稳可逆。
  // [AI-2026-11-28 东哥拍板] 「原油穿透」改名「持仓穿透」，并入 164824 印度：
  //   一张表 + 基金种类列（oil/india），点行按种类路由详情页。不再单列「印度持仓」菜单。
  {
    label: () => h(RouterLink, { to: '/penetration' }, { default: () => '持仓穿透' }),
    key: 'penetration'
  },
  {
    label: () => h(RouterLink, { to: '/etf-rotation' }, { default: () => 'ETF轮动' }),
    key: 'etf-rotation'
  }
  // [AI-2026-10-09 东哥拍板] 「后台维护」整页迁至 LOFTrader(:5174)：
  //   导出 / 补采 / 重算 属**人工运维交互**，只有本机跑得起来，ARM 展示副本上无意义。
  //   数据侧能力不变 —— 页面仍在 LOFarb :8000，本机只是经 lofarb_proxy 透传调用。
]
</script>

<style scoped>
/* [2026-12-20 东哥定] 顶栏：ArbTest + 三个主菜单 + 状态灯同一行 */
.app-topbar {
  height: 44px; flex: 0 0 44px;
  display: flex; align-items: center; gap: 10px;
  padding: 0 12px; border-bottom: 1px solid var(--co-border);
  background: var(--co-surface);
}
.logo { height: 44px; display: flex; align-items: center; gap: 8px; flex: 0 0 auto; }
.logo-text { font-size: 17px; font-weight: 800; white-space: nowrap; background: linear-gradient(120deg, #24596f, #16786a); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
/* [2026-12-20 东哥定] 限制菜单宽度：naive-ui horizontal menu 内部会 flex:1 撑满容器，
   不限制就会吞掉右侧空白把汇率挤到最右。三项菜单自然宽度约 260px，给 280px 足够。 */
.top-menu { flex: 0 0 340px; width: 340px; }
/* [2026-12-20 东哥定] 顶栏空白处放时钟 + 三汇率：紧凑、不换行、小屏可整体隐藏 */
.top-rates { display: flex; align-items: center; justify-content: flex-start; gap: 12px; margin-left: 16px; font-size: 12px; white-space: nowrap; flex: 0 0 auto; }
.rate-clock { color: var(--co-text-3); font-family: var(--co-font-mono); }
.rate-clock b { color: var(--co-text-2); font-weight: 700; margin-left: 2px; }
.rate-item { color: var(--co-text-3); }
.rate-item b { color: var(--co-text-1, var(--co-text-2)); font-weight: 700; margin: 0 3px; font-variant-numeric: tabular-nums; }
.rate-item i { font-style: normal; font-weight: 700; }
.rate-item i.up { color: var(--co-up); }
.rate-item i.down { color: var(--co-down); }
@media (max-width: 1280px) { .top-rates { display: none; } }
.top-right { margin-left: auto; display: flex; align-items: center; gap: 8px; min-width: 0; flex: 0 0 auto; }
.src-lamp { white-space: nowrap; font-size: 12px; font-weight: 700; cursor: default; }
.src-lamp.on { color: var(--co-down); }
.src-lamp.off { color: var(--co-warn); }
:deep(.n-menu-item-content--selected) { background-color: var(--primary-light) !important; }
:deep(.n-menu-item-content--selected .n-menu-item-content-header a) { color: var(--primary-color) !important; }
:deep(.n-menu-item) { height: 32px !important; }
:deep(.n-menu-item-content) { border-radius: 8px; margin: 0 8px; color: var(--co-text-2); font-weight: 650; }
/* [AI-2026-10-06 三轮·东哥定调] 菜单删图标+缩字体（12px），150px 宽度下四字菜单不再截断 */
:deep(.n-menu .n-menu-item-content-header) { font-size: 12px !important; }
:deep(.n-menu .n-menu-item-content-header a) { font-size: 12px !important; }
.nav-alert-bar {
  display: flex; align-items: center; gap: 6px;
  font-size: 12px; color: var(--co-warn);
  background: var(--co-warn-soft); border: 1px solid var(--co-border);
  padding: 2px 12px; border-radius: 12px;
}
.fade-enter-active, .fade-leave-active { transition: opacity 0.2s ease; }
.fade-enter-from, .fade-leave-to { opacity: 0; }
</style>
