import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta
import requests
from services.fund.http_clients import _sina_session, _throttle_sina_request
from services.fund.cache_store import _futures_cache, _FUTURES_CACHE_TTL
from arbcore.utils import silent_failures

logger = logging.getLogger('services.fund_service')


# [AI-2026-10-06] 非交易日检测：汇率中间价未公布（exchange_rate 最新日期 != 今天）
#   → 周末/法定假日，实时估值无意义，整体跳过（避免逐只基金刷 WARNING）。
#   判定依据：exchange_rate 表最新一行日期。交易日 daily_updater 9:20 落库当日中间价，
#   故"最新日期==今天"即视为交易日；节假日/周末最新行为上一交易日 → 非交易日。
_trading_day_cache = {'value': None, 'time': 0.0}
def _is_trading_day(conn) -> bool:
    """判定今日是否为「中间价已公布的交易日」。
    中间价(usd/hkd/jpy_cny_mid)仅在境内交易日由央行公布；节假日/周末虽仍可能有
    即期 spot 行情，但中间价列为 NULL，且 exchange_rate 每日仍会落一行。故以"最新一行
    是否存在任一中间价"作为交易日信号，而非单纯比较日期——这样国庆等长假期
    （每日都有 spot 行、但 mid 全空）才能被正确识别为非交易日，整体跳过实时估值计算。
    [AI-2026-10-11 决策] 曾尝试在此前置 A 股市场日历守卫（周末/法定假日直接 False），
    实测发现副作用：161226/159985 的实时块与「昨结算价」独立展示整块挂在 trading_day 上，
    周末被判非交易日会连"昨结算价/官方估值"一起丢掉（与东哥"始终展示昨结算价"相冲突）。
    故此处**回退**日历守卫、保持原「中间价已公布」判据；周末涨跌幅错位改由消费端就地修正
    （prev_close 用 is_a_share_session 守卫，见 metrics prev_close 段），互不干扰。

    [AI-2026-12-16 东哥拍板 · 修早盘竞态] 上面"中间价已公布"判据有致命时窗：交易日
    daily_updater 09:20 才落当日中间价，09:00-09:20 最新一行(今日)mid 全空 ⇒ 误判非交易日
    ⇒ 52 只实时估值整体跳过（12-16 实测全"无取价源"）。改为 A股交易日历 is_trading_day('A_SHARE', 北京日期)
    判交易日：真实周末/法定假日仍 False（保留 10-11 昨结算价语义），交易日恒 True（哪怕 mid 未落库）。
    日历库不可用/异常时降级回原「中间价已公布」判据，fail-safe 不崩。
    """
    now = time.time()
    if _trading_day_cache['value'] is not None and (now - _trading_day_cache['time']) < 60:
        return _trading_day_cache['value']
    # [2026-12-16] 主判据：A股交易日历（已含 chinese_calendar 调休补班，东哥 10-13 校准口径）
    try:
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        from arbcore.utils.market_calendar import is_trading_day as _cal_is_trading_day
        _bj_date = _dt.now(_tz(_td(hours=8))).date()  # 显式北京日期，勿用 date.today()（ARM 为 UTC）
        _trading_day_cache['value'] = bool(_cal_is_trading_day('A_SHARE', _bj_date))
        _trading_day_cache['time'] = now
        if not _trading_day_cache['value']:
            logger.info("[REALTIME] 今日 A股非交易日（交易日历），整体跳过实时估值计算")
        return _trading_day_cache['value']
    except Exception as _cal_err:
        # 日历库不可用 ⇒ 降级原「中间价已公布」判据（fail-safe，不因日历异常全崩）
        logger.warning("[REALTIME] 交易日历不可用(%s)，降级中间价判据: %s", type(_cal_err).__name__, _cal_err)
    try:
        row = conn.execute(
            "SELECT usd_cny_mid, hkd_cny_mid, jpy_cny_mid FROM exchange_rate ORDER BY date DESC LIMIT 1"
        ).fetchone()
        if not row or all(r is None for r in row):
            # 最新一行无任何中间价 → 节假日/周末 → 非交易日
            _trading_day_cache['value'] = False
        else:
            _trading_day_cache['value'] = True
    except Exception:
        # 查询失败不阻断：默认按交易日处理（保留原有行为）
        _trading_day_cache['value'] = True
    _trading_day_cache['time'] = now
    if not _trading_day_cache['value']:
        logger.info("[REALTIME] 今日非交易日（汇率中间价未公布），整体跳过实时估值计算")
    return _trading_day_cache['value']


