<template>
  <!--
    [2026-12-06 东哥拍板] 原油 LOF「点击核对CL分母」弹窗 —— 8000 与 8001 唯一实现。
    此前 8000 HoldingAnalysis.vue 与 8001 OilHrvDetailModal.vue 各写一份（复制同源已漂移），
    现合并为本组件；逻辑全部走 ../../utils/oilHrv，本文件只负责渲染。

    数据唯一源 = 8000 `/api/fund/{code}/holding-realtime` + `/hedge-exposure`，
    两边都用相对路径 fetch（8001 经 lofarb_proxy 透传，8000 直连），故组件自包含取数，
    父组件只需传 code + show，不必准备数据。只读展示，不写库、不下单。

    props 开关（差异项做成开关，不拆两份实现）：
      showSyncAction  8000=true 显示「立即同步」并 emit('sync-static')；8001=false（交易端不触发运维写操作）
      showPenetration 8000=true 显示「底层 ETF → 实际持有合约月」两表；8001=false（东哥 11-26 定不传交易端）
  -->
  <NModal v-model:show="showRef" preset="card" style="width: 960px; max-width: 96vw;">
    <template #header>
      {{ code }} 对冲（全合约对比）<span
        v-if="modalPriceSeg"
        style="color: #24596f; font-weight: bold; margin-left: 4px;"
      > · 现价 {{ modalPriceSeg.price }}{{ modalPriceSeg.src ? `（${modalPriceSeg.src}）` : '' }}</span>
    </template>

    <div v-if="valuation" style="font-size: 13px;">
      <div style="font-size: 13px; font-weight: bold; margin: 4px 0 6px;">实时估值 · 溢价 · 反算对比（全 CL 合约同屏）</div>
      <!-- [2026-12-20 东哥定] 估值真值口径置顶：下方全合约表是 A/B 对照，展示的是实盘对冲口径/单月对照 -->
      <div v-if="valuation?.hrv_leg" style="font-size: 12px; color: #0f5132; background: #e8f7f0; border-left: 3px solid #16786a; padding: 6px 10px; margin-bottom: 8px;">
        估值真值口径（A 口径）<b>hrv_leg（逐腿真实月 + Brent 腿 BZ）</b>＝
        <b style="font-size: 14px;">{{ Number(valuation.hrv_leg).toFixed(4) }}</b>
        　｜　实时持仓溢价 <b :style="{ color: premiumColor(valuation.hrv_leg_premium, '#0f5132') }">{{ pctText(valuation.hrv_leg_premium, 3) }}</b>
        　｜　累计贡献 <b>{{ pctText(valuation.hrv_leg_change_pct, 2) }}</b>
        　｜　覆盖 <b>{{ valuation.hrv_leg_coverage != null ? (valuation.hrv_leg_coverage * 100).toFixed(0) + '%' : '-' }}</b>
        　｜　每手MCL→LOF <b>{{ legPerLot != null ? legPerLot.toLocaleString() : '-' }}</b> 份
        <span v-if="legShares != null">（{{ Number(mclLots || 0) }}手 → {{ legShares.toLocaleString() }} 份）</span>
        <span v-if="valuation.hrv_leg_stale" style="color: #b45309;"> · 穿透快照过期</span>
        <span v-if="Array.isArray(valuation.hrv_leg_missing) && valuation.hrv_leg_missing.length" style="color: #b45309;"> · {{ valuation.hrv_leg_missing.length }} 处回落</span>
        <div style="font-weight: normal; margin-top: 3px;">下方按 CL 合约月展开的行只作 A/B 对照（全腿假设同一月）；SmartTrade 显示、分时曲线、自动砸单信号均以本行为准。</div>
      </div>
      <!-- [2026-12-06 东哥定] 手数行压成一行：标签不换行 + 输入框紧跟 + 说明文字左侧起排不换行（节约纵向空间） -->
      <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 8px; flex-wrap: nowrap;">
        <span style="font-size: 12px; color: #6b7d70; white-space: nowrap; flex: 0 0 auto;">做空 MCL 手数（统一用于下方反算）</span>
        <NInputNumber v-model:value="mclLots" :min="0" :step="1" size="small" style="width: 110px; flex: 0 0 auto;" />
        <span
          style="font-size: 11px; color: #8f9d90; flex: 1 1 auto; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;"
          title="合约按 YYMM 排（如 2611/2612/2701）；Brent 同月敞口以同月 CL 价跨品种对冲，并入对应 CL 行（标「Brent同月」）。弹窗打开期间每 20 秒自动刷新，关闭即停。"
        >合约按 YYMM 排序；默认对冲合约 = WTI 敞口最大月（标「本月对冲」），近月只作对照；Brent 同月以同月 CL 跨品种对冲（标「Brent同月」）；每 20 秒自动刷新，关闭即停。</span>
      </div>

      <!-- 基础数据条：β/基准日/基准静态估值 对所有合约相同，只显示一次 -->
      <div style="font-size: 12px; color: #4a5f52; background: #f8f4ec; border-radius: 4px; padding: 6px 10px; margin-bottom: 8px;">
        <span style="font-weight: bold; color: #1f3b2a;">基础数据：</span>
        <span title="仓位系数 β = 季报有效权重和；后端 hrv_leg_pos_pct 已是百分数（95.21 = 95.21%）" style="cursor: help; border-bottom: 1px dotted #8f9d90;">仓位系数 β</span> <b>{{ valuation?.hrv_leg_pos_pct != null ? Number(valuation.hrv_leg_pos_pct).toFixed(2) + '%' : (firstContract?.valid_weight_sum != null ? (firstContract.valid_weight_sum * 100).toFixed(2) + '%' : '-') }}</b>
        　｜　基准日 <b>{{ firstContract?.base_date || firstContract?.freeze_trade_date || '-' }}</b>
        　｜　基准静态估值 <b>{{ firstContract?.base_nav != null ? Number(firstContract.base_nav).toFixed(4) : '-' }}</b>
      </div>

      <!-- 基准日落后警示：8000 可点「立即同步」，8001 只提示去 8000 核对（交易端不触发运维写操作） -->
      <div v-if="staleness?.is_stale" :style="{
        fontSize: '12px', borderRadius: '4px', padding: '6px 10px', marginBottom: '8px',
        background: staleness.healing ? '#fef3c7' : '#fee2e2',
        border: '1px solid ' + (staleness.healing ? '#fcd34d' : '#fca5a5'),
        color: staleness.healing ? '#92400e' : '#991b1b',
      }">
        <template v-if="staleness.healing">
          ⏳ 基准日 <b>{{ staleness.base_date }}</b> 落后于应有日期 <b>{{ staleness.expected }}</b> ——
          正在从 ARM 补拉最新持仓静态估值（约 10 秒），自动刷新中…
        </template>
        <template v-else>
          ⚠️ 基准日 <b>{{ staleness.base_date }}</b> 落后于应有日期 <b>{{ staleness.expected }}</b>
          （{{ staleness.reason }}）。<template v-if="showSyncAction">
            ARM 侧可能尚未算完或今日非美股交易日。
            <a href="javascript:void(0)" style="color: #991b1b; text-decoration: underline;" @click="emit('sync-static')">立即同步</a>
          </template><template v-else>请到 8000 持仓分析页核对/同步。</template>
        </template>
      </div>

      <!-- 本月实盘对冲合约（= WTI 敞口最大月，非近月） -->
      <div v-if="hedgeMonth" style="font-size: 12px; color: #16786a; background: #ecfeff; border-left: 3px solid #5fa3b5; padding: 6px 10px; margin-bottom: 8px;">
        本月实盘对冲合约 = <b>CL {{ hedgeMonth }}（{{ contractMonthLabel(hedgeMonth) }}）</b>
        <template v-if="hedgeMonthWeight != null">，占 WTI 书 <b>{{ hedgeMonthWeight }}%</b></template>
        —— WTI 敞口最大月，已取代近月成为默认；近月
        <b>CL {{ frontMonth }}</b> 无任何腿持有、到期即滚，只作曲线锚点与对照。
      </div>

      <!-- [2026-12-24 东哥定] 估值篮子逐腿（hrv_leg_legs）从 8001 雷达首页卡片移入本弹窗（8001 雷达「核对」传 show-legs） -->
      <template v-if="showLegs">
        <div style="font-size: 13px; font-weight: bold; margin: 8px 0 4px;">
          估值篮子逐腿（8000 穿透 hrv_leg_legs · 实时）
          <span style="font-size: 11px; font-weight: normal; color: #8f9d90;"> · 基准价 = 基准日冻结价（{{ hedgeMonth || '对冲月' }} 腿取 1130 冻点），现价 = 实时价；随本弹窗每 20 秒刷新</span>
        </div>
        <div v-if="legs.length" style="overflow-x: auto;">
          <table style="width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 6px;">
            <thead>
              <tr style="background: #eff6ff; color: #1e40af; font-size: 12px;">
                <th style="padding: 7px 8px; text-align: left; white-space: nowrap;">腿</th>
                <th style="padding: 7px 8px; text-align: right; white-space: nowrap;">月</th>
                <th style="padding: 7px 8px; text-align: center; white-space: nowrap;">源</th>
                <th style="padding: 7px 8px; text-align: center; white-space: nowrap;">价格源</th>
                <th style="padding: 7px 8px; text-align: right; white-space: nowrap;">基准价</th>
                <th style="padding: 7px 8px; text-align: right; white-space: nowrap;">现价</th>
                <th style="padding: 7px 8px; text-align: right; white-space: nowrap;">涨跌</th>
                <th style="padding: 7px 8px; text-align: right; white-space: nowrap;" title="该腿在所属 ETF 内的持仓占比（share）">权重</th>
                <th style="padding: 7px 8px; text-align: center; white-space: nowrap;">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(l, i) in legs" :key="i" style="border-bottom: 1px solid #eff6ff;">
                <td style="padding: 6px 8px; font-family: var(--co-font-mono, monospace); font-weight: bold; color: #1e40af; white-space: nowrap;">{{ l.symbol }}</td>
                <td style="padding: 6px 8px; text-align: right; font-family: var(--co-font-mono, monospace); white-space: nowrap;">{{ l.month }}</td>
                <td style="padding: 6px 8px; text-align: center; font-family: var(--co-font-mono, monospace); white-space: nowrap;">{{ l.src }}</td>
                <td style="padding: 6px 8px; text-align: center; font-family: var(--co-font-mono, monospace); white-space: nowrap;">{{ l.price_src }}</td>
                <td style="padding: 6px 8px; text-align: right; font-family: var(--co-font-mono, monospace); white-space: nowrap;">{{ l.base_price != null ? Number(l.base_price).toFixed(3) : '-' }}</td>
                <td style="padding: 6px 8px; text-align: right; font-family: var(--co-font-mono, monospace); white-space: nowrap;">{{ l.now_price != null ? Number(l.now_price).toFixed(3) : '-' }}</td>
                <td style="padding: 6px 8px; text-align: right; font-family: var(--co-font-mono, monospace); font-weight: bold; white-space: nowrap;"
                    :style="{ color: l.chg_pct == null ? '#64748b' : (Number(l.chg_pct) >= 0 ? '#dc2626' : '#16a34a') }">
                  {{ l.chg_pct == null ? '-' : ((Number(l.chg_pct) >= 0 ? '+' : '') + Number(l.chg_pct).toFixed(2) + '%') }}
                </td>
                <td style="padding: 6px 8px; text-align: right; font-family: var(--co-font-mono, monospace); white-space: nowrap;">{{ l.share != null ? Number(l.share).toFixed(2) : '-' }}</td>
                <td style="padding: 6px 8px; text-align: center; font-family: var(--co-font-mono, monospace); color: #64748b; white-space: nowrap;">{{ l.status }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else style="font-size: 12px; color: #94a3b8; margin-bottom: 8px;">该基金暂无逐腿篮子（hrv_leg_legs 未就绪）</div>
        <div style="font-size: 11px; color: #8f9d90; line-height: 1.7; margin-bottom: 10px;">
          读法：V 是整只基金一篮子资产加权估值（上面这些腿加权），H 只是对冲合约 {{ hedgeMonth || '本月合约' }} 一个价格。油价波动时各腿跌幅不同（Brent 腿、WTI 多个月份各有涨跌），加总 V 的涨跌 ≠ H 的涨跌，差额就是「V−H 基差」（H 的误差，与套利直接相关）；「BZ−CL 误差」= Brent 腿涨跌 − 同月 WTI 腿涨跌。
        </div>
      </template>

      <!-- 全合约对比表 -->
      <NTable :single-line="false" size="small" style="margin-bottom: 8px;">
        <thead>
          <tr>
            <th>对冲合约</th>
            <th>CL 实时成交价</th>
            <th>B口径估值（单月）</th>
            <th>B口径折溢价</th>
            <th>B口径每手份数</th>
            <th>{{ mclLots }}手B口径份数</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="k in contractKeys" :key="k">
            <td style="font-weight: bold; white-space: nowrap;">
              <NTooltip trigger="hover" placement="top-start">
                <!-- 🔴 [2026-12-13 修复] NTooltip 的 #trigger **必须只有一个根节点**：
                     之前把「本月对冲/近月」两个 span 与合约名并排放在 slot 里，
                     naive-ui 报 slot[trigger] should have exactly one child → vueuc follower 抛错，
                     整段渲染中断 ⇒ 弹窗体变空、右上角 X 也关不掉（20 秒轮询一刷新就复现）。
                     解法：外面包一个 inline-flex 的 span 当唯一根，徽标放里面。 -->
                <template #trigger>
                  <span style="display: inline-flex; align-items: center;">
                    <span style="color: #2f6f8f; cursor: pointer; text-decoration: underline dotted #a8c6d1;" @click="openCompareModal(k)">CL {{ k }}（{{ contractMonthLabel(k) }}<span v-if="brentMonthSet.has(k)" style="color: #d85a30;"> · Brent同月</span>）</span>
                    <span v-if="k === hedgeMonth" style="margin-left: 6px; font-size: 10px; padding: 0 4px; border-radius: 3px; background: #16786a; color: #fff; font-weight: 700;">本月对冲</span>
                    <span v-else-if="k === frontMonth" style="margin-left: 6px; font-size: 10px; color: #8f9d90;">近月</span>
                  </span>
                </template>
                3个原油LOF对比（160723 / 161129 / 501018 同合约月套利对比，点击进入）
              </NTooltip>
            </td>
            <td>
              <div style="font-size: 14px; font-weight: bold;">{{ cData(k)?.cl_now != null ? Number(cData(k)!.cl_now).toFixed(3) : '-' }}</div>
              <div style="font-size: 10px; color: #8f9d90;">{{ cData(k)?.cl_time || '' }}</div>
            </td>
            <td style="font-size: 14px; font-weight: bold; color: #2f6f8f;">{{ cData(k)?.hrv != null ? Number(cData(k)!.hrv).toFixed(4) : '-' }}</td>
            <td :style="{ fontSize: '14px', fontWeight: 'bold', color: premiumColor(cData(k)?.realtime_premium, '#1f3b2a') }">{{ pctText(cData(k)?.realtime_premium, 3) }}</td>
            <td>{{ perLotShares(cData(k)) != null ? perLotShares(cData(k))!.toLocaleString() : '-' }}</td>
            <td style="font-size: 14px; font-weight: bold; color: #16a34a;">{{ sharesForMcl(cData(k), mclLots) != null ? sharesForMcl(cData(k), mclLots)!.toLocaleString() : '-' }}</td>
          </tr>
        </tbody>
      </NTable>

      <!-- 混合估值（WTI 动态加权） -->
      <div v-if="hedgeExposure?.hedge_plan && mixedValuation != null" style="background: #ecfeff; border: 1px solid #9fc9d3; border-radius: 6px; padding: 10px 12px; margin-bottom: 8px;">
        <div style="font-size: 13px; font-weight: bold; color: #16786a;">
          B口径混合估值（WTI {{ hedgeExposure.hedge_plan.months.join('+') }} 按 {{ hedgeExposure.hedge_plan.weights.join('/') }} 动态加权）＝
          <span style="font-size: 15px;">{{ mixedValuation.toFixed(4) }}</span>
          <span style="margin-left: 14px;" :style="{ color: premiumColor(mixedPremium, '#1f3b2a') }">对应 B 口径折溢价 {{ pctText(mixedPremium, 3) }}</span>
        </div>
        <div style="font-size: 11px; color: #6b7d70; margin-top: 4px;">
          把 WTI 内部 {{ hedgeExposure.hedge_plan.months.join('/') }} 比例还原，抹平「单月估值 vs 基金真实混合持仓」的基差残余（Brent 部分微扰可忽略）。与进阶对冲方案 68/32 在 2611/2612 两合约分仓配对即根治 WTI 基差残余（"两"指两个合约月、非2手；实盘整手约束下精确配比难落地，当前单月对冲仅作更接近真值的参考）。
        </div>
      </div>

      <div style="font-size: 11px; color: #8f9d90; margin-bottom: 10px;">
        顶部 A 口径份数公式 = 100桶 × CL实时价 × 汇率 ÷ (hrv_leg × β)，β = hrv_leg_pos_pct ÷ 100（后端返回百分数），用于显示与信号；下方 B 口径表格公式 = 100桶 × CL实时价 × 中间价(usd_cny_mid) ÷ (单月估值 × β)。标「本月对冲」的那一行 = 你实际空本月 MCL 合约能对冲到的尺；其他月份行只作对照。Brent 同月行与对应 WTI 行 CL 价/估值相同（同月跨品种对冲），仅对冲用途不同。
      </div>

      <!-- CL / BZ 冻结价（ARM 采样，分母）矩阵 -->
      <div style="font-size: 13px; font-weight: bold; margin: 8px 0 6px;">CL / BZ 冻结价（ARM 采样，分母）</div>
      <div style="font-size: 11px; color: #8f9d90; margin-bottom: 6px;">
        0230 = 东京 TSE 收盘（15:30 JST，仅 501018 日本腿用）；1130 = LSE 收盘；1430 = CME 结算；1600 = NYSE 收盘。
        BZ = Brent 近月连续（新浪 hf_OIL），<b>不分合约月</b>，仅 Brent 腿（BNO/BRNT/BRNG）的 HRV 分母用——历史表「T-1 HRV @CL+BZ真实月」列里，Brent 分月冻点缺失的腿就是回落用这个价；CL 各列口径不变。
      </div>
      <NTable :single-line="false" size="small" style="margin-bottom: 8px;">
        <thead>
          <tr>
            <th>时点(NY)</th>
            <th v-for="k in contractKeys" :key="k">CL {{ k }}（{{ contractMonthLabel(k) }}）</th>
            <th v-if="showBzColumn" style="color: #993c1d;">BZ（Brent 近月）</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="pt in ['0230', '1130', '1430', '1600']" :key="pt">
            <td>{{ pt }}</td>
            <td v-for="k in contractKeys" :key="k">
              <div>{{ cData(k)?.freeze_points?.[pt]?.price ?? '-' }}</div>
              <div style="font-size: 10px; color: #8f9d90;">{{ cData(k)?.freeze_points?.[pt]?.trade_date || '' }}</div>
            </td>
            <td v-if="showBzColumn">
              <div style="color: #993c1d;">{{ bzPoints?.[pt]?.price ?? '-' }}</div>
              <div style="font-size: 10px; color: #8f9d90;">{{ bzPoints?.[pt]?.trade_date || '' }}</div>
            </td>
          </tr>
        </tbody>
      </NTable>
      <div v-if="showBzColumn && !bzPoints" style="font-size: 11px; color: #b45309; margin-bottom: 8px;">
        ⚠️ BZ 冻点缺失，三种可能：①本机 <code>brent_freeze_prices</code> 未同步（进 8000 基金详情页会自动从 ARM 拉一次/天，
        与 CL 冻点同一次 <code>/api/fund/sync-freeze</code>）；②基准日 <b>{{ firstContract?.base_date }}</b> 早于 BZ 采样启用日
        2026-11-30（ARM 独立线）；③刚更新代码但 <b>8000 后端未重启</b>（旧进程不返回该字段）。
        此处显 - <b>不代填 CL</b>（宁缺毋假）。
      </div>

      <!-- FX 实时 -->
      <div style="font-size: 12px; color: #6b7d70; margin-bottom: 10px;">
        今日中间价(usd_cny_mid, DB): {{ firstContract?.fx_now != null ? Number(firstContract.fx_now).toFixed(4) : '-' }} ｜
        汇率基准: {{ firstContract?.fx_point != null ? Number(firstContract.fx_point).toFixed(4) : '-' }} ｜
        状态: {{ firstContract?.fx_status }}
      </div>

      <!-- 对冲穿透两表：静态估值(ETF市价) ≠ 对冲(期货月份匹配)，两个独立问题。交易端不传（东哥 11-26 定） -->
      <template v-if="showPenetration && hedgeExposure && hedgeExposure.etfs && hedgeExposure.etfs.length">
        <div style="font-size: 13px; font-weight: bold; margin: 8px 0 6px;">底层 ETF → 实际持有合约月（穿透 · 季报权重 {{ hedgeExposure.report_period }} · 腿快照 as-of {{ hedgeExposure.as_of }}）<span style="font-size: 10px; font-weight: 400; color: #8f9d90;"> · 角标「源 MM-DD」= 官网持仓基准日</span></div>
        <NTable :single-line="false" size="small" style="margin-bottom: 8px;">
          <thead>
            <tr><th>ETF</th><th>季报权重</th><th>结构 / 指数</th><th>当前持有合约</th><th>品种</th></tr>
          </thead>
          <tbody>
            <tr v-for="e in hedgeExposure.etfs" :key="e.etf">
              <td style="font-weight: bold;">{{ e.etf }}<span v-if="e.pending" style="color: #b45309;"> *</span><span v-if="e.weight_source === 'exposure'" style="color: #b45309;" title="该标的在季报里没有，权重回落到敞口表副本列"> †</span><sup
                v-if="sourceBadge(e)"
                :title="sourceBadge(e)?.title"
                :style="{
                  fontSize: '9px', fontWeight: 400, marginLeft: '2px', padding: '0 3px',
                  borderRadius: '3px', color: sourceBadge(e)?.color,
                  background: sourceBadge(e)?.bg, border: '1px solid ' + sourceBadge(e)?.border,
                  cursor: 'help', verticalAlign: 'super', whiteSpace: 'nowrap',
                }"
              >{{ sourceBadge(e)?.text }}</sup></td>
              <td>{{ e.weight_pct }}%</td>
              <td style="font-size: 11px; color: #6b7d70;">{{ e.structure }}</td>
              <td>
                <span v-if="e.pending" style="color: #b45309; font-weight: bold;">待核实（结构见左列）</span>
                <span v-else>{{ e.contracts.map((c: any) => (c.code || c.month) + '（' + c.month + '）' + (e.contracts.length > 1 ? ' ×' + c.pct + '%' : '')).join(' / ') }}</span>
              </td>
              <td :style="{ color: e.variety === 'WTI' ? '#2f6f8f' : '#d85a30', fontWeight: 'bold' }">{{ e.variety }}</td>
            </tr>
          </tbody>
        </NTable>
        <div v-if="hedgeExposure.pending_nav_pct > 0" style="font-size: 11px; color: #b45309; margin-bottom: 12px;">
          * 标 {{ hedgeExposure.pending_nav_pct }}% 净值的 ETF（如 OILUSA：UBS CMCI 曲线多期限分散 swap，无「某个月」概念）未计入下方月份敞口。DBO 已于 2026-11-25 实测补腿（Feb27=2702），不再计入此项。
        </div>
        <div v-if="hedgeExposure.etfs.some(e => !!e.source_as_of && !!hedgeExposure.as_of && e.source_as_of < hedgeExposure.as_of)" style="font-size: 11px; color: #6b7d70; margin-bottom: 12px;">
          <b style="color: #b45309;">源 MM-DD</b> = 官网持仓基准日（取核对留痕里的 as of），与上方「腿快照 as-of」（换月链写入日）是两套日期。1671（Simplex 月报）/1699（野村月度 xlsx）只能按月披露，常滞后 1~2 周，属正常；该日之前的月份以官网为准，之后按 roll 规则平移。鼠标悬停角标看来源与核对日。
        </div>

        <div style="font-size: 13px; font-weight: bold; margin: 8px 0 6px;">归一化对冲分布：该空哪个月（WTI 书占净值 {{ hedgeExposure.wti_book_nav_pct }}%，MCL 唯一能盖的部分）</div>
        <NTable :single-line="false" size="small" style="margin-bottom: 8px;">
          <thead>
            <tr><th>月份</th><th>占WTI书</th><th>占净值</th><th>来自</th><th>MCL 可操作性</th></tr>
          </thead>
          <tbody>
            <tr v-for="m in hedgeExposure.wti_months" :key="m.month">
              <td>{{ m.code || ('CL ' + m.month) }}（{{ m.month }}）</td>
              <td>{{ m.book_pct }}%</td>
              <td>{{ m.exp_nav_pct }}%</td>
              <td>{{ m.from }}</td>
              <td>{{ m.mcl_ok ? '可交易' : 'MCL 远月流动性差' }}</td>
            </tr>
            <tr>
              <td style="font-weight: bold;">WTI 小计</td>
              <td>100%</td>
              <td style="font-weight: bold;">{{ hedgeExposure.wti_book_nav_pct }}%</td>
              <td colspan="2">可对冲部分（MCL）</td>
            </tr>
            <tr v-for="bm in hedgeExposure.brent.months" :key="'b' + bm.month" style="color: #993c1d;">
              <td>{{ bm.code || ('Brent ' + bm.month) }}（{{ bm.month }}）</td>
              <td>{{ bm.book_pct }}%</td>
              <td>{{ bm.exp_nav_pct }}%</td>
              <td>{{ bm.from }}</td>
              <td>用 CL{{ bm.month }} 同月对冲（跨品种，WTI-Brent 相关≈0.9）</td>
            </tr>
            <tr style="color: #993c1d;">
              <td style="font-weight: bold;">Brent 小计</td>
              <td>100%</td>
              <td style="font-weight: bold;">{{ hedgeExposure.brent.book_nav_pct }}%</td>
              <td colspan="2">跨品种同月对冲（CL 对应月），覆盖至 {{ (hedgeExposure.wti_book_nav_pct + hedgeExposure.brent.book_nav_pct).toFixed(1) }}%；非精确，承担 WTI-Brent 价差</td>
            </tr>
          </tbody>
        </NTable>
        <div v-if="hedgeExposure.hedge_plan" style="font-size: 11px; color: #6b7d70; margin-bottom: 12px;">
          进阶对冲方案：{{ hedgeExposure.hedge_plan.months.join(' + ') }} 按 {{ hedgeExposure.hedge_plan.weights.join('/') }} 分配手数（覆盖 WTI 书 {{ hedgeExposure.hedge_plan.coverage_book_pct }}%，占净值 {{ hedgeExposure.hedge_plan.coverage_nav_pct }}%）；远月（MCL 流动性差）放弃。季报权重取 {{ hedgeExposure.report_period }}，腿快照 as-of {{ hedgeExposure.as_of }}，滚仓后需人工更新。
        </div>
        <div v-if="mixedValuation != null" style="font-size: 11px; color: #16786a; margin-bottom: 12px; background: #ecfeff; border-left: 3px solid #5fa3b5; padding: 6px 10px;">
          此进阶方案的「混合估值」＝上方高亮框的 <b>{{ mixedValuation.toFixed(4) }}</b>，即 WTI 部分真实混合 NAV。若按 {{ hedgeExposure.hedge_plan.months.join('/') }} 的 {{ hedgeExposure.hedge_plan.weights.join('/') }} 在 {{ hedgeExposure.hedge_plan.months.join('+') }} 两合约分仓空单（而非单月对冲），WTI 基差残余≈0，混合估值即你的锁定折价基准——这是<b>根治 WTI 基差残余</b>的方案（"两合约"指 {{ hedgeExposure.hedge_plan.months.join('+') }}、非"2手"；实盘整手约束下难精确落地，当前单月对冲仅作参考）。
        </div>
      </template>
    </div>
    <NEmpty v-else description="暂无实时估值数据（外盘未连或休市）" />
  </NModal>

  <!-- 三原油 LOF 同合约月套利对比（点「对冲合约」列合约名进入） -->
  <NModal
    v-model:show="compareModalShow"
    preset="card"
    :title="'3个原油LOF对比 · CL ' + compareContract + '（' + contractMonthLabel(compareContract) + '）' + (compareClNow != null ? ' · CL实时价 ' + Number(compareClNow).toFixed(3) : '')"
    style="width: 900px; max-width: 96vw;"
  >
    <div style="font-size: 13px;">
      <div v-if="compareLoading" style="color: #6b7d70; padding: 8px 0;">加载三基金实时数据…</div>
      <div v-if="!compareLoading" style="font-size: 11px; color: #b45309; margin-bottom: 6px;">按 CL {{ compareContract }} 单月全腿假设的 B 口径对照表；A 口径估值真值 = hrv_leg（逐腿真实月+BZ）。本表回答「若只按这个月对冲会是多少」，不替代 A 口径显示与信号。</div>
      <NTable v-else :single-line="false" size="small">
        <thead>
          <tr>
            <th>基金</th><th>β(仓位)</th><th>B口径估值（单月）</th><th>B口径折溢价</th>
            <th>实时LOF/ETF现价</th><th>B口径每手份数</th><th>赎回费</th><th>净折溢价</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in compareRows" :key="row.code">
            <td style="font-weight: bold; white-space: nowrap;">{{ row.code }} {{ row.name }}</td>
            <td>{{ cmpBeta(row.data) }}</td>
            <td style="font-weight: bold; color: #2f6f8f;">{{ cmpNav(row.data) }}</td>
            <td :style="{ fontWeight: 'bold', color: premiumColor(row.data?.realtime_premium, '#1f3b2a') }">{{ cmpPremium(row.data) }}</td>
            <td><div>{{ cmpPrice(row.data) }}</div><div style="font-size: 10px; color: #8f9d90;">{{ cmpPriceSrc(row.data) }}</div></td>
            <td>{{ cmpShares(row.data) }}</td>
            <td>{{ (row.redeemFee * 100).toFixed(3) + '%' }}</td>
            <td :style="{ fontWeight: 'bold', color: premiumColor(cmpNet(row), '#1f3b2a') }">{{ cmpNetLabel(row) }}</td>
          </tr>
        </tbody>
      </NTable>
      <div style="font-size: 11px; color: #8f9d90; margin-top: 8px;">
        净折溢价：实时持仓溢价 <b>&gt; 0</b>（场内卖出）时本列<b>留空</b>，看左侧「实时持仓溢价」；<b>&lt; 0</b>（场内买入 → 赎回）时 = <b>|实时持仓溢价| − 赎回费</b>。<span style="color: #dc2626;">红 = 正数</span>／<span style="color: #16a34a;">绿 = 负数</span>。三基金数据与各自"对冲"弹窗同源同口径，随主弹窗每 20 秒刷新。
      </div>
      <div style="display: flex; align-items: center; justify-content: flex-end; gap: 10px; margin-top: 12px; padding-top: 10px; border-top: 1px solid #e2dac7;">
        <span style="font-size: 11px; color: #8f9d90;">CSV 含 2611/2612/2701 三个月 · 一腿一行 · 不含混合估值</span>
        <NButton size="small" type="primary" :disabled="compareLoading || !compareRows.length" @click="exportCompareCsv">
          导出原始数据 CSV
        </NButton>
      </div>
    </div>
  </NModal>
