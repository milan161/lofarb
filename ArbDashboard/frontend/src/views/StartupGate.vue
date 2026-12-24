<template>
  <div class="gate-page">
    <div class="gate-card">
      <!-- 顶部：标题 + 交易日/非交易日 -->
      <div class="gate-head">
        <div>
          <h1 class="gate-title">启动门禁 · 开盘前就绪检查</h1>
          <div class="gate-sub">{{ data?.now || nowText }} · {{ data?.day_note || '正在连接后端 8000…' }}</div>
        </div>
        <div class="gate-badge" :class="badgeClass">{{ badgeText }}</div>
      </div>

      <!-- 非交易日提示 -->
      <div v-if="data && !data.trading_day" class="banner non-trading">
        今日非交易日（周末/节假日）：不要求今日 Woody 因子 / 人民币中间价，最近交易日数据照常展示。
        可直接「进入主看板」，或点「跳过等待」调试程序。
      </div>
      <!-- 后端未响应 -->
      <div v-if="error" class="banner error">
        后端 8000 尚未响应（{{ error }}）—— 正在自动重试…（若刚开机，请等后端窗口启动完成）
      </div>

      <!-- [2026-12-24 东哥定] HRV vs 官方NAV 日误差预警：连续 2 天超 ±0.5% 顶部重点显示 -->
      <div v-if="hrvAlertItem" class="banner hrv-alert">
        <div style="font-weight:700;margin-bottom:2px;">⚠️ HRV 估值偏差预警：连续 2 天 |HRV/NAV−1| &gt; 0.5%</div>
        <div>{{ hrvAlertItem.detail }}</div>
        <div v-if="hrvAlertItem.hint" style="margin-top:3px;">{{ hrvAlertItem.hint }}</div>
      </div>

      <!-- 检查项分组 -->
      <div v-for="g in groups" :key="g.name" class="group">
        <div class="group-title">{{ g.name }}</div>
        <div v-for="it in g.items" :key="it.key" class="row" :class="rowClass(it)">
          <div class="row-icon">{{ icon(it) }}</div>
          <div class="row-main">
            <div class="row-label">
              <span>{{ it.label }}</span>
              <span v-if="it.level === 'advisory'" class="tag advisory">提示</span>
              <span v-if="it.skipped" class="tag skipped">非交易日不要求</span>
            </div>
            <div class="row-detail">{{ it.detail }}</div>
            <div v-if="!it.ok && !it.skipped && it.hint" class="row-hint">{{ it.hint }}</div>
          </div>
          <div class="row-state">{{ stateText(it) }}</div>
        </div>
      </div>

      <!-- 底部操作区 -->
      <div class="gate-foot">
        <div class="foot-status">
          <template v-if="!data && !error">正在连接后端 8000…</template>
          <template v-else-if="error">等待后端恢复（已等待 {{ waitedText }}）</template>
          <template v-else-if="data && data.can_enter">
            ✅ {{ data.trading_day ? '全部必须项已就绪，可以进入主看板' : '非交易日，可直接进入主看板' }}
          </template>
          <template v-else>
            ⏳ 等待中（已等待 {{ waitedText }}）：{{ missingText }}
          </template>
        </div>
        <div class="foot-actions">
          <n-button
            v-if="data && data.trading_day && !data.can_enter"
            size="small"
            :loading="acting === 'pull_arm'"
            @click="doAction('pull_arm')"
          >立即从 ARM 拉取 hsv / 冻结价</n-button>
          <n-button
            v-if="data && data.trading_day && !data.can_enter"
            size="small"
            :loading="acting === 'morning'"
            @click="doAction('morning')"
          >立即重跑清晨刷新</n-button>
          <n-button size="small" @click="confirmSkip">跳过等待，进入主看板</n-button>
          <n-button type="primary" :disabled="!data || !data.can_enter" @click="enter">进入主看板</n-button>
        </div>
      </div>

      <!-- 最近系统事件 -->
      <div v-if="milestones.length" class="milestones">
        <div class="group-title">最近系统事件</div>
        <div v-for="(m, i) in milestones" :key="i" class="ms-line">
          <span class="ms-time">{{ m.time }}</span>
          <span class="ms-level" :class="'lv-' + String(m.level || 'INFO').toLowerCase()">{{ m.level }}</span>
          <span class="ms-msg">{{ m.message }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * [2026-12-19 东哥拍板] 启动门禁页（/startup）
 *
 * 开机后 start_dashboard.bat 打开的就是本页（不是主看板）：
 *   - 逐项列出开盘前必须就绪的客户端（IB / 富途 / 银河QMT，通达信仅提示）与今日数据
 *     （T-1 hsv / CL 冻结价 / 今日 woody / 今日中间价），每 3 秒轮询实时状态。
 *   - 默认「等待」：必须项未全绿时「进入主看板」按钮禁用，不会误导看旧数据。
 *   - 另给「跳过等待，进入主看板」（二次确认）——周末/节假日调试用。
 *   - 非交易日顶部显示「今日非交易日」，今日 woody/汇率标「非交易日不要求」。
 *   - 未就绪时给两个手动按钮：立即从 ARM 拉取 hsv/冻结价、立即重跑清晨刷新。
 */
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { useRouter } from 'vue-router'
import { useDialog, useMessage } from 'naive-ui'
import { NButton } from 'naive-ui'
import { getStartupReadiness, startupAction, getMilestones } from '../api/systemApi'

interface GateItem {
  key: string
  group: string
  label: string
  level: 'required' | 'advisory' | string
  ok: boolean | null
  detail: string
  hint: string
  skipped: boolean
  blocking: boolean
}

interface GateData {
  now: string
  today: string
  trading_day: boolean
  day_note: string
  expected_hsv_date: string | null
  can_enter: boolean
  blocked_count: number
  blocked_keys: string[]
  items: GateItem[]
}

interface Milestone {
  time: string
  level: string
  message: string
}

const router = useRouter()
const dialog = useDialog()
const message = useMessage()

const data = ref<GateData | null>(null)
const milestones = ref<Milestone[]>([])
const error = ref('')
const startedAt = ref(Date.now())
const tick = ref(Date.now())
const acting = ref('')
const nowText = ref('')

let pollTimer: ReturnType<typeof setInterval> | null = null
let tickTimer: ReturnType<typeof setInterval> | null = null

const GROUP_ORDER = ['客户端', '数据', '其他']

const groups = computed(() => {
  const items = data.value?.items || []
  const out: { name: string; items: GateItem[] }[] = []
  for (const name of GROUP_ORDER) {
    const list = items.filter((it) => it.group === name)
    if (list.length) out.push({ name, items: list })
  }
  // 兜底：任何未归类的项也展示出来，绝不静默丢项
  const rest = items.filter((it) => !GROUP_ORDER.includes(it.group))
  if (rest.length) out.push({ name: '其他', items: rest })
  return out
})

const hrvAlertItem = computed(() =>
  (data.value?.items || []).find((it) => it.key === 'hrv_nav_err' && it.ok === false) || null)

const badgeText = computed(() => {
  if (!data.value) return '连接中'
  if (data.value.can_enter) return data.value.trading_day ? '已就绪' : '非交易日'
  return `未就绪 ${data.value.blocked_count} 项`
})

const badgeClass = computed(() => {
  if (!data.value) return 'pending'
  return data.value.can_enter ? 'ok' : 'fail'
})

const waitedText = computed(() => {
  const sec = Math.max(0, Math.floor((tick.value - startedAt.value) / 1000))
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return m > 0 ? `${m} 分 ${s} 秒` : `${s} 秒`
})

const missingText = computed(() => {
  const blocked = (data.value?.items || []).filter((it) => it.blocking)
  if (!blocked.length) return ''
  return blocked.map((it) => it.label).join('、')
})

function icon(it: GateItem): string {
  if (it.skipped) return '—'
  if (it.ok) return '✅'
  if (it.blocking) return '❌'
  return '⚠️'
}

function stateText(it: GateItem): string {
  if (it.skipped) return '不要求'
  if (it.ok) return '通过'
  if (it.blocking) return '未就绪'
  return '提示'
}

function rowClass(it: GateItem): string {
  if (it.skipped) return 'skip'
  if (it.ok) return 'ok'
  if (it.blocking) return 'fail'
  return 'warn'
}

async function refresh() {
  try {
    const r = await getStartupReadiness()
    const body = r.data
    if (body && body.status === 'ok' && body.data) {
      data.value = body.data as GateData
      error.value = ''
    } else {
      error.value = (body && body.message) || '接口返回异常'
    }
  } catch (e: any) {
    error.value = e?.message || '请求失败'
  }
}

async function loadMilestones() {
  try {
    const r = await getMilestones()
    if (r.data && r.data.status === 'ok') {
      const arr = Array.isArray(r.data.data) ? r.data.data : []
      milestones.value = arr.slice(0, 6)
    }
  } catch {
    // 里程碑只是辅助信息，失败静默
  }
}

async function doAction(act: 'morning' | 'pull_arm') {
  if (acting.value) return
  acting.value = act
  try {
    const r = await startupAction(act)
    const body = r.data || {}
    if (body.status === 'ok') {
      message.success(body.message || (act === 'morning' ? '已启动清晨刷新' : '已从 ARM 拉取'))
    } else {
      message.warning(body.message || '操作返回异常')
    }
    await refresh()
  } catch (e: any) {
    message.error(e?.message || '操作失败')
  } finally {
    acting.value = ''
  }
}

function enter() {
  if (!data.value?.can_enter) return
  router.push('/dashboard')
}

function confirmSkip() {
  const blocked = (data.value?.items || []).filter((it) => it.blocking)
  const list = blocked.length
    ? blocked.map((it) => `· ${it.label}（${it.detail}）`).join('\n')
    : '（当前没有未就绪的必须项）'
  dialog.warning({
    title: '跳过等待，进入主看板？',
    content:
      `以下必须项尚未就绪：\n${list}\n\n` +
      '主看板可能显示旧数据或缺失数据；程序已对过期基准 fail-closed（不会出假估值、不落假采样）。\n' +
      '确定仍要进入？',
    positiveText: '仍然进入',
    negativeText: '继续等待',
    onPositiveClick: () => {
      router.push('/dashboard')
    }
  })
}

onMounted(() => {
  nowText.value = new Date().toLocaleString('zh-CN', { hour12: false })
  refresh()
  loadMilestones()
  pollTimer = setInterval(() => {
    refresh()
    loadMilestones()
  }, 3000)
  tickTimer = setInterval(() => {
    tick.value = Date.now()
    nowText.value = new Date().toLocaleString('zh-CN', { hour12: false })
  }, 1000)
})

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
  if (tickTimer) clearInterval(tickTimer)
})
</script>