# ── 报价日期守卫（2026-12-06 东哥拍板：QDII日本实时估值走「数据驱动」而非时间门禁）──
def _sina_field(raw, idx):
    """从新浪 raw 串按位取字段（去空白）；越界/异常返回 ''。"""
    try:
        parts = (raw or '').split(',')
        return parts[idx].strip() if len(parts) > idx else ''
    except Exception:
        return ''


# [2026-12-18 东哥定] 本轮预取的 hf_NK 快照 raw，避免循环内 _nk_quote_date 再次
#   get_sina_quotes(['hf_NK']) 撞 3s 全局节流锁（watchdog 实测事件循环卡 15.7s，栈落在此函数）。
#   dashboard_aggregator 在批量预取后注入；每轮覆盖，无快照时回退原取价（fail-open  correctness 不变）。
_NK_DATE_SNAP = {'raw': '', 'ts': 0.0}


def set_nk_quote_snap(raw):
    """由 dashboard_aggregator 批量预取后注入本轮 hf_NK raw（仅当前估值轮有效）。"""
    _NK_DATE_SNAP['raw'] = raw or ''
    _NK_DATE_SNAP['ts'] = time.time()


def _nk_quote_date():
    """NK(日经225期货) 的报价日期：新浪 hf_NK 第 12 位（YYYY-MM-DD）。取不到返回 ''。

    [2026-12-18] 优先读本轮预取注入的快照 raw；无快照才回退单独取价（保留独立调用兼容）。
    """
    try:
        # 快照仅当轮有效（TTL 120s > 一轮估值间隔）；过期则回退实时取价，
        # 避免 dashboard 停刷后别的路径拿到隔夜陈旧日期、误放行实时估值。
        raw = _NK_DATE_SNAP.get('raw') or ''
        age = time.time() - (_NK_DATE_SNAP.get('ts') or 0.0)
        if not raw or age > 120:
            from arbcore.utils.sina_cache import get_sina_quotes
            raw = (get_sina_quotes(['hf_NK']) or {}).get('hf_NK') or ''
        return _sina_field(raw, 12)
    except Exception:
        return ''


def _quote_newer_than_base(quote_date, base_date, code, tag):
    """报价日期必须**严格晚于**基准净值日，才允许算实时估值。

    为什么必须严格大于（2026-12-06 实证，513800）：
      周末/节假日报价停在上一交易日，恰好等于「最新有净值的那一天」⇒ 公式会把这一天的
      涨跌算两遍。活例：用 12-04 净值 1.7686 × (12-04 TOPIX ÷ 12-03 TOPIX) 把周五 −1.73%
      重复计入，1.7686 被算成 1.7449，实时溢价从 −0.20% 翻成 +1.15%。
      同一天的两条腿不能互为基准 —— 净值本身已经包含当日行情。
    取不到报价日期时同样不出值：无法证明是实时，宁缺毋假（前端显 '-'）。
    与 161226 沪银「休市不采信 AG0」同一纪律（见本文件 2430 行注释）。
    """
    qd, bd = str(quote_date or '')[:10], str(base_date or '')[:10]
    if not qd or not bd:
        logger.debug(f"[{code}] {tag} 报价日期/基准日缺失(q={qd or '-'}, b={bd or '-'})，不出实时估值")
        return False
    if qd <= bd:
        logger.debug(f"[{code}] {tag} 报价日 {qd} 未晚于基准净值日 {bd}（休市或同一交易日），不出实时估值")
        return False
    return True

# [AI-2026-07-09] 分类已简化为：数据库 category 值与主看板 TAB 名一一对应，无子分类映射。
# 传入的 category 直接作为 SQL 过滤值使用。

