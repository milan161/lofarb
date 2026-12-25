import asyncio
import logging
import os
import threading
import time as _time
from datetime import datetime
import pandas as pd
from arbcore.utils import silent_failures

logger = logging.getLogger(__name__)

# [AI-2026-11-21 东哥拍板 B] 三只原油基金走 hrv（持仓实时估值）专用链路：
# 分母 = hsv(base_nav) × (1 + Σ wᵢ × (CL现价/CL冻结 − 1))，与 016 观察表、下单时刻估值同源。
# 与其余基金（DynamicValuationCalculator 篮子 ETF 口径）严格分路，绝不混算。
OIL_CODES = {'160723', '161129', '501018'}

# [2026-11-29 东哥定] 商品期货基金走主看板商品估值口径（参考=rt_val / 官方=static_val，
# 161226←AG0、159985←M0），与商品雷达/三线图同源。无 ETF 篮子，不进 ETF 分支。
COMMODITY_CODES = {'161226', '159985'}

# [2026-12-07 东哥定] 四只日经225 ETF 走主看板同款「NK 期货 + 日元汇率」备用估值分支：
# 513880/513000/513520/159866 篮子均 znb_NKY（woody 合成符号，不可直接取价），pos_ratio 各异。
# 抓一次 hf_NK 喂 4 只（10s TTL 共享），不新增美股 ETF 订阅。
# 🔴 513800 是 TOPIX（znb_TPX 现货、公式不同），本轮不采。
JAPAN_NK_CODES = {'513880', '513000', '513520', '159866'}

# NK 期货三档共享取价器（4 只日经 ETF 复用同一次新浪抓取，10s TTL）。
# 新浪 hf_NK 字段：[0]现价 [3]买价 [12]报价日期(YYYY-MM-DD)；与主看板备用分支同一源。
_NK_QUOTE_CACHE = {}                       # 'NK' -> (monotonic_ts, (price, bid, ask, quote_date))  [2026-12-07 加 ask 落库]
_NK_CACHE_LOCK = threading.Lock()
_NK_TTL_S = 10.0

# [2026-11-30 东哥定] 164824 工银印度：本机 IB(clientId=92 type3) 每 5 分钟把真 GIFT Nifty
# 延迟快照增量推 ARM gift_nifty_quotes，ARM 这里只读最新快照算 HRV 落分钟线。
# 🔴 绝不用 INDA ETF 代理；GIFT 快照过期 (>90min) 本轮 0 行，宁缺毋假。
INDIA_CODES = {'164824'}