</template>

<script setup lang="ts">
import { ref, computed, watch, onUnmounted } from 'vue'
import { NModal, NTable, NTooltip, NInputNumber, NEmpty, NButton } from 'naive-ui'
import {
  OIL_FUNDS,
  contractKeysOf,
  cDataOf,
  firstContractOf,
  contractMonthLabel,
  pctText,
  lofSrcLabel,
  modalPriceSegOf,
  perLotShares,
  sharesForMcl,
  brentMonthSetOf,
  mixedValuationOf,
  mixedPremiumOf,
  cmpNet,
  cmpNetLabel,
  cmpBeta,
  cmpNav,
  cmpPremium,
  cmpPrice,
  cmpPriceSrc,
  cmpShares,
  premiumColor,
  type HrvContract,
} from '../../utils/oilHrv'

const props = withDefaults(defineProps<{
  show: boolean
  code: string
  /** 8000=true 显示「立即同步」（emit sync-static）；8001=false */
  showSyncAction?: boolean
  /** 8000=true 显示「底层 ETF 穿透」两表；8001=false */
  showPenetration?: boolean
  /** 8001 雷达「核对」=true 显示「估值篮子逐腿 hrv_leg_legs」表；默认 false */
  showLegs?: boolean
}>(), { showSyncAction: false, showPenetration: false, showLegs: false })