# ============================================================
# [V7.1] 内置东财SSE白银期货长连接阅读器
# 程序3独立直连东财推流，无需依赖程序1(5000端口)
# ============================================================
class SSEFuturesReader:
    """
    东财上期所白银期货(AGm)实时推流读取器。
    - 常驻后台线程，长连接到 https://81.futsseapi.eastmoney.com/sse/113_agm_qt
    - 自动重连，自动解析价格、结算价、VWAP
    - 程序3与程序1同时运行时，互不冲突（各自独立连接SSE推流，读同一组数据）
    """
    def __init__(self):
        self.ag0_price = 0.0
        self.ag0_settlement = 0.0
        self.ag0_vwap = 0.0
        # [AI-2026-11-30] SSE 真盘口：东财 113_agm_qt 原始流 mmpjg[0-4]=卖五→卖一、
        #   [5-9]=买一→买五；mrj/mrl=买一价/量。开盘实测 7/7 帧 mrj==mmpjg[5]。
        #   增量帧每帧都带 mmpjg/mmpl，故逐帧更新；断线保留最后值（与 ag0_price 同语义）。
        self.ag0_bid = 0.0
        self.ag0_ask = 0.0
        # [AI-2026-10-15] 豆粕 M0（大商所）属性：结构对齐 ag0。东财 SSE 仅订阅沪银(113_agm_qt)，
        # DCE 无对应 SSE 通道，故 m0_* 恒为 0；接入大商所 SSE 后此优先级自动生效，无需改 m0 块逻辑。
        self.m0_price = 0.0
        self.m0_settlement = 0.0
        self.m0_vwap = 0.0
        self.running = False
        self._thread = None

    def start(self):
        """启动后台SSE监听线程（幂等：已运行则跳过）"""
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._listen_loop, daemon=True, name="SSE-Silver")
        self._thread.start()
        logger.info("[SSE] 白银期货SSE后台线程已启动 (东财 113_agm_qt)")

    def stop(self):
        self.running = False

    def _is_trading_time(self) -> bool:
        """沪银交易时段：周一~周五 09:00-11:30, 13:30-15:00, 21:00-次日03:00; 周六 00:00-03:00"""
        import time as _t
        now = _t.localtime()
        h, m, wd = now.tm_hour, now.tm_min, now.tm_wday
        if 0 <= wd <= 4:
            if (h == 9 and m >= 0) or h == 10 or (h == 11 and m < 30): return True
            if (h == 13 and m >= 30) or h == 14 or (h == 15 and m == 0): return True
            if h >= 21 or h < 3: return True
        elif wd == 5 and h < 3: return True
        return False

    def _listen_loop(self):
        import requests
        from requests.adapters import HTTPAdapter
        import socket

        # [AI-2026-08-21] 强制 IPv4：域名 81.futsseapi.eastmoney.com 解析到 IPv6，
        # 本地 IPv6 路由半通导致 SSE 长连接建链后零数据(Read timeout)、ag0_price 恒为 0。
        # adapter 在每次请求期间临时覆盖 socket.getaddrinfo 使其只返回 IPv4 记录，
        # 保留域名 SNI 不变（避免 IP 直连的证书/SNI 问题），与 ARM 钉 hosts IPv4 思路一致。
        _orig_getaddrinfo = socket.getaddrinfo
        class _ForceIPv4Adapter(HTTPAdapter):
            def send(self, request, **kwargs):
                def _ipv4_only(*a, **kw):
                    return [r for r in _orig_getaddrinfo(*a, **kw) if r[0] == socket.AF_INET]
                socket.getaddrinfo = _ipv4_only
                try:
                    return super().send(request, **kwargs)
                finally:
                    socket.getaddrinfo = _orig_getaddrinfo

        _session = requests.Session()
        _session.mount("https://", _ForceIPv4Adapter())

        url = "https://81.futsseapi.eastmoney.com/sse/113_agm_qt"
        retry_delay = 2.0
        while self.running:
            if not self._is_trading_time():
                time.sleep(15)
                continue
            try:
                res = _session.get(url, stream=True, timeout=(5, 60),
                                   verify=False, proxies={"http": None, "https": None})
                if res.status_code == 200:
                    retry_delay = 2.0
                    for line in res.iter_lines():
                        if not self.running:
                            break
                        if line:
                            decoded = line.decode('utf-8', errors='replace')
                            if decoded.startswith('data:'):
                                try:
                                    d = json.loads(decoded[5:]).get('qt', {})
                                    if 'p' in d:
                                        self.ag0_price = float(d['p'])
                                    # [AI-2026-11-30] SSE 真盘口：mmpjg=[卖五..卖一, 买一..买五]（各5档，价降序）
                                    #   卖一=mmpjg[4]、买一=mmpjg[5]；实测 mrj 每帧==mmpjg[5] 可作交叉验证。
                                    #   增量帧每帧都带 mmpjg/mmpl，逐帧更新；无效值不覆盖。
                                    mm = d.get('mmpjg')
                                    if isinstance(mm, list) and len(mm) >= 10:
                                        try:
                                            bid1 = float(d.get('mrj') if d.get('mrj') not in (None, '-') else mm[5])
                                            ask1 = float(mm[4])
                                            if bid1 > 0 and ask1 > 0 and bid1 <= ask1:
                                                self.ag0_bid = bid1
                                                self.ag0_ask = ask1
                                        except (ValueError, TypeError) as e:
                                            silent_failures.note('services.fund.futures_quotes._listen_loop', e)
                                    if 'fzjsj' in d and d['fzjsj'] != '-':
                                        self.ag0_settlement = float(d['fzjsj'])
                                    elif 'rzjsj' in d and d['rzjsj'] != '-':
                                        self.ag0_settlement = float(d['rzjsj'])
                                    if 'cje' in d and 'vol' in d and d.get('vol', 0) > 0:
                                        self.ag0_vwap = d['cje'] / (d['vol'] * 15)
                                    elif 'av' in d and d['av'] != '-':
                                        self.ag0_vwap = float(d['av'])
                                except Exception as e:
                                    silent_failures.note('services.fund.futures_quotes._listen_loop', e)
                res.close()
            except Exception as e:
                logger.debug(f"[SSE] 白银长连接断开: {e}，{retry_delay:.0f}s后重连...")
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60.0)