# CL 现价三档共享取价器（last / bid / ask）：
# - [2026-12-01] IB MCL Level1 实时优先（services.ib_mcl_quote 常驻内存，零网络 IO），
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
        # [2026-12-07 东哥定] 扩 160719 嘉实黄金（篮子 GLD 55.87% + ^GLD-EU 44.13%，与 161116 同源）：
        # 走 ETF 篮子分支（非 hrv/CL）。折叠后只取 GLD，而 GLD 早被 161116/164701 订阅 ⇒
        # 不新增任何美股 ETF 订阅、不新增行情连接，只多 1 只 LOF 主代码 + 1 行/分钟落库。
        # [2026-12-12 东哥定] 扩 4 只纳指/标普500 ETF 采样（为跨日持有回测攒数据）：
        # 513500/159612→SPY 100%、513100/159513→QQQ 100%（篮子 12-10 已落库，rate_type=spot）。
        # 🔴 行情边界（207_a §12-10）：本地 IB 买的是 Network B=NYSE ARCA，SPY 有真价；
        #   QQQ 是 NASDAQ，报 10089 无 IB 价 ⇒ 走富途（ARM OpenD 抓分钟价）。篮子标的 SPY/QQQ
        #   早已在富途白名单(DB 篮子∪IB 核心池 41 个)，不新增订阅额度；本采样走富途不受 IB 影响。
        # [2026-12-12 东哥定 ②] 补 3 只对应的 LOF/ETF 基金代码（篮子均为单一美股 ETF，取价路径清晰）：
        # 161125→SPY 100%(LOF,中间价)、161130→QQQ 100%(LOF,中间价)、159502→XBI 100%(ETF,spot在岸价)。
        # 🔴 161127(标普生物科技=XBI跟踪LOF) 早在 11-20 已入本清单，不重复加。
        # 🔴 XBI 是美股行情标的、不是 6 位基金代码，不进 target_codes；它已在富途订阅白名单
        #   （quote_permission.route='IB' 有 XBI + 161127/159502 篮子=XBI 100%），无需再加。
        self.target_codes = {'162411', '164701', '161116', '160719', '513350', '159518', '161127',
                             '513500', '159612', '513100', '159513',
                             '161125', '161130', '159502'} | OIL_CODES | COMMODITY_CODES | INDIA_CODES | JAPAN_NK_CODES  # [2026-12-12] +3只SPY/QQQ/XBI基金
        self.lof_prices = {}   # [2026-08-21] LOF买卖一价缓存
        self.etf_prices = {}   # [2026-08-21] ETF买卖一价缓存
        # [2026-12-08 东哥拍板] 四只穿透基金（三原油 USO + 164824 INDA）的 8000 详情弹窗曲线
        # 要走 woody 口径（图1），与持仓穿透（图2，HRV/CL·GIFT）分列。woody 估值本来就由
        # calculator.calculate 现算（篮子走 DB 权威，虚拟符号折叠成裸 USO/INDA），这里额外
        # 落一份 woody 三列，图1读之、图2仍读原 HRV 列。其余基金 rt_val 本就是 woody，不需新列。
        self._woody_cols_ready = False
        # [AI-2026-11-27 汇率护栏] 保存最近一次通过校验的美元中间价。
        # 事故：09:32:55 采样读到 7.338（EUR 列量级），真值 6.7096，五只 ETF 基金
        # rt_val 齐涨 ~9%，分时图出现 -8%~-9% 假溢价尖峰。根因未能从代码层复现
        # （usd_cny_mid 列读取 + INSERT OR REPLACE 并发受控实验均正常），
        # 但读数确实异常 ⇒ 护栏以"值合理性 + 跨轮次偏差"兜底，不依赖根因结论。
        # 此缓存作为跨轮次交叉校验基准。
        self._last_good_fx = None  # [兼容保留] 旧单一中间价缓存，新逻辑用下面两路
        # [2026-12-12 东哥拍板] 汇率分路：LOF 用每天固定的中间价、ETF(rate_type=spot) 用
        # 实时变动的在岸价。两路各自独立护栏与缓存，绝不共用（spot 与 mid 天然差约 0.6%，
        # 共用会把正常差异误判成污染）。
        self._last_good_fx_mid = None
        self._last_good_fx_spot = None

    @staticmethod
    def pick_fx(rate_type, fx_mid, fx_spot):
        """[2026-12-12] 汇率分路唯一判定处：rate_type=spot(ETF)→在岸价，其余(LOF)→中间价。

        抽成静态方法便于单测；主流程与测试共用同一判定，杜绝两处逻辑漂移。
        fail-closed：任一值为 None/<=0 时返回 None（调用方 skip 该基金本分钟）。
        """
        is_spot = str(rate_type or '').strip().lower() == 'spot'
        fx = fx_spot if is_spot else fx_mid
        return fx if (fx is not None and fx > 0) else None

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
        # 🔴 ib_mcl_quote 只在东哥本机有效（IB Gateway 127.0.0.1:4001 不在 ARM/AMD）。
        #   云机 ARB_DASHBOARD_MODE=1 直接走新浪，避免每次白等 3s 再回退。
        if os.environ.get("ARB_DASHBOARD_MODE") != "1":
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
                # [2026-12-25 东哥定] ARM 新浪 MCL 分钟入库（source=sina_hf_CL，只填空不覆盖 IB）：
                #   本机 IB 未开机时 ARM 采的这段分钟，供本机开机后 sync_mcl_quotes_from_arm 补缺。
                #   分钟键用行情时间（HH:MM），休市价不更新 → 同分钟 INSERT OR IGNORE 不新增。
                try:
                    from services.ib_mcl_quote import write_mcl_minute_row, SINA_SOURCE, _resolve_db
                    _mk = (quote_time or _time.strftime('%H:%M'))[:5]
                    write_mcl_minute_row(_resolve_db(), contract, _mk, last, bid, ask,
                                         source=SINA_SOURCE, delayed=1, prefer=False)
                except Exception as _we:
                    logger.debug(f"[MCL分钟] 新浪落库跳过({contract}): {_we}")
                return val
            except Exception as e:
                last_err = e
                if attempt < 2:
                    _time.sleep(0.3 * (attempt + 1))
        raise ValueError(f"新浪 {code} 三档抓取失败(已重试3次): {last_err}")

    @staticmethod
    def _fetch_nk_quote():
        """取一次日经期货 NK（新浪 hf_NK）→ (price, bid, ask, quote_date)，10s TTL 四只共享。

        新浪 hf_ 字段（2026-12-07 实测，与原油 `_fetch_cl_quote` 同款，非旧注释的 [3]=bid）：
          [0]=现价(last)  [2]=买一(bid)  [3]=卖一(ask)
          [4]=最高  [5]=最低  [6]=时间  [12]=报价日期 YYYY-MM-DD
        🔴 落库 bid/ask 与原油完全对齐：etf_bid1=f[2] / etf_ask1=f[3]。
        🔴 估值价不在本函数改变：主看板 `market_data_service._get_sina_futures_quote` 把
           f[3] 当 bid 用它算 rt_val（`bid=parts[3]; ask=bid`）。故 `_sample_japan` 的
           rt_val 仍用 f[3]（=ask 变量），与主看板同源——落库 bid/ask 只供盘口回溯，不参与估值。
        🔴 不在这里判报价日新旧——交给 _sample_japan 用 `_quote_newer_than_base` 守卫
           （必须严格晚于基准净值日，否则会把同一天涨跌算两遍）。
        抓取失败不写缓存、照常抛错 ⇒ 该轮 4 只 0 行（宁缺毋假）。
        """
        from arbcore.utils.sina_cache import get_sina_quotes
        now = _time.monotonic()
        with _NK_CACHE_LOCK:
            hit = _NK_QUOTE_CACHE.get('NK')
            if hit and now - hit[0] < _NK_TTL_S:
                return hit[1]
        raw = (get_sina_quotes(['hf_NK']) or {}).get('hf_NK') or ''
        f = raw.split(',')
        price = float(f[0]) if len(f) > 0 and f[0] else 0.0
        bid = float(f[2]) if len(f) > 2 and f[2] else price   # 真实买一 → 落库 etf_bid1
        ask = float(f[3]) if len(f) > 3 and f[3] else price   # 真实卖一 → 落库 etf_ask1（也是主看板估值用价）
        qdate = str(f[12])[:10] if len(f) > 12 and f[12] else ''
        if not (10000 < price < 200000):
            raise ValueError(f"新浪 hf_NK 报价异常: price={price}, raw={raw[:60]}")
        val = (price, bid, ask, qdate)
        with _NK_CACHE_LOCK:
            _NK_QUOTE_CACHE['NK'] = (now, val)
        return val

    def _sample_japan(self, code: str, lof_price: float, lof_bid: float, lof_ask: float):
        """[2026-12-07 东哥定] 四只日经225 ETF 分钟采样，与主看板 NK 备用分支**同源**。

        公式（= 主看板 dashboard_aggregator 备用分支 L1583-1607 的 basket_valuation 单组件）：
            rt_val = basket_valuation(nav_base, pos,
                       [{'symbol':'NKY','current_price':nk_bid,'base_price':nk_base,'weight':1.0}],
                       fx_base, jpy_cny_spot, hedge=None)
            premium = lof_price / rt_val - 1
         基准：T-1 净值 + 基准日日元价(jpy_cny_spot 优先, mid 兜底)；NK 基准 = futures_daily.NK 最新结算。
         报价日守卫：hf_NK 报价日须严格晚于基准净值日，否则不出值（防同一天涨跌算两遍）。
        🔴 不含 znb_NKY 篮子取价（合成符号无行情源）——这是与主看板主分支的唯一差异，
           主分支因 znb_NKY KeyError 本就拿不到价、必然落到这个备用分支。
        返回七元组，与 _sample_commodity 对齐共用下方 INSERT；off_val 恒 None（日本无官方估值列）。
        🔴 [2026-12-07 东哥定] etf_bid1/etf_ask1 落 NK 真实买一/卖一 f[2]/f[3]（与原油完全对齐、
           盘口可回溯）；但 rt_val 仍用 f[3]（主看板估值用价），落库盘口不参与估值、口径零漂移。
        """
        from arbcore.calculators.unified_valuation import basket_valuation
        from services.fund.futures_quotes import _quote_newer_than_base
        try:
            nk_price, nk_bid, nk_ask, nk_date = self._fetch_nk_quote()
        except Exception as e:
            logger.warning(f"[日经采样/{code}] NK 取价失败: {e}")
            return None
        conn = self.db._get_conn()
        try:
            t1 = conn.execute(
                "SELECT h.date, h.nav, COALESCE(r.jpy_cny_spot, r.jpy_cny_mid) AS fx_base "
                "FROM unified_fund_history h LEFT JOIN exchange_rate r ON h.date = r.date "
                "WHERE h.fund_code=? AND h.nav>0 AND (r.jpy_cny_spot>0 OR r.jpy_cny_mid>0) "
                "ORDER BY h.date DESC LIMIT 1", (code,)).fetchone()
            jpy_spot = conn.execute(
                "SELECT jpy_cny_spot FROM exchange_rate WHERE jpy_cny_spot>0 ORDER BY date DESC LIMIT 1").fetchone()
            # [2026-12-21 东哥定] NK 基准必须 ≤ 基准净值日(t1[0]=h.date)，不能裸取最新——
            #   否则期货表基准日之后的结算会被算进以 T 日为基准的估值(重复计算涨幅)。
            nk_base = conn.execute(
                "SELECT settle_price FROM futures_daily WHERE symbol='NK' AND settle_price>0 "
                "AND date<=? ORDER BY date DESC LIMIT 1", (t1[0],)).fetchone()
            pos_row = conn.execute(
                "SELECT pos_ratio FROM unified_fund_list WHERE fund_code=?", (code,)).fetchone()
        finally:
            conn.close()
        if not t1 or not jpy_spot or not nk_base or not pos_row:
            return None
        if not _quote_newer_than_base(nk_date, t1[0], code, 'NK'):
            return None
        try:
            # 估值用价锁 f[3]（=nk_ask）：与主看板 `_get_sina_futures_quote` 的 bid=parts[3] 完全同源。
            # 不能用 nk_bid(f[2])，否则相对主看板 rt_val 漂移一档。
            rt_val = basket_valuation(
                float(t1[1]), float(pos_row[0]),
                [{'symbol': 'NKY', 'current_price': nk_ask, 'base_price': float(nk_base[0]), 'weight': 1.0}],
                float(t1[2]), float(jpy_spot[0]), hedge=None)
        except (TypeError, ValueError, ZeroDivisionError) as e:
            logger.warning(f"[日经采样/{code}] 估值计算失败: {e}")
            return None
        if not rt_val or rt_val <= 0:
            return None
        premium = (lof_price / rt_val - 1) * 100 if lof_price > 0 else None
        open_prem = (lof_ask / rt_val - 1) * 100 if lof_ask > 0 else None
        close_prem = (lof_bid / rt_val - 1) * 100 if lof_bid > 0 else None
        # 落库盘口 = NK 真实买一 f[2] / 卖一 f[3]（与原油 etf_bid1/etf_ask1 同款语义，供回溯）；
        # 注意这两个值不参与上面 rt_val 计算（估值锁 f[3]），纯落库。off_val 恒 None（日本无官方估值）。
        return (rt_val, premium, open_prem, close_prem, nk_bid, nk_ask, None)

    def _sample_commodity(self, code: str, lof_price: float, lof_bid: float, lof_ask: float):
        """[2026-11-29 东哥定] 商品基金分钟采样（161226 白银/159985 豆粕）。

        口径与主看板商品 TAB / 商品雷达 / 三线图同源：
            参考估值(rt_val) = NAV(T-1) × 期货现价 / 昨结算
            官方估值(off_val) = NAV(T-1) × VWAP / 昨结算
        数据源全为本机：NAV 取 unified_fund_history(T-1)，期货现价/VWAP/昨结算取
        _get_ag0_future_quote / _get_m0_future_quote（与主看板同一函数）。
        返回七元组 (rt_val, premium, open_prem, close_prem, fut_bid, fut_ask, off_val)；
        任一关键值缺失 → 返回 None（宁缺毋假，本轮该基金 0 行）。
        """
        from services.fund_service import _get_ag0_future_quote, _get_m0_future_quote
        fut_sym = 'AG0' if code == '161226' else 'M0'
        try:
            quote = (_get_ag0_future_quote() if fut_sym == 'AG0'
                     else _get_m0_future_quote()) or {}
        except Exception as e:
            logger.warning(f"[商品采样/{code}] {fut_sym} 盘口取价失败: {e}")
            return None
        price = float(quote.get('price') or 0)
        vwap = float(quote.get('vwap') or 0)
        settle = float(quote.get('settlement') or 0)
        fut_bid = float(quote.get('bid') or 0)
        fut_ask = float(quote.get('ask') or 0)
        if not (price > 0 and settle > 0):
            return None
        # NAV(T-1)：本机库最近一条非空日净值（采样时刻当日净值未公布，用最近已公布日）
        conn = self.db._get_conn()
        try:
            row = conn.execute(
                "SELECT nav FROM unified_fund_history "
                "WHERE fund_code=? AND nav IS NOT NULL AND nav>0 AND date<=? "
                "ORDER BY date DESC LIMIT 1",
                (code, datetime.now().strftime('%Y-%m-%d'))).fetchone()
            # 🔴 [与主看板同源] 期货当日官方收盘/结算优先取 futures_daily（当日结算直采，
            # 16:36 后落库）；未落库时才用 quote 实时价。绝不静默用隔夜缓存价顶替
            # ——否则 11-27 算出 1.0894 而主看板 1.1796 两条线打架。
            today = datetime.now().strftime('%Y-%m-%d')
            fr = conn.execute(
                "SELECT close_price, settle_price FROM futures_daily "
                "WHERE symbol=? AND date=? AND close_price>0 AND settle_price>0",
                (fut_sym, today)).fetchone()
        finally:
            conn.close()
        nav = float(row[0]) if row and row[0] else 0
        if nav <= 0:
            return None
        # 当日官方价已落库 → 覆盖 quote 的价/结算（与主看板盘后口径一致）
        if fr:
            price = float(fr[0]); settle = float(fr[1])
            # 盘后官方估值用当日结算价，VWAP 让位（主看板 static_val=结算价）
            vwap = float(fr[1])
        ref_val = nav * price / settle
        # 官方估值：盘中用 VWAP（动态结算均价）；VWAP 缺失则回退期货现价（绝不静默造数）
        off_val = nav * (vwap if vwap > 0 else price) / settle
        premium = (lof_price / ref_val - 1) * 100 if lof_price > 0 else None
        # 开/平溢价用期货盘口现档（与主看板 safe/peg 同源），缺档则留空
        safe_val = nav * fut_bid / settle if fut_bid > 0 else 0
        peg_val = nav * fut_ask / settle if fut_ask > 0 else 0
        open_prem = (lof_bid / safe_val - 1) * 100 if lof_bid > 0 and safe_val > 0 else None
        close_prem = (lof_ask / peg_val - 1) * 100 if lof_ask > 0 and peg_val > 0 else None
        return (ref_val, premium, open_prem, close_prem, fut_bid, fut_ask, off_val)

    def _sample_india(self, code: str, lof_price: float, lof_bid: float, lof_ask: float):
        """[2026-11-30 东哥定] 164824 工银印度分钟采样（真 GIFT Nifty HRV，单档）。

        与本机 /api/fund/164824/holding-realtime 完全同口径：
            HRV = T−1 持仓静态估值 holding_static_val × (1 + GIFT 当日涨跌%)
        GIFT 源 = 本机 IB clientId=92 type3 每 5 分钟推来的 ib_delayed_rt3 快照（约 10~20 分钟延迟）。
        🔴 无 ETF bid/ask 分母、无 β、无 INDA 代理：open/close 只用 LOF 买一/卖一 ÷ 同一个 HRV。
        快照过期 (>90min) 或静态估值缺失 → 返回 None（本轮该基金 0 行）。
        返回七元组，与 _sample_commodity 对齐共用下方 INSERT。
        """
        conn = self.db._get_conn()
        try:
            base = conn.execute(
                "SELECT date, holding_static_val FROM unified_fund_history "
                "WHERE fund_code=? AND holding_static_val IS NOT NULL AND holding_static_val>0 "
                "AND date<? ORDER BY date DESC LIMIT 1",
                (code, datetime.now().strftime('%Y-%m-%d'))).fetchone()
            gift = conn.execute(
                "SELECT quote_ts_bj, price, change_pct FROM gift_nifty_quotes "
                "WHERE source='ib_delayed_rt3' ORDER BY quote_ts_bj DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        if not base or not gift or gift[2] is None:
            return None
        try:
            ts = datetime.strptime(str(gift[0]), '%Y-%m-%d %H:%M:%S')
        except (TypeError, ValueError):
            return None
        lag_min = (datetime.now() - ts).total_seconds() / 60.0
        if lag_min < -5 or lag_min > 90:
            logger.warning(f"[印度采样/{code}] GIFT 快照过期 {lag_min:.1f} 分钟，本轮 0 行")
            return None
        hsv = float(base[1])
        hrv = hsv * (1.0 + float(gift[2]) / 100.0)
        if not (hsv > 0 and hrv > 0):
            return None
        premium = (lof_price / hrv - 1) * 100 if lof_price > 0 else None
        # [2026-12-17 修正] 四口径铁律（东哥 12-16 定）：①开仓砸单 = LOF**卖一** ÷ 估值 − 1；
        #   ③平仓砸单 = LOF**买一** ÷ 估值 − 1。原实现两列写反（open 用 bid / close 用 ask），
        #   与 _sample_oil(459-460)、通用分支(949-951) 及主看板 rt_premium(lof_ask1) 不一致 ⇒ 订正。
        open_prem = (lof_ask / hrv - 1) * 100 if lof_ask > 0 else None
        close_prem = (lof_bid / hrv - 1) * 100 if lof_bid > 0 else None
        return (hrv, premium, open_prem, close_prem, None, None, None)

    def _sample_oil(self, code: str, lof_price: float, lof_bid: float, lof_ask: float):
        """[AI-2026-11-21 东哥拍板 B] 原油基金 hrv 链路估值，返回 (rt_val, premium, open, close, bid, ask)。

        口径（[2026-12-20 东哥定] 与 SmartTrade / auto_direct 完全同源）：
          est(level) = hrv_leg（逐腿按真实合约月加权，Brent 腿用 BZ 实时价）
          premium     = LOF现价 / est(last) − 1
          open_premium= LOF卖一 / est(bid)  − 1   （开仓吃卖一，CL 用买一档→估值低→溢价高，与 ETF safe 同向）
          close_premium=LOF买一 / est(ask) − 1    （平仓吃买一，CL 用卖一档→估值高→溢价低，与 ETF peg 同向）
        🔴 旧口径 contracts[selected_contract].hrv = 全腿假设同一 CL 月，仅作 A/B 诊断；
           生产折价曲线/雷达/自动下单统一用 hrv_leg。BZ 当前只有新浪 hf_OIL 成交价（无 bid/ask），
           因此 safe/peg 差异只来自 CL 腿，Brent 腿三档共用同一 BZ 现价。
        cl_fetcher 三档共用 _fetch_cl_quote 的 10s 缓存 ⇒ 一次真实抓取喂三条线。
        任一档估值失败 → 返回 None，本轮该基金 0 行（宁缺毋假，不编造）。
        [2026-12-19 东哥拍板 C 方案] 基准日落后应有 T-1（stale_base）同样返回 None 拒写：
          以前会静默用 T-2 基准算出偏 0.3~1.3pp 的假 op/cp 落库，污染雷达/回测/报警。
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
            if r.get('stale_base'):
                logger.warning(
                    f"🛢️ {code} hrv[{level}] 基准日 {r.get('base_date')} < 应有 "
                    f"{r.get('expected_base_date')}（T-1 hsv 未就绪）→ 本轮拒采（C fail-closed）")
                return None
            if selected is None:
                selected = r.get('selected_contract')
            hrv_leg = r.get('hrv_leg')
            if not hrv_leg or hrv_leg <= 0:
                logger.warning(
                    f"🛢️ {code} hrv_leg[{level}] 失败: 逐腿真实月不可用 "
                    f"(missing={r.get('hrv_leg_missing')})")
                return None
            results[level] = hrv_leg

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

    def _basket_stale_symbols(self, portfolio):
        """[2026-12-09 东哥定·残档 fail-closed] 篮子里"富途无报价"的成分（无则空列表）。

        为什么要在进 calculate 之前再拦一道（源头已经拦过一次了）：
          `calculator.calculate(fund, fx, current_etfs)` 收到的 current_etfs 只有"价格"、
          没有"来源"标记，缺失的实时价会被 assemble_dynamic_components **退化成 T-1 基准价**
          （valuation_data_engine.py 第 176-180 行），于是 rt_val 变成一条直线，
          折溢价率跟着 LOF 价格 1:1 平移——看着像一个正常数字，实际是拿昨天的 ETF 价
          算今天的溢价率。残档标的正会触发这条路，所以必须整只基金跳过：本分钟不落库。

        只认带 stale 标记的（富途明确说没报价）；普通缺失（未订阅标的、指数符号、
        美股休市）仍走原有退化逻辑，不改变既有行为。
        """
        try:
            fr = getattr(self.market_data, 'futu_reader', None)
            if fr is None or not hasattr(fr, 'is_stale'):
                return []
            out = []
            for item in (portfolio or []):
                sym = str((item or {}).get('symbol', '') or '').lstrip('^')
                for _suf in ('-EU', '-JP', '-HK'):
                    if sym.endswith(_suf):
                        sym = sym[:-len(_suf)]
                        break
                if sym and fr.is_stale(sym):
                    out.append(sym)
            return out
        except Exception as e:
            # 检查失败不能拖垮采样：退回旧行为（照常算），只是少了这层保护
            logger.debug(f"[采样] 残档检查失败: {e}")
            return []

    def _ensure_woody_cols(self):
        """[2026-12-08 东哥拍板] 幂等给 fund_intraday_quotes 加 woody 三列（本机+ARM 两侧各自会执行）。
        不改 db_manager 公共建表，避免波及其它程序；ADD COLUMN IF NOT EXISTS 用 try/except 兼容老 SQLite。"""
        if self._woody_cols_ready:
            return
        conn = self.db._get_conn()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(fund_intraday_quotes)").fetchall()}
            for col, decl in (('woody_val', 'REAL'), ('woody_open_premium', 'REAL'), ('woody_close_premium', 'REAL')):
                if col not in cols:
                    conn.execute(f"ALTER TABLE fund_intraday_quotes ADD COLUMN {col} {decl}")
            conn.commit()
            self._woody_cols_ready = True
        except Exception as e:
            # 加列失败绝不能拖垮 HRV 主采样：INSERT 会据此标志降级为旧列集合。
            logger.error(f"[woody列] 加列失败，本进程 woody 列写入降级(图1该日空白，HRV不受影响): {e}")
            self._woody_cols_ready = False
        finally:
            conn.close()

    def _calc_woody(self, fund, current_fx, current_etfs, lof_bid, lof_ask):
        """[2026-12-08 东哥拍板] 对三原油+164824 额外算 woody 口径 Safe/Peg（给图1详情弹窗）。
        与 161116 等普通基金的 else 分支同款：calculator.calculate 走 DB 篮子，虚拟符号已折叠成
        裸 USO/INDA。返回 (woody_val, woody_open, woody_close)，算不出返回 (None, None, None)，
        HRV 主链路不受影响（宁缺毋假）。"""
        woody_val = woody_open = woody_close = None
        try:
            res = self.calculator.calculate(fund, current_fx, current_etfs)
            if not (res and res.get('rt_val') and res['rt_val'] > 0):
                return (None, None, None)
            woody_val = res['rt_val']
            # 与 else 分支同构：主标的 bid→Safe（开仓不利价）、ask→Peg（平仓不利价）
            portfolio = self._load_db_basket(str(fund.get('code', '')))
            etf_symbol = portfolio[0].get('symbol', '') if portfolio else ''
            etf_bid = _scalar_level(self.etf_prices.get(etf_symbol, {}).get('bid', 0)) if etf_symbol else 0
            etf_ask = _scalar_level(self.etf_prices.get(etf_symbol, {}).get('ask', 0)) if etf_symbol else 0
            etfs_safe, etfs_peg = dict(current_etfs), dict(current_etfs)
            if etf_symbol:
                if etf_bid > 0:
                    etfs_safe[etf_symbol] = etf_bid
                if etf_ask > 0:
                    etfs_peg[etf_symbol] = etf_ask
            r_safe = self.calculator.calculate(fund, current_fx, etfs_safe)
            r_peg = self.calculator.calculate(fund, current_fx, etfs_peg)
            safe_v = r_safe.get('rt_val', 0) if r_safe else 0
            peg_v = r_peg.get('rt_val', 0) if r_peg else 0
            if lof_ask > 0 and safe_v > 0:
                woody_open = (lof_ask / safe_v - 1) * 100
            if lof_bid > 0 and peg_v > 0:
                woody_close = (lof_bid / peg_v - 1) * 100
        except Exception as e:
            logger.warning(f"[woody估值/{fund.get('code')}] 现算失败(不影响HRV): {e}")
        return (woody_val, woody_open, woody_close)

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
            except asyncio.CancelledError as e:
                silent_failures.note('services.intraday.sampler_service.stop', e)
        logger.info("⏹️ 分时采样服务已停止")

    def is_market_open(self):
        """[2026-12-02 东哥定·统一门禁] 直接委托 arbcore 权威 is_a_share_session()。
        原本地硬编码 '09:30' 两段式 + 本地节假日表 _CN_HOLIDAYS_2026 已不用（保留仅供历史参考），
        避免多处重复定义时段/假日，改开盘时间只需改 arbcore.market_calendar 一个常量。
        新口径：9:15-15:00 连续含午休，交易日判定同源。"""
        try:
            from arbcore.utils.market_calendar import is_a_share_session
            return bool(is_a_share_session())
        except Exception:
            # 降级：拿不到权威时段判定时用本地原逻辑（周末/假日仍挡）
            now = datetime.now()
            if not is_trading_day(now):
                return False
            current_time = now.strftime('%H:%M')
            return '09:15' <= current_time <= '15:00'  # [2026-12-02] 9:30→9:15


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
            
            # ── [2026-12-12 东哥拍板] 汇率分路：LOF 用每天固定的中间价，ETF 用实时在岸价 ──
            # 历史：本段原先只读 usd_cny_mid 一路、喂给所有基金。但 rate_type=spot 的 ETF
            #   （513350/159518 等 28 只）主看板估值是**在岸价 usd_cny_spot**（见
            #   dashboard_aggregator 的 _FUNDS_WITH_SPOT_RATE 分支），采样表却用中间价 ⇒
            #   同一时刻采样 op/cp 与主看板 rt_val 口径不一致（11-18 op 0.972% vs woody 1.64%）。
            # 现在拆成两路：fx_mid(usd_cny_mid, LOF) / fx_spot(usd_cny_spot, ETF)，
            #   通用分支按 fund.rate_type 选；两路**各自独立护栏**，绝不共用缓存
            #   （spot 与 mid 天然差约 0.6%，共用会把正常差误判成 >2% 之外的污染）。
            # 护栏规则沿用 2026-11-27 防 09:32 事故方案：
            #   ①绝对区间 6.5~7.2（2025 年以来实测 6.65~7.02，留余量；7.338 越界直接拒）
            #   ②与上一轮有效值偏差 >2% 判污染（正常日间波动 <0.5%）
            #   ③异常 fail-closed 用上一有效值，无上一有效值则 None → 对应路基金不写库。
            def _read_fx_guarded(col, last_good, label):
                """返回 (fx, new_last_good)。读取失败/越界/污染 → fail-closed 用 last_good。"""
                try:
                    conn = self.db._get_conn()
                    # 跳过法定假日 NULL 行，回退最近有效值（如中秋 9/25 央行不发布中间价）
                    row = conn.execute(
                        f"SELECT {col} FROM exchange_rate "
                        f"WHERE {col} IS NOT NULL ORDER BY date DESC LIMIT 1"
                    ).fetchone()
                    conn.close()
                    fx_read = float(row[0]) if (row and row[0]) else None
                except Exception as e:
                    logger.warning(f"⚠️ [采样守卫] 读取{label}失败: {e}")
                    return last_good, last_good
                if fx_read is None:
                    return last_good, last_good
                rejected = None
                if not (6.5 <= fx_read <= 7.2):
                    rejected = f"越界(6.5~7.2)"
                elif last_good is not None and abs(fx_read / last_good - 1) > 0.02:
                    rejected = f"相对上轮偏差 {abs(fx_read / last_good - 1) * 100:.2f}% >2%"
                if rejected:
                    logger.warning(
                        f"⚠️ [采样守卫] {label}读数 {fx_read} 被拒({rejected})，"
                        f"沿用上一有效值 {last_good}（防污染/半写入）"
                    )
                    return last_good, last_good
                logger.info(f"📊 采样服务使用{label}: {fx_read}")
                return fx_read, fx_read

            fx_mid, self._last_good_fx_mid = _read_fx_guarded(
                'usd_cny_mid', self._last_good_fx_mid, '美元中间价(LOF用)')
            fx_spot, self._last_good_fx_spot = _read_fx_guarded(
                'usd_cny_spot', self._last_good_fx_spot, '美元在岸价(ETF用)')

            # [A-守卫] FX 缺失守卫：某路为 None → 该路基金估值必失败、本轮对应 0 行
            if fx_mid is None:
                logger.warning("⚠️ [采样守卫] exchange_rate.usd_cny_mid 缺失或为空，LOF 实时估值将失败")
            if fx_spot is None:
                logger.warning("⚠️ [采样守卫] exchange_rate.usd_cny_spot 缺失或为空，ETF 实时估值将失败")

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
                # [2026-12-07] 日经225 ETF 走专用 NK 期货估值分支，篮子 znb_NKY 是
                # woody 合成符号（无 symbol_sources 路由），get_realtime_quote 会 KeyError
                # 拖垮整轮采样 ⇒ 绝不进通用 ETF 取价集合（LOF 主代码价仍在第三步采）。
                if _fcode in JAPAN_NK_CODES:
                    continue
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
            # [2026-12-08] 幂等确保 woody 三列存在（本机+ARM 各自执行，不动公共建表）
            self._ensure_woody_cols()
            # [2026-12-23 东哥拍板 B] 每分钟跳过汇总：此前 price<=0 / 各估值分支返回 None
            # 全是静默 continue，12-22 富途重连断供后无任何日志能定位「哪几只、哪一分钟、
            # 因何跳过」，只能事后反推分钟表。这里按原因收集本轮跳过清单，轮末打一行 INFO
            # 汇总（有跳过才输出明细，全写入只打一行总量），日志可观测、不刷屏。
            skips: dict[str, list[str]] = {}

            def _skip(reason: str, code) -> None:
                skips.setdefault(reason, []).append(str(code))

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
                        _skip('LOF报价缺失', code)
                        continue

                    lof_ask = _scalar_level(self.lof_prices.get(code, {}).get('ask', 0))
                    lof_bid = _scalar_level(self.lof_prices.get(code, {}).get('bid', 0))

                    # [AI-2026-11-21 东哥拍板 B] 原油三基金走 hrv(CL) 专用链路；其余走 ETF 篮子口径。
                    # 两路产出统一六元组 (rt_val, premium, open, close, etf_bid, etf_ask) 共用下方 INSERT。
                    off_val = None
                    if code in COMMODITY_CODES:
                        cm = self._sample_commodity(code, price, lof_bid, lof_ask)
                        if cm is None:
                            _skip('商品估值不可用', code)
                            continue
                        rt_val, premium, open_premium, close_premium, etf_bid, etf_ask, off_val = cm
                    elif code in INDIA_CODES:
                        india = self._sample_india(code, price, lof_bid, lof_ask)
                        if india is None:
                            _skip('印度HRV不可用', code)
                            continue
                        rt_val, premium, open_premium, close_premium, etf_bid, etf_ask, off_val = india
                    elif code in OIL_CODES:
                        oil = self._sample_oil(code, price, lof_bid, lof_ask)
                        if oil is None:
                            _skip('原油HRV不可用', code)
                            continue
                        rt_val, premium, open_premium, close_premium, etf_bid, etf_ask = oil
                    elif code in JAPAN_NK_CODES:
                        jp = self._sample_japan(code, price, lof_bid, lof_ask)
                        if jp is None:
                            _skip('日经估值不可用', code)
                            continue
                        rt_val, premium, open_premium, close_premium, etf_bid, etf_ask, off_val = jp
                    else:
                        # [2026-12-12 东哥拍板] 汇率分路：spot(ETF)用在岸价，其余(LOF)用中间价。
                        # 与 8000 主看板 _FUNDS_WITH_SPOT_RATE 分支逐字同口径（判定统一走 pick_fx）。
                        current_fx = self.pick_fx(fund.get('rate_type'), fx_mid, fx_spot)
                        if current_fx is None:
                            logger.warning(f"[采样守卫] {code} 所需汇率缺失或为污染态，本分钟跳过")
                            _skip('汇率缺失', code)
                            continue
                        # [AI-2026-09-22 第2步断源] 主标的改取 DB 篮子权重最大者（与计算口径一致）
                        portfolio = self._load_db_basket(code)
                        # [2026-12-09 东哥定·残档 fail-closed] 篮子里有"富途无报价"的标的
                        #   ⇒ 本分钟直接不落库。理由见 _basket_stale_symbols 的 docstring：
                        #   calculate() 拿到的只有价格、没有来源标记，缺失的实时价会被
                        #   退化成 T-1 基准价，算出一个"冻结但看着合理"的假折溢价率。
                        _stale_syms = self._basket_stale_symbols(portfolio)
                        if _stale_syms:
                            logger.info(f"[采样] {code} 篮子成分 {','.join(_stale_syms)} "
                                        f"富途无报价（残档）→ 本分钟不落库（宁缺毋假）")
                            _skip('篮子残档', code)
                            continue
                        # [2026-12-16 东哥拍板 C] 估值分母与砸单开/平**全部走实时盘口 bid/ask**，
                        #   不再用 ETF 成交价(last)当分母；且多腿基金**所有腿**都换盘口价，
                        #   不只 portfolio[0]（原实现只替主腿、其余腿仍是 last，口径不干净）。
                        #   铁律 11d：任何基金估值分母禁用成交价/收盘价。美股 5×23 交易、
                        #   A股时段=美股 EXTEND 有真实盘口，2026-12-16 定。
                        #   取价规则：bid>0 用 bid；bid 缺失但 ask>0 用 ask（EARLY 单边属正常形态，11b）；
                        #   两者都缺则保留原值（此时 _basket_stale_symbols 通常已拦截，属最后兜底）。
                        etfs_bid = dict(current_etfs)
                        etfs_ask = dict(current_etfs)
                        for _sym, _ep in self.etf_prices.items():
                            _b = _scalar_level(_ep.get('bid', 0))
                            _a = _scalar_level(_ep.get('ask', 0))
                            if _b > 0:
                                etfs_bid[_sym] = _b
                                etfs_ask[_sym] = _a if _a > 0 else _b
                            elif _a > 0:
                                etfs_bid[_sym] = _a
                                etfs_ask[_sym] = _a

                        # A 案：rt_val 分母 = 全腿 bid（与 open_premium 同源，消除 last 优先隐患）
                        res = self.calculator.calculate(fund, current_fx, etfs_bid)
                        if not (res and res.get('rt_val') and res['rt_val'] > 0):
                            _skip('估值计算失败', code)
                            continue
                        rt_val = res['rt_val']
                        # [2026-12-16 东哥定] premium 列改①开仓砸单口径：分子用 LOF 卖一(ask)，
                        #   与「单一位置统一①」一致。LOF 卖一缺失（收盘后 A股无盘口、只剩成交价）
                        #   退现价 price 兜底；主看板兜底读该行时按 lof_ask1 是否为空判定并标 last。
                        premium = None
                        if lof_ask > 0:
                            premium = (lof_ask / rt_val - 1) * 100
                        elif price > 0:
                            premium = (price / rt_val - 1) * 100

                        # [2026-08-21] 真实开仓/平仓溢价率：
                        #   open_premium = LOF卖一 / 估值Safe − 1（买LOF吃卖一、卖空ETF吃买一，成本保守）
                        #   close_premium = LOF买一 / 估值Peg − 1（卖LOF吃买一、买平ETF吃卖一，成本激进）
                        # 落库盘口列（主标的，供回溯）——取值口径不动
                        etf_symbol = portfolio[0].get('symbol', '') if portfolio else ''
                        etf_bid = _scalar_level(self.etf_prices.get(etf_symbol, {}).get('bid', 0)) if etf_symbol else 0
                        etf_ask = _scalar_level(self.etf_prices.get(etf_symbol, {}).get('ask', 0)) if etf_symbol else 0

                        # Safe=rt_val（全腿 bid，同源）；Peg=全腿 ask 再算一次
                        backend_rt_val_safe = rt_val
                        res_peg = self.calculator.calculate(fund, current_fx, etfs_ask)
                        backend_rt_val_peg = res_peg.get('rt_val', 0) if res_peg else 0

                        open_premium = None
                        close_premium = None
                        if lof_ask > 0 and backend_rt_val_safe > 0:
                            open_premium = (lof_ask / backend_rt_val_safe - 1) * 100
                        if lof_bid > 0 and backend_rt_val_peg > 0:
                            close_premium = (lof_bid / backend_rt_val_peg - 1) * 100

                    # [2026-12-08 东哥拍板] 四只穿透基金额外落 woody 口径（图1详情弹窗），
                    # 与 HRV 原列（图2持仓穿透）分列；其余基金 rt_val 本就是 woody，新列留 None。
                    woody_val = woody_open = woody_close = None
                    if code in OIL_CODES or code in INDIA_CODES:
                        # [2026-12-12] 原油/印度均为 LOF，woody 口径固定用中间价（不再依赖
                        # 通用分支的 current_fx，避免分支未赋值时取到上一轮残留值）。
                        woody_val, woody_open, woody_close = self._calc_woody(fund, fx_mid, current_etfs, lof_bid, lof_ask)

                    if self._woody_cols_ready:
                        cursor.execute("""
                            INSERT INTO fund_intraday_quotes
                            (fund_code, date, time, price, rt_val, premium, open_premium, close_premium,
                             lof_bid1, lof_ask1, etf_bid1, etf_ask1, off_val,
                             woody_val, woody_open_premium, woody_close_premium)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (code, date_str, time_str, price, rt_val, premium,
                              open_premium, close_premium,
                              lof_bid, lof_ask, etf_bid, etf_ask, off_val,
                              woody_val, woody_open, woody_close))
                    else:
                        # [降级] woody 三列不可用 → 只写原列，保住 HRV 主链路（图1该日空白，宁缺毋假）
                        cursor.execute("""
                            INSERT INTO fund_intraday_quotes
                            (fund_code, date, time, price, rt_val, premium, open_premium, close_premium,
                             lof_bid1, lof_ask1, etf_bid1, etf_ask1, off_val)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (code, date_str, time_str, price, rt_val, premium,
                              open_premium, close_premium,
                              lof_bid, lof_ask, etf_bid, etf_ask, off_val))
                    written += 1
                conn.commit()
                # [2026-12-23 东哥拍板 B] 每分钟跳过汇总：把静默 continue 变成一行可检索日志
                skipped = sum(len(cs) for cs in skips.values())
                if skipped:
                    detail = "；".join(
                        f"{reason} {len(cs)}只({','.join(cs[:6])}{'...' if len(cs) > 6 else ''})"
                        for reason, cs in skips.items()
                    )
                    logger.info(
                        f"📊 [采样汇总] {time_str} 写入 {written}/{len(funds_to_sample)} "
                        f"跳过 {skipped}：{detail}"
                    )
                else:
                    logger.info(f"📊 [采样汇总] {time_str} 写入 {written}/{len(funds_to_sample)}，无跳过")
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
