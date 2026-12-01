import asyncio
import logging
import threading
import time as _time
from datetime import datetime
import pandas as pd

logger = logging.getLogger(__name__)

# [AI-2026-11-21 东哥拍板 B] 三只原油基金走 hrv（持仓实时估值）专用链路：
# 分母 = hsv(base_nav) × (1 + Σ wᵢ × (CL现价/CL冻结 − 1))，与 016 观察表、下单时刻估值同源。
# 与其余基金（DynamicValuationCalculator 篮子 ETF 口径）严格分路，绝不混算。
OIL_CODES = {'160723', '161129', '501018'}

# CL 现价三档共享取价器（last / bid / ask）：
# - 2026-12-01 起优先 IB MCL Level1 实时（services.ib_mcl_quote 常驻内存，零网络 IO），
#   失败回退新浪 hf_CL{contract} 三档（如 "83.660,,83.600,83.620,..."：现价/买一/卖一）；
#   一次取价同时喂给 premium(last) 与 open/close(bid/ask) 三条曲线，避免重复抓。
# - 10s TTL 进程内缓存：3 只原油 × 每只 3 档 = 9 次取值/分钟，命中后只需 1 次真实抓取/合约。
# - 与 H5 /oil 的 _cl_fetch_cached 同思路，但本进程（arb-sampler daemon）独立，不能跨进程复用。
# - 抓价失败不写缓存、照常抛错 ⇒ 该轮原油基金 0 行，符合「宁缺毋假」。
_OIL_CL_CACHE = {}                      # contract -> (monotonic_ts, (last, bid, ask, quote_time))
_OIL_CL_CACHE_LOCK = threading.Lock()
_OIL_CL_TTL_S = 10.0

def _scalar_level(v):
    """[AI-2026-08-24] A股实时源(tdx/sina/guojin/galaxy/tencent)的bid/ask为5档list，
    IB/FUTU分支为标量买一/卖一。统一取首档（list[0]）或原值，避免list>int崩溃。"""
    if isinstance(v, (list, tuple)) and v:
        return float(v[0]) if v[0] is not None else 0
    return v

# [配套改进 2026-09-26] 中国法定节假日（A股休市日）排除，根治"把休市日误判为采样断档"。
# 来源：国务院办公厅《关于2026年部分节假日安排的通知》(2025-11-04)。
# 每年需更新此表；补班日(调休上班的周末)单独列出，优先于周末判定。
_CN_HOLIDAYS_2026 = {
    # 元旦 1/1-1/3
    '2026-01-01','2026-01-02','2026-01-03',
    # 春节 2/15-2/23（腊月廿八至正月初七）
    '2026-02-15','2026-02-16','2026-02-17','2026-02-18','2026-02-19','2026-02-20','2026-02-21','2026-02-22','2026-02-23',
    # 清明 4/4-4/6
    '2026-04-04','2026-04-05','2026-04-06',
    # 劳动节 5/1-5/5
    '2026-05-01','2026-05-02','2026-05-03','2026-05-04','2026-05-05',
    # 端午 6/19-6/21
    '2026-06-19','2026-06-20','2026-06-21',
    # 中秋 9/25-9/27（不调休）
    '2026-09-25','2026-09-26','2026-09-27',
    # 国庆 10/1-10/7
    '2026-10-01','2026-10-02','2026-10-03','2026-10-04','2026-10-05','2026-10-06','2026-10-07',
}
# 调休补班日：本为周末，但法定上班（算交易日）。来源同上。
_CN_MAKEUP_WORKDAYS_2026 = {
    '2026-01-04','2026-02-14','2026-02-28','2026-05-09','2026-09-20','2026-10-10',
}

def is_trading_day(d):
    """A股交易日判定：周一~周五，排除法定假日；补班日(调休上班的周末)算交易日。"""
    if not isinstance(d, datetime):
        d = datetime(d.year, d.month, d.day) if hasattr(d, 'date') else d
    ds = d.strftime('%Y-%m-%d')
    if ds in _CN_MAKEUP_WORKDAYS_2026:
        return True
    if ds in _CN_HOLIDAYS_2026:
        return False
    return d.weekday() < 5