# 全局单例 —— 在模块第一次被导入时创建，随后自动启动
_sse_reader = SSEFuturesReader()
_sse_reader.start()

# [AI-2026-07-02] AG0 期货盘口：东财 SSE 真盘口优先 + 新浪买卖盘口兜底
def _get_ag0_future_quote():
    """获取沪银 AG0 实时盘口数据。

    [AI-2026-11-30 东哥拍板] SSE 真盘口去新浪依赖：
      SSE 原始流已有真买一/卖一（mmpjg[5]/[4]），且为推送、比新浪 3s 轮询更实时。
      ⇒ 优先用 SSE 真盘口；仅当 SSE 未拿到盘口（如连接初期/断线）才用新浪 bid/ask 兜底。
      结算价/VWAP 仍允许新浪补齐（SSE 增量帧可能不带 fzjsj，vwap 由 cje/vol 算）。
    """
    quote = None
    sse_ok = False
    sse_has_price = _sse_reader.ag0_price > 0
    # 优先：东财 SSE 价格、结算价、真盘口
    if _sse_reader.ag0_price > 0:
        sse_ok = _sse_reader.ag0_bid > 0 and _sse_reader.ag0_ask > 0
        quote = {
            'price': _sse_reader.ag0_price,
            'bid': _sse_reader.ag0_bid if sse_ok else _sse_reader.ag0_price,
            'ask': _sse_reader.ag0_ask if sse_ok else _sse_reader.ag0_price,
            'settlement': _sse_reader.ag0_settlement,
            'vwap': _sse_reader.ag0_vwap,
            'source': '东财SSE'
        }
    # 兜底：新浪 nf_AG0 —— SSE 有真盘口时只补结算/VWAP，不再覆盖 bid/ask
    try:
        # [Plan C] 合并批量新浪：nf_AG0 走缓存（同时根治原 requests.get 未挂 IPv4 的挂死）
        from arbcore.utils.sina_cache import get_sina_quotes
        _raw_map = get_sina_quotes(['nf_AG0'])
        raw = _raw_map.get('nf_AG0')
        if raw:
            parts = raw.split(',')
            if len(parts) >= 11:
                sina_price = float(parts[8]) if parts[8] else 0.0
                sina_settle = float(parts[10]) if parts[10] else 0.0
                sina_bid = float(parts[6]) if len(parts) > 6 and parts[6] else 0.0
                sina_ask = float(parts[7]) if len(parts) > 7 and parts[7] else 0.0
                # [AI-2026-10-12] 补提取动态结算均价(VWAP)，与 _get_m0_future_quote 对称；
                # [AI-2026-10-15 FIX] parts[9] 恒为 0、parts[28] 漂移——改用稳健扫描提取
                sina_vwap = _extract_sina_vwap(parts)
                if not quote:
                    quote = {'price': sina_price, 'source': '新浪'}
                if not sse_ok:
                    # SSE 无真盘口（含完全断线）：新浪补 bid/ask
                    if sina_bid > 0:
                        quote['bid'] = sina_bid
                    if sina_ask > 0:
                        quote['ask'] = sina_ask
                # 结算价/VWAP 补齐（SSE 有值时保留 SSE，缺值才用新浪）
                if not quote.get('settlement') and sina_settle > 0:
                    quote['settlement'] = sina_settle
                if not quote.get('vwap') and sina_vwap > 0:
                    quote['vwap'] = sina_vwap
                if not sse_ok:
                    quote['source'] = '东财SSE+新浪' if sse_has_price else '新浪'
    except Exception as e:
        silent_failures.note('services.fund.futures_quotes._get_ag0_future_quote', e)
    return quote


