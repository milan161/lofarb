<template>
  <!-- 无事静默：0 条未解决时整块不渲染 -->
  <div v-if="total > 0 || expanded" class="ops-dock">
    <!-- 折叠胶囊 -->
    <button v-if="!expanded" class="ops-pill" :class="pillClass" @click="open" :title="tooltip">
      <span class="ops-dot"></span>
      <span class="ops-count">{{ total }}</span>
      <span class="ops-label">{{ errorN > 0 ? '系统异常' : '系统提醒' }}</span>
    </button>

    <!-- 展开面板 -->
    <div v-else class="ops-panel">
      <div class="ops-head" :class="pillClass">
        <span class="ops-head-title">
          系统提醒
          <em v-if="errorN">{{ errorN }} 严重</em>
          <em v-if="warnN" class="warn">{{ warnN }} 注意</em>
        </span>
        <span class="ops-head-actions">
          <button class="ops-mini" @click="refresh" :disabled="loading" title="重新拉取（含 ARM）">
            {{ loading ? '…' : '刷新' }}
          </button>
          <button class="ops-mini" @click="ackAll" title="全部标记已读">清空</button>
          <button class="ops-mini" @click="collapse" title="收起">✕</button>
        </span>
      </div>

      <div v-if="!alerts.length" class="ops-empty">暂无提醒（ARM 结果每 2 分钟同步一次）</div>

      <ul class="ops-list">
        <li v-for="a in alerts" :key="a.id || a.dedup_key" class="ops-item" :class="a.severity">
          <div class="ops-item-main" @click="jump(a)">
            <div class="ops-item-title">
              <span class="ops-sev">{{ sevLabel(a.severity) }}</span>
              <span>{{ a.title }}</span>
            </div>
            <div v-if="a.detail" class="ops-item-detail">{{ a.detail }}</div>
            <div class="ops-item-meta">
              <span>{{ a.updated_at || a.ts }}</span>
              <span v-if="a.source" class="ops-src">{{ srcLabel(a.source) }}</span>
              <span v-if="a.origin === 'arm'" class="ops-arm">ARM</span>
            </div>
          </div>
          <button class="ops-ack" @click.stop="ack(a)" title="标记已读">✓</button>
        </li>
      </ul>

      <div class="ops-foot">
        <span>{{ total }} 条未解决</span>
        <span v-if="armOk === false" class="ops-arm-off">ARM 未连上（仅显示本机）</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import client from '../../api/client'

const router = useRouter()
const alerts = ref<any[]>([])
const summary = ref<any>({ error: 0, warn: 0, info: 0, total: 0 })
const expanded = ref(false)
const loading = ref(false)
const armOk = ref<boolean | undefined>(undefined)
let timer: number | undefined

const total = computed(() => alerts.value.filter((a) => !a.resolved).length)
const errorN = computed(() => alerts.value.filter((a) => a.severity === 'error' && !a.resolved).length)
const warnN = computed(() => alerts.value.filter((a) => a.severity === 'warn' && !a.resolved).length)
const pillClass = computed(() => (errorN.value > 0 ? 'is-error' : warnN.value > 0 ? 'is-warn' : 'is-info'))
const tooltip = computed(() => `${total.value} 条提醒：${errorN.value} 严重 / ${warnN.value} 注意`)

const sevLabel = (s: string) => (s === 'error' ? '严重' : s === 'warn' ? '注意' : '提示')
const SRC: Record<string, string> = {
  holding_integrity: '持仓体检',
  arm_health: 'ARM 健康',
  etf_fetch: 'ETF 抓取',
  hrv: 'HRV',
}
const srcLabel = (s: string) => SRC[s] || s

async function load(silent = true) {
  try {
    const r = await client.get('/api/ops_alerts', { params: { limit: 30 } })
    const d = r.data || {}
    if (d.ok !== false) {
      alerts.value = d.alerts || []
      summary.value = d.summary || summary.value
      armOk.value = d.summary?.arm_ok
    }
  } catch (e) {
    if (!silent) console.warn('[ops-alerts] 拉取失败', e)
  }
}

async function refresh() {
  loading.value = true
  try {
    const r = await client.post('/api/ops_alerts/refresh', null, { params: { limit: 30 } })
    const d = r.data || {}
    if (d.ok !== false) {
      alerts.value = d.alerts || []
      summary.value = d.summary || summary.value
      armOk.value = d.summary?.arm_ok
    }
  } catch { /* 静默 */ } finally {
    loading.value = false
  }
}

async function ack(a: any) {
  if (!a?.id) { alerts.value = alerts.value.filter((x) => x !== a); return }
  try {
    await client.post(`/api/ops_alerts/${a.id}/ack`)
    alerts.value = alerts.value.filter((x) => x !== a)
    if (!total.value) expanded.value = false
  } catch { /* 静默 */ }
}

async function ackAll() {
  try {
    await client.post('/api/ops_alerts/ack_all')
    alerts.value = []
    expanded.value = false
  } catch { /* 静默 */ }
}