const emit = defineEmits<{
  (e: 'update:show', v: boolean): void
  (e: 'sync-static'): void
}>()

const showRef = computed({
  get: () => props.show,
  set: (v: boolean) => emit('update:show', v),
})

const valuation = ref<any>(null)
const hedgeExposure = ref<any>(null)
const mclLots = ref(1)
const loading = ref(false)

/** 响应壳兼容：本机 {status,data} / ARM 外层多包一层 / 8001 代理再包一层 */
const unwrap = (body: any) => body?.data?.data?.data ?? body?.data?.data ?? body?.data ?? body ?? null

/** 唯一源 = 8000 holding-realtime（8001 经 lofarb_proxy 透传，相对路径两边通用） */
const fetchValuation = async () => {
  try {
    const r = await fetch(`/api/fund/${encodeURIComponent(props.code)}/holding-realtime`)
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    const data = unwrap(await r.json())
    valuation.value = data?.contracts ? data : null
  } catch { valuation.value = null }
}
const fetchExposure = async () => {
  try {
    const r = await fetch(`/api/fund/${encodeURIComponent(props.code)}/hedge-exposure`)
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    hedgeExposure.value = unwrap(await r.json())
  } catch { hedgeExposure.value = null }
}

/**
 * [2026-12-14 东哥拍板] 源基准日角标。
 * 面板顶部那个 as-of 是 etf_contract_exposure 的腿快照日（换月链写入日），不是官网持仓日；
 * 1671（Simplex 月报）与 1699（野村月度 xlsx）只能按月披露，官网基准日天然旧 1~2 周。
 * 后端从 etf_holding_checks.note 的 "as of YYYY-MM-DD" 解析出 source_as_of 单独给，
 * 这里只在拿得到时显示角标；拿不到（无留痕/解析不出）就什么都不画，不拿 as_of 顶替。
 */