# [AI-2026-10-11 东哥要求] 期货法基金「虚拟持仓」展示支持：
#   161226 白银→AG0(上期所)、159985 豆粕→M0(大商所)。这两只无 ETF 篮子（valuation_portfolio 为空），
#   但「持仓估值」面板应显示其驱动的期货合约（= 估值所用标的，占比 100%），而非"无持仓明细"。
_FUTURES_DISPLAY_NAMES = {'AG0': '沪银主连', 'M0': '豆粕主连'}


def _get_m0_future_quote():
    """获取大商所豆粕 M0 实时盘口（新浪 nf_M0；东财无 DCE 通道，不强行加 SSE）。
    字段与 _get_ag0_future_quote 对称：price=最新价、settlement=昨结算价、vwap=动态结算均价。"""
    quote = None
    try:
        from arbcore.utils.sina_cache import get_sina_quotes
        raw = get_sina_quotes(['nf_M0']).get('nf_M0')
        if raw:
            parts = raw.split(',')
            if len(parts) >= 11:
                quote = {
                    'price': float(parts[8]) if parts[8] else 0.0,
                    'bid': float(parts[6]) if len(parts) > 6 and parts[6] else 0.0,
                    'ask': float(parts[7]) if len(parts) > 7 and parts[7] else 0.0,
                    'settlement': float(parts[10]) if parts[10] else 0.0,
                    # [AI-2026-10-15 FIX] parts[9] 恒为 0、parts[28] 漂移——改用稳健扫描提取均价
                    'vwap': _extract_sina_vwap(parts),
                    'source': '新浪',
                }
    except Exception as e:
        silent_failures.note('services.fund.futures_quotes._get_m0_future_quote', e)
    return quote


def _extract_sina_vwap(parts, latest_idx=8, high_idx=3, low_idx=4):
    """[AI-2026-10-15 FIX] 从新浪 nf_ 行情逗号串稳健提取「动态结算均价(今均价)」。

    根因：新浪 nf_AG0/nf_M0 的均价位置随买卖盘档位填充数量漂移——
        parts[9] 恒为 0；均价有时落在 [27]、有时落在 [29]（档位字段数不定）。
        写死任一索引都会间歇性拿到 0 → 官方估值/当日VWAP 列恒空或闪烁。
    做法：不写死索引，改为在尾部价格区间扫描最接近 (最高+最低)/2 的浮点字段
        （均价≈当日典型均价，且在最新价 0.5~1.5 倍内，排除成交量等干扰字段）。
    """
    try:
        latest = float(parts[latest_idx]) if len(parts) > latest_idx else 0.0
        high = float(parts[high_idx]) if len(parts) > high_idx else 0.0
        low = float(parts[low_idx]) if len(parts) > low_idx else 0.0
    except (ValueError, IndexError):
        return 0.0
    if latest <= 0 or high <= 0 or low <= 0:
        return 0.0
    target = (high + low) / 2.0
    best, best_diff = 0.0, 1e18
    for v in parts[19:34]:
        try:
            f = float(v)
        except (ValueError, IndexError):
            continue
        if f <= 0:
            continue
        # 均价贴近 (high+low)/2，且在最新价 0.5~1.5 倍内
        if 0.5 * latest <= f <= 1.5 * latest:
            diff = abs(f - target)
            if diff < best_diff:
                best, best_diff = f, diff
    return best