function jump(a: any) {
  if (a?.link) router.push(a.link)
}

function open() {
  expanded.value = true
  load()
}
function collapse() {
  expanded.value = false
}

onMounted(() => {
  load()
  // 60s 轮询；标签页不可见时跳过（避免后台空转）
  timer = window.setInterval(() => {
    if (document.visibilityState === 'visible') load()
  }, 60000)
})
onUnmounted(() => {
  if (timer) window.clearInterval(timer)
})
</script>

<style scoped>
.ops-dock {
  position: fixed;
  right: 18px;
  bottom: 18px;
  z-index: 3000;
  font-family: var(--co-font-sans, system-ui, 'Segoe UI', sans-serif);
  font-size: 13px;
}
.ops-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 8px 14px;
  border-radius: 999px;
  border: 1px solid #d5cbb6;
  background: #fffdf8;
  box-shadow: 0 6px 18px rgba(20, 48, 31, 0.14);
  cursor: pointer;
  color: #14301f;
  font-weight: 600;
}
.ops-pill.is-error { border-color: #d85a30; }
.ops-pill.is-warn { border-color: #d9a441; }
.ops-dot {
  width: 8px; height: 8px; border-radius: 50%; background: #2f6f8f;
  animation: ops-blink 1.8s ease-in-out infinite;
}
.is-error .ops-dot { background: #d85a30; }
.is-warn .ops-dot { background: #d9a441; }
@keyframes ops-blink { 0%, 100% { opacity: 1 } 50% { opacity: 0.35 } }
.ops-count { font-size: 14px; }

.ops-panel {
  width: 392px;
  max-height: 460px;
  display: flex;
  flex-direction: column;
  background: #fffdf8;
  border: 1px solid #d5cbb6;
  border-radius: 12px;
  box-shadow: 0 10px 30px rgba(20, 48, 31, 0.18);
  overflow: hidden;
}
.ops-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 9px 12px;
  border-bottom: 1px solid #e7dfd0;
  background: #f4efe3;
}
.ops-head.is-error { background: #fbece6; }
.ops-head.is-warn { background: #fbf4e2; }
.ops-head-title { font-weight: 700; color: #14301f; }
.ops-head-title em { font-style: normal; font-weight: 600; color: #d85a30; margin-left: 8px; font-size: 12px; }
.ops-head-title em.warn { color: #b8801f; }
.ops-head-actions { display: flex; gap: 4px; }
.ops-mini {
  border: 1px solid #d5cbb6; background: #fffdf8; border-radius: 6px;
  padding: 2px 7px; font-size: 12px; color: #2f6f8f; cursor: pointer;
}
.ops-mini:hover { background: #e8eff1; }
.ops-empty { padding: 18px 12px; color: #8a8375; text-align: center; }
.ops-list { list-style: none; margin: 0; padding: 0; overflow-y: auto; }
.ops-item {
  display: flex; gap: 8px; align-items: flex-start;
  padding: 9px 12px; border-bottom: 1px solid #f0ead9;
}
.ops-item:last-child { border-bottom: none; }
.ops-item.error { background: #fffaf8; }
.ops-item-main { flex: 1; cursor: pointer; min-width: 0; }
.ops-item-title { color: #14301f; font-weight: 600; line-height: 1.45; }
.ops-sev {
  display: inline-block; font-size: 11px; font-weight: 700; padding: 0 5px;
  border-radius: 4px; margin-right: 5px; color: #fff; background: #2f6f8f;
}
.ops-item.error .ops-sev { background: #d85a30; }
.ops-item.warn .ops-sev { background: #d9a441; }
.ops-item-detail {
  color: #6b6375; font-size: 12px; margin-top: 3px; line-height: 1.5;
  word-break: break-all;
  /* [AI-2026-12-16 东哥反馈] 详情里的 \n 之前被折叠成一行、全挤在一起；
     pre-line 保留换行、同时允许长行自动折行。 */
  white-space: pre-line;
}
.ops-item-meta {
  display: flex; gap: 8px; align-items: center;
  color: #a09888; font-size: 11px; margin-top: 4px;
}
.ops-src { background: #eef3f5; color: #2f6f8f; padding: 0 5px; border-radius: 4px; }
.ops-arm { background: #efe9f7; color: #6d4fa8; padding: 0 5px; border-radius: 4px; }
.ops-ack {
  border: 1px solid #d5cbb6; background: #fffdf8; border-radius: 6px;
  width: 22px; height: 22px; line-height: 1; color: #5c8a6a; cursor: pointer;
}
.ops-ack:hover { background: #e9f3ec; }
.ops-foot {
  display: flex; justify-content: space-between; gap: 8px;
  padding: 7px 12px; border-top: 1px solid #e7dfd0;
  background: #f8f5ec; color: #8a8375; font-size: 11px;
}
.ops-arm-off { color: #d85a30; }
</style>