class IntradaySamplerService:
    """
    分时数据采样服务 (每分钟执行一次)
    负责在交易时段采集实时价格、实时估值、实时溢价率并存入数据库。
    """
    def __init__(self, db_manager, market_data_service, config_service):
        # [AI-2026-10-15] 延迟 import 打破独立进程导入时的循环依赖
        # （sampler_service → dynamic_valuation → valuation_data_engine/unified_valuation
        #  → ... → 间接回到 sampler_service）。移至 __init__ 内，运行时所有模块已加载，
        # 不再循环；且未来即便在 main.py 重新实例化 sampler 也更稳健。
        from arbcore.calculators.dynamic_valuation import DynamicValuationCalculator
        from services.holding_service import HoldingService
        self.db = db_manager
        self.market_data = market_data_service
        self.config_service = config_service
        self.calculator = DynamicValuationCalculator(db_manager)
        # [AI-2026-11-21 东哥拍板 B] 原油三基金 hrv 估值器（CL 链路），与 calculator 分路并存
        self.holding_service = HoldingService(db_manager)
        self.running = False
        self._task = None
        self.active_watchlist = []
        # [AI-2026-10-15] 采样目标基金（与东哥指定常用基金一致）；
        # 同时作为启动后订阅实时源的符号集合（独立守护进程不会自动订阅 → 缓存空 → 取价 None）。
        # [2026-11-13] 扩 2 只 XOP 跟踪 ETF：513350（富国标普石油）、159518（嘉实标普石油）；
        # 二者篮子均为 XOP 100%，XOP 实时价本就被 162411 订阅，不新增美股 ETF 订阅。
        # [2026-11-20] 扩 161127（标普生物科技，XBI 跟踪 LOF）。
        # [AI-2026-11-21 东哥拍板 B] 扩三只原油基金（走 hrv/CL 链路，非 ETF 篮子）：
        # 160723 嘉实原油 / 161129 易方达原油 / 501018 南方原油，用于画实时折溢价曲线。
        # 🔴 11-21 修订：B 方案首次改这里时漏掉 161127（只剩 8 只）⇒ 已补回，必须与
        # arm_sync_service.ARM_SYNC_FUNDS / 前端 ARM_SYNC_FUNDS / arb_radar_router.FUNDS 一致（9 只）。
        # 🔴🔴 [AI-2026-11-29 东哥定] 164824 工银印度**不加入**采样白名单：新浪无 Nifty、IB 免费延迟
        #    只有 last 无 bid/ask ⇒ 没有真正的 GIFT Nifty 分钟历史。若加入，本采样器会按 DB 篮子
        #    (INDA + ^INDA-EU/JP/HK 折叠成裸 INDA) 画出 INDA ETF 代理口径的"历史曲线"，
        #    与当日 GIFT Nifty HRV 季报持仓估值不是一把尺，会误导看盘。
        #    **宁可缺失、不可兜底**（东哥原则）⇒ 164824 5/10/20 日无历史曲线，保持空白；
        #    当日 3s tick 仍走 GIFT Nifty HRV 单档。以后 IB 期货行情到位、有真 Nifty 分钟 bid/ask
        #    再评估接入，禁止用 INDA 代理或其他口径兜底。
        self.target_codes = {'162411', '164701', '161116', '513350', '159518', '161127'} | OIL_CODES
        self.lof_prices = {}   # [2026-08-21] LOF买卖一价缓存
        self.etf_prices = {}   # [2026-08-21] ETF买卖一价缓存
        # [AI-2026-11-27 汇率护栏] 保存最近一次通过校验的美元中间价。
        # 事故：09:32:55 采样读到 7.338（EUR 列量级），真值 6.7096，五只 ETF 基金
        # rt_val 齐涨 ~9%，分时图出现 -8%~-9% 假溢价尖峰。根因未能从代码层复现
        # （usd_cny_mid 列读取 + INSERT OR REPLACE 并发受控实验均正常），
        # 但读数确实异常 ⇒ 护栏以"值合理性 + 跨轮次偏差"兜底，不依赖根因结论。
        # 此缓存作为跨轮次交叉校验基准。
        self._last_good_fx = None

    @staticmethod
    def _fetch_cl_quote(contract: str):
        """取一次 MCL 三档 (last, bid, ask, quote_time)，10s TTL 复用。
        [2026-12-01] IB MCL Level1 实时优先（services.ib_mcl_quote 常驻内存），失败回退新浪 hf_CL。

        新浪 hf_ 期货字段：[0]现价 [2]买一 [3]卖一 [6]时间 [12]日期（见 holding_service._sina_quote_time）。
        一次取价同时取三档 ⇒ premium 用 last、open 用 bid、close 用 ask，三条曲线同源同刻。
        失败不写缓存、照常抛错（宁缺毋假），由调用方跳过该基金本轮。
        """
        from services.holding_service import HoldingService
        now = _time.monotonic()
        with _OIL_CL_CACHE_LOCK:
            hit = _OIL_CL_CACHE.get(contract)
            if hit and now - hit[0] < _OIL_CL_TTL_S:
                return hit[1]
        try:
            from services.ib_mcl_quote import get_levels as _ib_levels
            ib = _ib_levels(contract)
            with _OIL_CL_CACHE_LOCK:
                _OIL_CL_CACHE[contract] = (_time.monotonic(), ib)
            return ib
        except Exception as e:
            logger.warning(f"[MCL实时] 曲线IB取价不可用({contract})，回退新浪: {str(e)[:100]}")
        import re
        import urllib.request
        code = "hf_CL" + contract
        last_err = None
        for attempt in range(3):
            try:
                url = "https://hq.sinajs.cn/list=" + code
                req = urllib.request.Request(
                    url, headers={"Referer": "https://finance.sina.com.cn",
                                  "User-Agent": "Mozilla/5.0"})
                raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", "ignore")
                m = re.search(r'var hq_str_' + code + r'="(.*?)"', raw)
                if not m:
                    raise ValueError(f"新浪未匹配 {code}")
                f = [x.strip() for x in m.group(1).split(",")]
                last, bid, ask = float(f[0]), float(f[2]), float(f[3])
                if not (1.0 < last < 1000.0 and 1.0 < bid < 1000.0 and 1.0 < ask < 1000.0):
                    raise ValueError(f"新浪 {code} 三档价异常: {last}/{bid}/{ask}")
                quote_time = HoldingService._sina_quote_time(f)
                val = (last, bid, ask, quote_time)
                with _OIL_CL_CACHE_LOCK:
                    _OIL_CL_CACHE[contract] = (_time.monotonic(), val)
                return val
            except Exception as e:
                last_err = e
                if attempt < 2:
                    _time.sleep(0.3 * (attempt + 1))
        raise ValueError(f"新浪 {code} 三档抓取失败(已重试3次): {last_err}")

    def _sample_oil(self, code: str, lof_price: float, lof_bid: float, lof_ask: float):
        """[AI-2026-11-21 东哥拍板 B] 原油基金 hrv 链路估值，返回 (rt_val, premium, open, close, bid, ask)。

        口径（与 016 观察表 / 下单时刻估值同源）：
          est(level) = hsv(base) × (1 + Σ wᵢ × (CL现价(level) / CL冻结ᵢ − 1))
          premium     = LOF现价 / est(last) − 1
          open_premium= LOF卖一 / est(bid)  − 1   （开仓吃卖一，CL 用买一档→估值低→溢价高，与 ETF safe 同向）
          close_premium=LOF买一 / est(ask) − 1    （平仓吃买一，CL 用卖一档→估值高→溢价低，与 ETF peg 同向）
        合约：跟随 get_realtime_valuation 的 selected_contract（近月，自动换月，无需人工）。
        cl_fetcher 三档共用 _fetch_cl_quote 的 10s 缓存 ⇒ 一次真实抓取喂三条线。
        任一档估值失败 → 返回 None，本轮该基金 0 行（宁缺毋假，不编造）。
        """
        hs = self.holding_service

        def _fetch_with(level):
            def _f(contract):
                q = self._fetch_cl_quote(contract)
                return (q[level], q[3])
            return _f

        results = {}
        selected = None
        for level in (0, 1, 2):  # last / bid / ask
            r = hs.get_realtime_valuation(code, cl_fetcher=_fetch_with(level))
            if not r or r.get('status') not in ('ok', 'partial'):
                logger.warning(f"🛢️ {code} hrv[{level}] 基准不可用: {(r or {}).get('message')}")
                return None
            if selected is None:
                selected = r.get('selected_contract')
            c = (r.get('contracts') or {}).get(selected) or {}
            if c.get('status') != 'ok' or not c.get('hrv') or c['hrv'] <= 0:
                logger.warning(f"🛢️ {code} hrv[{level}] 失败: {c.get('message')}")
                return None
            results[level] = c['hrv']

        est_last, est_bid, est_ask = results[0], results[1], results[2]
        premium = (lof_price / est_last - 1) * 100 if lof_price > 0 else None
        open_prem = (lof_ask / est_bid - 1) * 100 if lof_ask > 0 else None
        close_prem = (lof_bid / est_ask - 1) * 100 if lof_bid > 0 else None
        quote = self._fetch_cl_quote(selected)
        return (est_last, premium, open_prem, close_prem, quote[1], quote[2])

    def _load_db_basket(self, fund_code: str):
        """[AI-2026-09-22 第2步断源] 读 fund_basket_weights 最新日期篮子（yaml 同构 list[dict]）。

        采样取价清单与计算口径统一以 DB 为唯一权威，不再读 yaml 的 valuation_portfolio /
        hedging_portfolio 旧口径（旧口径与 DB 权威不一致 → 会订到 DB 里根本不存在的标的，
        把富途订阅额度撑爆）。无行返回空 list —— 不兜底 yaml：缺失即缺失，表现为
        「该基金本轮无标的可取价」，而不是静默回落到另一套口径。
        """
        try:
            conn = self.db._get_conn()
            rows = conn.execute(
                "SELECT underlying_symbol, weight FROM fund_basket_weights "
                "WHERE fund_code = ? "
                "AND date = (SELECT MAX(date) FROM fund_basket_weights WHERE fund_code = ?) "
                "ORDER BY weight DESC",
                (fund_code, fund_code)
            ).fetchall()
            conn.close()
            return [{'symbol': r[0], 'weight': r[1]} for r in rows if r[0]]
        except Exception as e:
            logger.warning(f"采样读取DB篮子失败 {fund_code}: {e}")
            return []

    async def start(self):
        if self.running: return

        # [AI-2026-08-18] 启用分时采样服务：
        # - 只采样重点基金（target_codes = {'162411'}），DB 压力可控
        # - 汇率改用 DB 美元中间价（exchange_rate.usd_cny_mid），零网络请求
        # - 实时价格从内存缓存读取，零网络请求
        # - 每60秒采样一次，仅 A股交易时段（9:30-15:00）
        enable_sampler = True

        if not enable_sampler:
            logger.info("ℹ️ 分时采样服务已根据配置禁用 (enable_intraday_sampler 默认为 False)")
            return
            
        self.running = True

        # [AI-2026-10-15] 订阅目标基金到实时源（腾讯/新浪缓存依赖订阅才能取到价）。
        # 独立守护进程里 realtime_manager 不会自动订阅这些代码 → 缓存为空 →
        # get_realtime_quote 返回 None → LOF 价格线 0 行。这里在启动后显式订阅，
        # 与 arb-dashboard 行为一致（看板会订阅其配置基金）。ETF 篮子标的(GLD/XOP)由
        # 富途自动连接守护按白名单订阅，本处只订阅 LOF 主代码。
        try:
            rm = getattr(self.market_data, 'realtime_manager', None)
            if rm is not None:
                rm.subscribe(list(self.target_codes))
                logger.info(f"📡 分时采样已订阅实时源符号: {sorted(self.target_codes)}")
        except Exception as e:
            logger.warning(f"⚠️ 订阅实时源符号失败(非致命): {e}")

        self._task = asyncio.create_task(self._sampling_loop())
        logger.info("分时采样服务已启动")

    async def stop(self):
        self.running = False
        if self._task:
            self._task.cancel()
            try: await self._task
            except asyncio.CancelledError: pass
        logger.info("⏹️ 分时采样服务已停止")

    def is_market_open(self):
        """判断是否为 A 股交易时间 (9:30-11:30, 13:00-15:00)，并排除法定节假日"""
        now = datetime.now()
        # 排除周末与法定节假日（补班日已在内判定为交易日）
        if not is_trading_day(now):
            return False

        current_time = now.strftime('%H:%M')
        if '09:30' <= current_time <= '11:30' or '13:00' <= current_time <= '15:00':
            return True
        return False

    async def _sampling_loop(self):
        while self.running:
            # [AI-2026-09-22] 轮次对齐自然分钟：slot 为本轮起算时刻，落库时间戳由它决定。
            slot = datetime.now()
            try:
                if self.is_market_open():
                    # [修复] 同步网络/DB 调用不应跑在事件循环上，整体丢线程池避免 head-of-line 阻塞
                    await asyncio.to_thread(self._perform_sample_sync, slot)
            except Exception as e:
                import traceback
                logger.error(f"🚨 采样循环异常: {e}")
                logger.error(traceback.format_exc())

            # [AI-2026-09-22] 原实现是「跑完再 sleep 60s」⇒ 周期 = 60s + 本轮耗时，
            # 上游一慢（富途额度满/重连、DB 写锁竞争）周期就变成 2~8 分钟且**永久累积漂移**，
            # 分时序列出现大面积分钟空档。现改为「睡到本轮起算时刻的下一个整分」：
            # 慢轮次只吃掉自己那几格，恢复正常后立刻回到逐分钟，不再一路漂下去。
            elapsed = (datetime.now() - slot).total_seconds()
            await asyncio.sleep(max(1.0, 60.0 - (elapsed % 60.0)))

    def _perform_sample_sync(self, slot=None):
        try:
            # 加载所有的配置基金
            all_config_funds = []
            try:
                cfg = self.config_service.get_full_config() or {}
                all_config_funds = cfg.get('funds', []) or []
            except Exception as e:
                logger.error(f"采样服务读取配置基金失败: {e}")

            # [AI-2026-08-20] 东哥指定常用基金：162411（华宝油气）+ 164701（汇添富贵金属）+ 161116（易方达黄金）
            # [2026-11-13] 扩 513350（富国标普石油）+ 159518（嘉实标普石油），均跟踪 XOP
            # 最多5只，每只每天约240条（4小时×60分钟），5只 = 1200条/天，10天 = 12000条 ≈ 2MB
            # [AI-2026-10-15] 改用 self.target_codes（唯一来源，避免与 __init__ 重复定义漂移）
            target_codes = self.target_codes
            
            funds_to_sample = []
            for f in all_config_funds:
                if not isinstance(f, dict):
                    continue
                code = str(f.get('code', '')).strip()
                if code in target_codes:
                    funds_to_sample.append(f)
            
            logger.info(f"📊 采样服务临时限定处理测试基金: {len(funds_to_sample)} 只")
            if not funds_to_sample:
                return
            
            # [AI-2026-08-18] 改用美元中间价汇率（从 DB 读，不新增网络请求）
            # 东哥要求：LOF 基金只使用美元中间价，不需要新浪在岸价
            # [AI-2026-11-27 汇率护栏] 防 09:32 事故重演：采样曾读到 7.338（EUR 量级，
            # 真值 6.7096），ETF 篮子估值 rt_val 齐涨 ~9%，分时图 -8% 假尖峰。
            # 根因未能从代码层复现（usd_cny_mid 读取路径 + INSERT OR REPLACE 并发实验均正常），
            # 护栏不依赖根因，用"值合理性 + 跨轮次偏差"兜底：
            # ①绝对区间 6.5~7.2（2025 年以来实测 6.7075~7.023，留余量；7.338 越界直接拒）
            # ②与上一轮有效值偏差 >2% 判污染（正常日间波动 <0.5%）
            # ③异常时 fail-closed 用上一有效值，绝不把污染值喂给估值。
            current_fx = None
            try:
                conn = self.db._get_conn()
                # [配套改进 2026-09-26] 跳过法定假日 NULL 行（如中秋 9/25 央行不发布中间价），
                # 回退到最近有效汇率，避免假日采样因 FX 缺失而 0 行 / 误触发守卫。
                row = conn.execute(
                    "SELECT usd_cny_mid FROM exchange_rate "
                    "WHERE usd_cny_mid IS NOT NULL ORDER BY date DESC LIMIT 1"
                ).fetchone()
                conn.close()
                if row and row[0]:
                    fx_read = float(row[0])
                    last_good = self._last_good_fx
                    rejected = None
                    # ①绝对区间护栏：2025 年以来 USD/CNY 中间价实测 6.7075~7.023，
                    #   收紧到 6.5~7.2（留余量）。7.338 这类异常值第一层直接拒。
                    if not (6.5 <= fx_read <= 7.2):
                        rejected = f"越界(6.5~7.2)"
                    # ②相对偏差护栏：与上一有效值偏差 >2% 判污染（正常日间波动 <0.5%）。
                    elif last_good is not None and abs(fx_read / last_good - 1) > 0.02:
                        rejected = f"相对上轮偏差 {abs(fx_read / last_good - 1) * 100:.2f}% >2%"
                    if rejected:
                        logger.warning(
                            f"⚠️ [采样守卫] 汇率读数 {fx_read} 被拒({rejected})，"
                            f"沿用上一有效值 {last_good}（防污染/半写入）"
                        )
                        # 无上一有效值则 fail-closed：本轮置 None → 下方 FX 缺失守卫拦截，0 行写入。
                        current_fx = last_good
                    else:
                        current_fx = fx_read
                        self._last_good_fx = fx_read
                        logger.info(f"📊 采样服务使用美元中间价汇率: {current_fx}")
            except Exception as e:
                logger.warning(f"⚠️ 获取美元中间价汇率失败: {e}")
                current_fx = self._last_good_fx

            # [A-守卫] FX 缺失守卫：usd_cny_mid 为 NULL/表空 → 估值必失败、本轮大概率 0 行
            if current_fx is None:
                logger.warning("⚠️ [采样守卫] exchange_rate.usd_cny_mid 缺失或为空，实时估值将失败，本轮可能 0 行写入")

            # [修复] 构建完整符号的实时价格字典（如 ^INDA-EU → 35.5）
            current_etfs = {}
            
            # 第一步：收集所有待采样基金对应的美股ETF（用于实时估值计算）
            us_etf_symbols = set()
            for f in funds_to_sample:
                if f is None:
                    continue
                # [AI-2026-09-22 第2步断源] 取价清单改读 fund_basket_weights 最新日期（DB 唯一权威），
                # 不再读 yaml 的 valuation_portfolio / hedging_portfolio 旧口径。采样取价与计算口径
                # 由此统一（计算侧 DynamicValuationCalculator 本就用 DB _basket 覆盖 yaml portfolio）。
                _fcode = str(f.get('code', '')).strip()
                portfolio = self._load_db_basket(_fcode)
                
                for item in portfolio:
                    if item is None:
                        continue
                    symbol = item.get('symbol', '')  # 完整符号（如 ^INDA-EU）
                    if not symbol:
                        continue
                    
                    # 过滤掉A股ETF代码（6位纯数字或带SZ/SH前缀）
                    # [AI-2026-10-08 方案B] 采样取价集合只放真实可订阅的裸 ETF 符号。
                    # '^GLD-EU' 这类 ^ 区域快照符号（Woody 合成，非交易所真实标的）不进采样清单，
                    # 折叠成裸符号再入集合（'^GLD-EU'→'GLD'），避免对不存在的合成符号走实时盘口取价
                    # （此前 ^GLD-EU 与 GLD 各采一次、价格完全相同，纯属冗余且语义错误）。
                    clean_symbol = symbol.lstrip('^')
                    base_symbol = clean_symbol
                    for suffix in ['-EU', '-JP', '-HK']:
                        if base_symbol.endswith(suffix):
                            base_symbol = base_symbol[:-len(suffix)]
                            break

                    if clean_symbol.isdigit() and len(clean_symbol) == 6:
                        continue
                    if symbol.upper().startswith(('SZ', 'SH')):
                        continue

                    # [核心安全阀解除] 白名单限制已废除
                    # 因为混合基金的重负载美股(TSMC, NVDA等)已经硬路由至富途分流
                    # 剩下的核心套利ETF(GLD, USO, XOP等)不到20只，盈透(IB)完全可以全量接管夜盘流式订阅

                    # 添加到待采集集合（裸符号，去重）
                    us_etf_symbols.add(base_symbol)
            
            logger.info(f"📈 采样服务需要采集的美股ETF: {len(us_etf_symbols)} 只 ({', '.join(list(us_etf_symbols)[:5])})")
            
            # 第二步：采集所有美股ETF的实时价格（9:30-15:00）
            for symbol in us_etf_symbols:
                q = self.market_data.get_realtime_quote(symbol)
                if q and q.get('price'):
                    current_etfs[symbol] = q['price']
                    # [2026-08-24] 补订 ORDER_BOOK 获取真实买卖一价
                    futu_code = symbol.lstrip('^')
                    if hasattr(self.market_data, '_fetch_order_book'):
                        ob_bid, ob_ask, _, _, _, _ = self.market_data._fetch_order_book(futu_code)
                        if ob_bid and ob_bid > 0 and ob_ask and ob_ask > 0:
                            q['bid'] = ob_bid
                            q['ask'] = ob_ask
                    # [2026-08-21] 保存 ETF 买卖一价
                    if 'etf_prices' not in dir(self):
                        self.etf_prices = {}
                    self.etf_prices[symbol] = {
                        'bid': q.get('bid', 0),
                        'ask': q.get('ask', 0),
                        'price': q['price']
                    }
                    logger.info(f"📈 采样ETF: {symbol} price={q['price']}, bid={q.get('bid')}, ask={q.get('ask')}")

            # [A-守卫] ETF 取价守卫：待采美股ETF全部取价失败 → 行情源/OpenD链路断
            _etf_ok = sum(1 for s in us_etf_symbols if s in current_etfs)
            if us_etf_symbols and _etf_ok == 0:
                logger.warning(f"⚠️ [采样守卫] {len(us_etf_symbols)} 只美股ETF全部取价失败(行情源/OpenD链路断?)，本轮估值必缺")

            # 第三步：采集自选LOF基金的实时价格
            for f in funds_to_sample:
                if f is None:  # [修复] 跳过None元素
                    continue
                
                # 获取LOF基金实时价格
                code = str(f.get('code', ''))
                if not code or not code.isdigit():
                    continue
                
                if code.isdigit() and len(code) in [5, 6]:
                    q = self.market_data.get_realtime_quote(code)
                    if q and q.get('price'):
                        current_etfs[code] = q['price']
                        # [2026-08-21] 保存 LOF 买卖一价
                        if 'lof_prices' not in dir(self):
                            self.lof_prices = {}
                        self.lof_prices[code] = {
                            'bid': q.get('bid', 0),
                            'ask': q.get('ask', 0),
                            'price': q['price']
                        }
            
            # 执行采样
            # [AI-2026-09-22] 时间戳改用「本轮起算时刻」(slot) 而非落库时刻 datetime.now()。
            # 取价段若被上游阻塞数分钟，用落库时刻会把 14:44 采到的数据标成 15:11
            # （既越过收盘、又在序列里拉出假空档）。分钟位必须由轮次起点决定。
            now = slot or datetime.now()
            date_str = now.strftime('%Y-%m-%d')
            time_str = now.strftime('%H:%M')
            conn = self.db._get_conn()
            try:
                cursor = conn.cursor()
                written = 0
                for fund in funds_to_sample:
                    if fund is None:  # [修复] 跳过None元素
                        continue
                    code = fund['code']
                    # [2026-08-24] 修复：LOF价格从lof_prices获取，不是current_etfs
                    price = self.lof_prices.get(code, {}).get('price', 0)
                    if price <= 0:
                        continue

                    lof_ask = _scalar_level(self.lof_prices.get(code, {}).get('ask', 0))
                    lof_bid = _scalar_level(self.lof_prices.get(code, {}).get('bid', 0))

                    # [AI-2026-11-21 东哥拍板 B] 原油三基金走 hrv(CL) 专用链路；其余走 ETF 篮子口径。
                    # 两路产出统一六元组 (rt_val, premium, open, close, etf_bid, etf_ask) 共用下方 INSERT。
                    if code in OIL_CODES:
                        oil = self._sample_oil(code, price, lof_bid, lof_ask)
                        if oil is None:
                            continue
                        rt_val, premium, open_premium, close_premium, etf_bid, etf_ask = oil
                    else:
                        # 计算实时估值（传入完整符号格式的current_etfs）
                        res = self.calculator.calculate(fund, current_fx, current_etfs)
                        if not (res and res.get('rt_val') and res['rt_val'] > 0):
                            continue
                        rt_val = res['rt_val']
                        premium = (price / rt_val - 1) * 100

                        # [2026-08-21] 计算真实开仓/平仓溢价率
                        # open_premium = (LOF_ask1 / backendRtValSafe - 1) * 100  # 买LOF吃卖一
                        # close_premium = (LOF_bid1 / backendRtValPeg - 1) * 100   # 卖LOF吃买一
                        # backendRtValSafe: 用ETF买一价（bid）计算
                        #   开仓时卖空ETF吃买一（低价），成本保守→估值偏低→溢价偏高
                        # backendRtValPeg: 用ETF卖一价（ask）计算
                        #   平仓时买平ETF吃卖一（高价），成本激进→估值偏高→溢价偏低
                        # [AI-2026-09-22 第2步断源] 主标的改取 DB 篮子权重最大者（与计算口径一致）
                        portfolio = self._load_db_basket(code)
                        etf_symbol = portfolio[0].get('symbol', '') if portfolio else ''
                        etf_bid = _scalar_level(self.etf_prices.get(etf_symbol, {}).get('bid', 0)) if etf_symbol else 0
                        etf_ask = _scalar_level(self.etf_prices.get(etf_symbol, {}).get('ask', 0)) if etf_symbol else 0

                        # 构建safe/peg两种估值所需的ETF价格字典
                        etfs_safe = dict(current_etfs)  # 默认用last价
                        etfs_peg = dict(current_etfs)
                        if etf_symbol:
                            # safe估值：用ETF bid价（开仓卖空ETF吃买一，成本保守）
                            if etf_bid > 0:
                                etfs_safe[etf_symbol] = etf_bid
                            # peg估值：用ETF ask价（平仓买平ETF吃卖一，成本激进）
                            if etf_ask > 0:
                                etfs_peg[etf_symbol] = etf_ask

                        # 计算backendRtValSafe和backendRtValPeg
                        res_safe = self.calculator.calculate(fund, current_fx, etfs_safe)
                        res_peg = self.calculator.calculate(fund, current_fx, etfs_peg)
                        backend_rt_val_safe = res_safe.get('rt_val', 0) if res_safe else 0
                        backend_rt_val_peg = res_peg.get('rt_val', 0) if res_peg else 0

                        open_premium = None
                        close_premium = None
                        if lof_ask > 0 and backend_rt_val_safe > 0:
                            open_premium = (lof_ask / backend_rt_val_safe - 1) * 100
                        if lof_bid > 0 and backend_rt_val_peg > 0:
                            close_premium = (lof_bid / backend_rt_val_peg - 1) * 100

                    cursor.execute("""
                        INSERT INTO fund_intraday_quotes
                        (fund_code, date, time, price, rt_val, premium, open_premium, close_premium,
                         lof_bid1, lof_ask1, etf_bid1, etf_ask1)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (code, date_str, time_str, price, rt_val, premium,
                          open_premium, close_premium,
                          lof_bid, lof_ask, etf_bid, etf_ask))
                    written += 1
                conn.commit()
                # [A-守卫] 整轮写库守卫：有基金要采却 0 行 → 取价/估值全断，盲窗！
                if len(funds_to_sample) > 0 and written == 0:
                    logger.warning(f"⚠️ [采样守卫] 本轮意图采样 {len(funds_to_sample)} 只基金但 0 行写入，疑似行情源/FX/估值链路静默失败")
            except Exception as e:
                logger.error(f"❌ 采样写入数据库失败: {e}")
                import traceback
                logger.error(traceback.format_exc())
            finally:
                conn.close()
                
        except Exception as e:
            import traceback
            logger.error(f"❌ _perform_sample 异常: {e}")
            logger.error(traceback.format_exc())
            raise