const sourceBadge = (e: any) => {
  const s = e?.source_as_of
  if (!s || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return null
  const legAsOf = hedgeExposure.value?.as_of || ''
  // 只在官网基准日早于腿快照日时出角标：即月度/定期披露滞后的那几只（1671/1699）。
  // 官网基准日不早于快照日（USO/BNO/OILK/03175/DBO 每日披露）就不画，避免无谓噪音。
  if (!legAsOf || s >= legAsOf) return null
  const sourceLabel = e.source_url ? String(e.source_url).split('/')[2] || '官网' : '官方披露'
  const days = Math.round((new Date(legAsOf).getTime() - new Date(s).getTime()) / 86400000)
  return {
    text: `源 ${s.slice(5)}`,
    color: '#b45309',
    bg: '#fef3c7',
    border: '#fcd34d',
    title: `官网持仓基准日 as of ${s}（来源 ${sourceLabel}${e.source_verified_at ? '，核对于 ' + e.source_verified_at : ''}），比腿快照 as_of ${legAsOf} 早 ${days} 天\n` +
      '这是官网/官方报告的持仓基准日；上方「腿快照 as-of」是换月链写入日，两者含义不同。' +
      '月度披露滞后属正常：合约月以官网基准日为准，之后由 roll 链按规则平移。',
  }
}

// —— 展示派生（逻辑全在 utils/oilHrv，本组件不重算口径）——
const isIndia = computed(() => valuation.value?.valuation_kind === 'india')
const contractKeys = computed(() => contractKeysOf(valuation.value))
// [2026-12-13 东哥定] 默认对冲合约 = WTI 敞口最大月（hedge_plan 权重最大项），**不再取近月**。
//   原因：近月 CL2701 没有任何一条腿持有（501018 的 WTI 书在 2702/2703/2704/2705），
//   拿近月当默认 ⇒ 单月对冲误差算的是"没人持有的月"，与实盘空单对不上。
//   近月行仍保留（价格/冻点是曲线锚点），但只作对照，标「近月」。
const hedgeMonth = computed<string>(() => {
  const hp = hedgeExposure.value?.hedge_plan
  if (!hp?.months?.length) return ''
  let best = '', bw = -1
  ;(hp.months as string[]).forEach((m, i) => {
    const w = Number((hp.weights || [])[i] ?? 0)
    if (w > bw) { bw = w; best = m }
  })
  return best
})
const hedgeMonthWeight = computed<number | null>(() => {
  const hp = hedgeExposure.value?.hedge_plan
  if (!hp || !hedgeMonth.value) return null
  const i = (hp.months as string[]).indexOf(hedgeMonth.value)
  return i >= 0 ? Number((hp.weights || [])[i] ?? 0) : null
})
const frontMonth = computed<string>(() => contractKeys.value[0] || '')
const cData = (k: string): HrvContract | null => cDataOf(valuation.value, isIndia.value, k)
const firstContract = computed(() => firstContractOf(valuation.value, isIndia.value))
// [2026-12-24 东哥定] 估值篮子逐腿（仅 showLegs 时渲染）
const legs = computed<any[]>(() => {
  const arr = valuation.value?.hrv_leg_legs
  return Array.isArray(arr) ? arr : []
})
// [2026-12-06 东哥需求] BZ（Brent 近月连续）冻点：后端按基准日取，三只原油基金篮子均含
// Brent 腿（BNO/BRNT/BRNG）故恒显示该列；无数据显 -，不代填 CL。印度基金不显示。
const bzPoints = computed(() => firstContract.value?.bz_freeze_points || null)
const showBzColumn = computed(() => !isIndia.value && contractKeys.value.length > 0)
const staleness = computed(() => valuation.value?.staleness || null)
const brentMonthSet = computed(() => brentMonthSetOf(hedgeExposure.value))
const modalPriceSeg = computed(() => modalPriceSegOf(firstContract.value))
const mixedValuation = computed(() => mixedValuationOf(hedgeExposure.value, cData))
const mixedPremium = computed(() => mixedPremiumOf(mixedValuation.value, firstContract.value?.lof_price ?? null))

// [2026-12-20 东哥定] A 口径份数 = hrv_leg × β，与 SmartTrade / futures_open_plan / SmartMonitor 同源；
// 真正空本月 MCL 合约能对冲到的尺是 B 口径（本月对冲行），两者差额即 basis。
// 下方全合约表仍按单月全腿假设反算，只作 A/B 诊断，不用于下单。
const legProdC = computed(() => cData(hedgeMonth.value || frontMonth.value))
const legPerLot = computed<number | null>(() => {
  const hrv = Number(valuation.value?.hrv_leg) || 0
  // hrv_leg_pos_pct 是百分数（95.21 = 95.21%），公式 β 必须转小数 0.9521
  const beta = (Number(valuation.value?.hrv_leg_pos_pct) || 0) / 100
  const cl = Number(legProdC.value?.cl_now) || 0
  const fx = Number(legProdC.value?.fx_now) || Number(legProdC.value?.fx_point) || 0
  return hrv > 0 && beta > 0 && cl > 0 && fx > 0
    ? Math.round(100 * cl * fx / (hrv * beta)) : null
})
const legShares = computed<number | null>(() =>
  legPerLot.value == null ? null : legPerLot.value * Number(mclLots.value || 0))

// —— 三基金横评 ——
const compareModalShow = ref(false)
const compareContract = ref('')
const compareLoading = ref(false)
const compareRows = ref<any[]>([])
const compareClNow = computed(() => cData(compareContract.value)?.cl_now)
const fetchCompareRows = async () => {
  compareLoading.value = true
  try {
    compareRows.value = await Promise.all(OIL_FUNDS.map(async (f) => {
      let contracts: any = null
      try {
        const r = await fetch(`/api/fund/${f.code}/holding-realtime`)
        const payload = unwrap(await r.json())
        contracts = payload?.contracts || null
      } catch { contracts = null }
      return { ...f, contracts, data: contracts?.[compareContract.value] || null }
    }))
  } finally { compareLoading.value = false }
}
const openCompareModal = (contract: string) => {
  compareContract.value = contract
  compareModalShow.value = true
  void fetchCompareRows()
}

// —— CSV 导出（一腿一行长表，Excel 可原样复核 Model B 全链）——
const CSV_HEADERS = [
  '导出时间(北京)', '合约月', '基金代码', '基金名称',
  '基准日', '基准静态估值', 'β仓位%(pos_pct)', '有效权重和%', '覆盖率%',
  '腿序号', '腿标的', '腿权重%', '采样时点', '冻结价', '冻结日',
  'CL实时价', 'CL时间', '腿涨跌%', '腿贡献',
  '篮子变动%', '汇率基准fx_point', '今日中间价fx_now', 'r_fx%', 'fx状态',
  '总变动%', '实时估值', 'LOF现价', '现价来源', '实时持仓溢价%', '赎回费%', '净折溢价%', '备注',
]
const csvNum = (v: any, d = 6) => (v == null || v === '' || isNaN(Number(v))) ? '' : Number(v).toFixed(d)
const csvPct = (v: any, d = 6) => (v == null || v === '' || isNaN(Number(v))) ? '' : (Number(v) * 100).toFixed(d)
const csvEsc = (v: any) => {
  const s = (v == null) ? '' : String(v)
  return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s
}
const exportCompareCsv = () => {
  const now = new Date()
  const p2 = (n: number) => String(n).padStart(2, '0')
  const stampStr = `${now.getFullYear()}-${p2(now.getMonth() + 1)}-${p2(now.getDate())} ${p2(now.getHours())}:${p2(now.getMinutes())}`
  const months = Array.from(new Set(
    compareRows.value.flatMap((r: any) => Object.keys(r.contracts || {}))
  )).sort((a: any, b: any) => parseInt(a, 10) - parseInt(b, 10))
  const out: Record<string, any>[] = []
  for (const row of compareRows.value) {
    for (const m of months) {
      const c: any = row.contracts?.[m] || null
      const p = c?.realtime_premium
      const base: Record<string, any> = {
        '导出时间(北京)': stampStr,
        '合约月': m,
        '基金代码': row.code,
        '基金名称': row.name,
        '基准日': c?.base_date ?? '',
        '基准静态估值': csvNum(c?.base_nav, 6),
        'β仓位%(pos_pct)': csvNum(c?.pos_pct, 2),
        '有效权重和%': csvPct(c?.valid_weight_sum, 2),
        '覆盖率%': csvPct(c?.coverage, 2),
        '篮子变动%': csvPct(c?.basket_change_pct, 6),
        '汇率基准fx_point': csvNum(c?.fx_point, 4),
        '今日中间价fx_now': csvNum(c?.fx_now, 4),
        'r_fx%': csvPct(c?.fx_change_pct, 6),
        'fx状态': c?.fx_status ?? '',
        '总变动%': csvPct(c?.total_change_pct, 6),
        '实时估值': csvNum(c?.hrv, 6),
        'LOF现价': csvNum(c?.lof_price, 4),
        '现价来源': lofSrcLabel(c?.lof_price_source),
        '实时持仓溢价%': csvPct(p, 6),
        '赎回费%': csvNum(row.redeemFee * 100, 3),
        '净折溢价%': (p == null) ? '' : (p > 0 ? '' : csvPct(Math.abs(p) - row.redeemFee, 3)),
        '备注': (c?.status && c.status !== 'ok') ? (c.message || c.status) : '',
      }
      const legs: any[] = c?.components || []
      if (!legs.length) { out.push(base); continue }
      legs.forEach((g: any, i: number) => {
        out.push({
          ...base,
          '腿序号': i + 1,
          '腿标的': g.symbol ?? '',
          '腿权重%': csvNum(g.weight_pct, 4),
          '采样时点': g.point ?? '',
          '冻结价': csvNum(g.freeze_price, 4),
          '冻结日': g.freeze_date ?? '',
          'CL实时价': csvNum(g.cl_now, 4),
          'CL时间': c?.cl_time ?? '',
          '腿涨跌%': csvPct(g.ratio, 6),
          '腿贡献': csvNum(g.contrib, 8),
          '备注': (g.status && g.status !== 'ok') ? g.status : base['备注'],
        })
      })
    }
  }
  // \uFEFF BOM：保证 Excel 双击打开中文不乱码
  const csv = '\uFEFF' + [CSV_HEADERS.join(',')]
    .concat(out.map(r => CSV_HEADERS.map(h => csvEsc(r[h])).join(',')))
    .join('\r\n')
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `原油LOF实时估值原始数据_${now.getFullYear()}${p2(now.getMonth() + 1)}${p2(now.getDate())}_${p2(now.getHours())}${p2(now.getMinutes())}.csv`
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  setTimeout(() => URL.revokeObjectURL(url), 3000)
}

// —— 20s 轮询：打开即刷、关闭即停（与两端页面同频）——
const refreshAll = async () => {
  if (loading.value) return
  loading.value = true
  try {
    await Promise.all([fetchValuation(), fetchExposure()])
    if (compareModalShow.value) await fetchCompareRows()
  } finally { loading.value = false }
}
let timer: ReturnType<typeof setInterval> | null = null
const stop = () => { if (timer) { clearInterval(timer); timer = null } }
watch(showRef, (v) => {
  if (v) {
    void refreshAll()
    stop()
    timer = setInterval(() => void refreshAll(), 20000)
  } else {
    stop()
  }
})
// 主弹窗关闭时连带收起对比弹窗，避免下次打开残留上一合约
watch(showRef, (v) => { if (!v) compareModalShow.value = false })
onUnmounted(stop)

defineExpose({ refresh: refreshAll })
</script>