def _futures_session_open(symbol: str) -> bool:
    """期货交易时段判定（AG0=上期所 / M0=大商所）。未知品种返回 False。"""
    try:
        from arbcore.utils.market_calendar import is_shfe_open, is_dce_open
        if symbol == 'AG0':
            return bool(is_shfe_open())
        if symbol == 'M0':
            return bool(is_dce_open())
    except Exception as e:
        silent_failures.note('services.fund.futures_quotes._futures_session_open', e)
    return False


def _in_day_session_window() -> bool:
    """[AI-2026-10-12 东哥要求] A股日盘时段窗口判定（含午休 11:30-13:30、小节休息 10:15-10:30）。
    交易日 9:00-15:00 之间，即使 is_shfe_open/is_dce_open 返回 False（休市间隙），
    新浪 nf_AG0/nf_M0 返回的仍是当日上一节的真实收盘/VWAP（非陈旧隔夜值）→
    不丢弃，让主看板显示上午数据。15:00 后/周末/节假日返回 False，走原有盘后官方收盘分支。"""
    _now = datetime.now()
    return _now.weekday() < 5 and (9, 0) <= (_now.hour, _now.minute) < (15, 0)


def _futures_row_stale(row_date, max_trading_days: int = 3) -> bool:
    """futures_daily 回退行是否过期：距今超过 max_trading_days 个 A 股交易日 → True（拒绝使用）。

    [AI-2026-11-21] 根因护栏：非交易日回退曾无上限，把 4+ 交易日前的旧行当最新
    （AG0 断供 11-17~11-20 时，11-16 行被除以实时昨结算 → +15% 荒谬涨幅）。
    现超过 3 个交易日子宁留空（与 health_monitor lag=1 告警互补：告警修数据，这里止血展示）。
    """
    try:
        row_d = datetime.strptime(str(row_date)[:10], '%Y-%m-%d').date()
    except Exception:
        return True
    today = datetime.now().date()
    if row_d >= today:
        return False
    n = 0
    d = row_d
    while d < today:
        d += timedelta(days=1)
        try:
            from arbcore.utils.market_calendar import is_trading_day as _td
            if _td('A_SHARE', d):
                n += 1
                if n > max_trading_days:
                    return True
        except Exception:
            # 日历不可用时退化为自然日：>10 自然日视作过期
            if (today - row_d).days > 10:
                return True
    return False


def _get_futures_official_price(conn, symbol: str, today: str, column: str = 'close_price'):
    """期货当日官方价：column='close_price' 官方收盘价 / 'settle_price' 当日结算价（白名单外返回 None）。
    当日无行且今日非交易日（周末/节假日）→ 回退最近一个已收盘交易日（最新一行 ≤ 今日），
    与主看板「实时成交价」休市口径一致；否则返回 None（绝不向更早日期回溯）。"""
    if column not in ('close_price', 'settle_price'):
        return None
    try:
        row = conn.execute(
            f"SELECT {column} FROM futures_daily WHERE symbol=? AND date=? AND {column}>0",
            (symbol, today)
        ).fetchone()
        if not row:
            from arbcore.utils.market_calendar import is_trading_day as _cal_td
            if not _cal_td('A_SHARE', datetime.now().date()):
                row = conn.execute(
                    f"SELECT {column}, date FROM futures_daily WHERE symbol=? AND date<=? AND {column}>0 "
                    "ORDER BY date DESC LIMIT 1", (symbol, today)
                ).fetchone()
                if row and _futures_row_stale(row[1]):
                    row = None  # 过期行拒绝顶替（宁缺毋假）
        return float(row[0]) if row and row[0] else None
    except Exception:
        return None