<style scoped>
.gate-page {
  min-height: 100vh;
  background: var(--co-bg);
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding: 28px 16px 40px;
  box-sizing: border-box;
}
.gate-card {
  width: 100%;
  max-width: 920px;
  background: var(--co-surface);
  border: 1px solid var(--co-border);
  border-radius: var(--co-radius);
  box-shadow: var(--co-shadow);
  padding: 20px 22px 18px;
}
.gate-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  border-bottom: 1px solid var(--co-border-soft);
  padding-bottom: 12px;
}
.gate-title {
  margin: 0;
  font-size: 18px;
  color: var(--co-text);
  letter-spacing: 0.5px;
}
.gate-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--co-text-3);
  font-family: var(--co-font-mono);
}
.gate-badge {
  padding: 4px 12px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  white-space: nowrap;
  border: 1px solid transparent;
}
.gate-badge.ok {
  background: var(--co-down-soft);
  color: var(--co-down);
  border-color: var(--co-down);
}
.gate-badge.fail {
  background: var(--co-up-soft);
  color: var(--co-up);
  border-color: var(--co-up);
}
.gate-badge.pending {
  background: var(--co-surface-2);
  color: var(--co-text-3);
  border-color: var(--co-border);
}
.banner {
  margin-top: 12px;
  padding: 8px 12px;
  border-radius: var(--co-radius-sm);
  font-size: 12px;
  line-height: 1.6;
}
.banner.non-trading {
  background: var(--co-accent-soft);
  color: var(--co-accent-text);
  border: 1px solid var(--co-accent);
}
.banner.error {
  background: var(--co-up-soft);
  color: var(--co-up);
  border: 1px solid var(--co-up);
}
/* [2026-12-24 东哥定] HRV vs 官方NAV 日误差预警：门禁顶部重点显示（红条） */
.banner.hrv-alert {
  background: #fff7ed;
  color: #b91c1c;
  border: 1px solid #fdba74;
  border-left: 4px solid #dc2626;
  font-size: 12.5px;
}
.group {
  margin-top: 14px;
}
.group-title {
  font-size: 12px;
  font-weight: 700;
  color: var(--co-accent-text);
  padding: 2px 0 6px;
  border-bottom: 1px solid var(--co-border-soft);
}
.row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 6px;
  border-bottom: 1px dashed var(--co-border-soft);
}
.row:last-child {
  border-bottom: none;
}
.row-icon {
  width: 22px;
  text-align: center;
  font-size: 14px;
  line-height: 20px;
  flex: 0 0 auto;
}
.row-main {
  flex: 1 1 auto;
  min-width: 0;
}
.row-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--co-text);
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.tag {
  font-size: 11px;
  font-weight: 500;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid var(--co-border);
  color: var(--co-text-3);
  background: var(--co-surface-2);
}
.tag.advisory {
  color: var(--co-warn);
  border-color: var(--co-warn);
  background: var(--co-warn-soft);
}
.row-detail {
  margin-top: 2px;
  font-size: 12px;
  color: var(--co-text-2);
  font-family: var(--co-font-mono);
  word-break: break-all;
}
.row-hint {
  margin-top: 3px;
  font-size: 12px;
  color: var(--co-warn);
  line-height: 1.5;
}
.row.fail .row-label {
  color: var(--co-up);
}
.row.warn .row-label {
  color: var(--co-warn);
}
.row.skip .row-label {
  color: var(--co-text-3);
}
.row-state {
  flex: 0 0 auto;
  font-size: 12px;
  font-weight: 700;
  padding-top: 2px;
  min-width: 44px;
  text-align: right;
}
.row.ok .row-state {
  color: var(--co-down);
}
.row.fail .row-state {
  color: var(--co-up);
}
.row.warn .row-state {
  color: var(--co-warn);
}
.row.skip .row-state {
  color: var(--co-text-3);
}
.gate-foot {
  margin-top: 16px;
  padding-top: 12px;
  border-top: 1px solid var(--co-border-soft);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.foot-status {
  font-size: 13px;
  color: var(--co-text-2);
  line-height: 1.5;
}
.foot-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  flex-wrap: wrap;
}
.milestones {
  margin-top: 16px;
}
.ms-line {
  display: flex;
  gap: 8px;
  font-size: 12px;
  padding: 3px 0;
  color: var(--co-text-2);
  line-height: 1.5;
}
.ms-time {
  flex: 0 0 64px;
  font-family: var(--co-font-mono);
  color: var(--co-text-3);
}
.ms-level {
  flex: 0 0 64px;
  font-weight: 700;
  font-size: 11px;
  color: var(--co-text-3);
}
.ms-level.lv-success {
  color: var(--co-down);
}
.ms-level.lv-warning {
  color: var(--co-warn);
}
.ms-level.lv-error {
  color: var(--co-up);
}
.ms-msg {
  flex: 1 1 auto;
  word-break: break-all;
}
</style>
