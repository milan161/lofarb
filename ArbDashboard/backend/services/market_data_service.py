import os
import logging
import re
import time
import threading
from typing import List, Dict, Any, Optional
from arbcore.fetchers.realtime import RealtimeMarketManager
from arbcore.fetchers.historical import HistoricalDataManager
from arbcore.fetchers.ib_reader import IBReader
from arbcore.fetchers.futu_reader import FutuReader
from arbcore.fetchers.data_fetcher import DataFetcher
# [AI-2026-10-09] 删除 is_quote_window 时间门禁 import：行情展示改数据驱动（有真实盘口→显示，无推送/无数据→等待数据）

logger = logging.getLogger(__name__)

# [AI-2026-08-21] 强制 IPv4 adapter：hq.sinajs.cn 解析到 IPv6 半通，导致美股期货(hf_NK/ES/NQ/MGC…)
# 直连 DNS 失败(NameResolutionError)。adapter 在每次请求期间临时覆盖 socket.getaddrinfo 只返回
# IPv4 记录，保留域名 SNI 不变（避免 IP 直连证书/SNI 问题）。挂载于共享 session，一次根治所有
# 美股期货 sina 路径（与 fund_service.py SSE reader 同源思路）。
import requests
import socket
from requests.adapters import HTTPAdapter
from arbcore.utils.sina_throttle import throttle_sina_request as _throttle_sina_request_mds
from arbcore.utils import silent_failures

class _ForceIPv4Adapter(HTTPAdapter):
    def send(self, request, **kwargs):
        _orig_getaddrinfo = socket.getaddrinfo
        def _ipv4_only(*a, **kw):
            return [r for r in _orig_getaddrinfo(*a, **kw) if r[0] == socket.AF_INET]
        socket.getaddrinfo = _ipv4_only
        try:
            return super().send(request, **kwargs)
        finally:
            socket.getaddrinfo = _orig_getaddrinfo

# 美股 ETF 代码模式（纯字母，2-6个字符）
US_SYMBOL_PATTERN = re.compile(r'^[A-Z]{2,6}$')

# ══════════════════════════════════════════════════════════════════════════
# [2026-12-09 东哥定·最终版] 全局开关 `USE_FUTU_FOR_US_QUOTES` 已**删除**
#
# 它原是「美股一律走富途、IB 只用于下单」的总闸。当初立这个闸的事故链是：
#   12-09 10:01 平仓对冲挂 BUY LMT GLD 30 @343.08，真实卖一 343.90，
#   挂 6 分钟不成交，单腿裸空 30 股 GLD（≈$10,292）。根因：
#   ① IB 免费实时行情**只在 EARLY 段有效**（北京 09:00–10:00 冬令时），
#      10:00 之后进 DAY 段需付费订阅 —— 当时没买 ⇒ 订阅静默停推；
#   ② `ib_reader` 的"死订阅自愈"只判 `last_tick_time.get(sym) is None`，
#      即**只覆盖"从未收到 tick"**；收过 tick 之后再冻，永远发现不了；
#   ③ 本文件 IB 分支只判 `bid > 0 and bid != ask`，不看这个 tick 是几秒前的
#      ⇒ 把冻在 343.08 的价当"真实卖一"返回；
#   ④ SmartMonitor `_get_etf_price()` 拿 343.08 去挂"打对手价"的限价单。
#
# 现在这两个前提都消失了：
#   · 东哥 2026-12-09 19:07 已购 **NYSE Network B（ARCA）**，31 只标的实时可用；
#   · 根因③ 已修 —— 见下方 `IB_STALE_SEC` 陈旧闸门，冻价会被判为无报价。
#
# ⇒ 取价走 IB 还是富途，不再由全局布尔决定，**逐标的**由库表
#   `quote_permission.route` 决定（前端「主标的取源」单选，`source_routing.get_symbol_source`
#   查表）。要全走富途，前端把它们都点成富途即可，不用改代码、不用重启。
#
# 🔴 IB 仍然保留的能力（不要一并删掉）：place_us_order 下单、execDetails 成交回执、
#    commissionReport 佣金、持仓查询。
# ══════════════════════════════════════════════════════════════════════════

# IB 报价陈旧闸门（秒）。
#   `ib_reader.last_tick_time[sym]` 每收到一个 tick（bid/ask/last 任一）就打点，
#   本闸门判「这个 tick 是不是太老了」。超过阈值一律视为**无报价**，落富途兜底。
#   180s 的取法：RTH/扩展时段流动性好的标的每秒都有 tick，180s 已经是极端宽松；
#   而薄盘口标的（PSI / DBB 这类）tick 本来就稀，阈值再小会误杀真实盘口。
#   ⚠️ 宁可误判为陈旧（→ 走富途，富途自己有残档闸门）也不能把冻价当真实卖一。
IB_STALE_SEC = 180


class MarketDataService:
    # [V10.1] 熔断器：连续失败 N 次后自动 disabled
    CIRCUIT_BREAKER_THRESHOLD = 2

    def __init__(self, db_manager):
        self.db = db_manager
        # 初始化管理器
        self.realtime_manager = RealtimeMarketManager(db_manager=db_manager)
        self.historical_manager = HistoricalDataManager(db_manager=db_manager)
        
        # [FIX] 初始化 IB Reader（用于美股ETF实时行情）
        self.ib_reader = None
        # [AI-2026-08-02] 看板模式不连 IB（美股走 OpenD 内网），直接置 None 省资源且明确无 IB 源
        if os.environ.get('ARB_DASHBOARD_MODE', '0') == '1':
            logger.info("[DASHBOARD_MODE] IB Reader 已禁用（看板美股走 OpenD）")
        else:
            try:
                # [V10.0] IBReader 启动时不自动连接，用户点击页面"IB"按钮才重连
                # [2026-11-18 东哥明确授权，红线文件唯一例外] 允许用环境变量 LOFT_IB_CLIENT_ID 固定 client_id。
                #   事故背景：8001(下单侧) 与 8000(行情侧) 各自随机取 1000–9999 的 client_id
                #   （ib_reader.py:111），2026-11-18 出现「Gateway 面板 API Client=2 已连接，但 8001 自认未连接」
                #   —— 8001 的旧 socket 被网关卡住成僵尸，占住它自己的 client_id，之后每次重连都按
                #   「同一 ID 重复连接」(Error 326) 被拒，重试 3 次全失败且错误被 connect_to_ib 吞掉。
                #   修法：让需要稳定的进程显式固定 id，且【刻意取在随机区间 1000–9999 之外】永不相撞：
                #     LOFTrader(8001 下单侧) 设 LOFT_IB_CLIENT_ID=1；LOFarb(8000 行情侧) 建议设 =2。
                #   不设该变量则完全维持原行为（随机 1000–9999），向后兼容、不影响 ARM/看板等其它部署。
                _ib_cid = os.environ.get('LOFT_IB_CLIENT_ID', '').strip()
                self.ib_reader = IBReader(
                    client_id=(int(_ib_cid) if _ib_cid.isdigit() else None),
                    db_manager=db_manager,
                )
                logger.info("IB Reader 已初始化（client_id=%s，待用户手动连接）",
                            getattr(self.ib_reader, 'client_id', '?'))
            except Exception as e:
                logger.warning(f"IB Reader 初始化失败: {e}")
                self.ib_reader = None
        
        # [NEW] 初始化富途 Reader（IB 的备用数据源）
        self.futu_reader = None
        try:
            # [V10.0] FutuReader 启动时不自动连接，用户点击页面"富途"按钮才重连
            # [AI-2026-08-02] 云端看板模式：富途 OpenD 地址经 FUTU_HOST 环境变量覆盖（默认本地 127.0.0.1，ARM 设 10.0.0.83 走内网）
            futu_host = os.environ.get('FUTU_HOST', '127.0.0.1')
            self.futu_reader = FutuReader(host=futu_host)
            logger.info("富途 Reader 已初始化，待用户手动连接")
            # [AI-2026-09-22] 注入订阅白名单（DB 权威篮子 ∪ IB 核心池），从源头收口正股额度。
            # 白名单为空时不注入（FutuReader 内部按"不限制"处理），避免 DB 异常时把订阅全禁掉。
            _allow = self._get_futu_symbols()
            if _allow:
                self.futu_reader.set_subscription_allowlist(_allow)
        except Exception as e:
            logger.warning(f"富途 Reader 初始化失败: {e}")
            self.futu_reader = None

        # [白银] 初始化 DataFetcher（新浪数据源）
        self.data_fetcher = DataFetcher()

        # [AI-2026-08-21] 美股期货 sina 专用共享 session（强制 IPv4，根治 hq.sinajs.cn IPv6 半通 DNS 失败）
        self._sina_session = requests.Session()
        self._sina_session.mount("http://", _ForceIPv4Adapter())
        self._sina_session.mount("https://", _ForceIPv4Adapter())
        
        # [V10.1] 富途备用源日志去重：每 symbol 每 300 秒最多记一次 warning
        self._futu_warn_cooldown: Dict[str, float] = {}

        # [2026-12-07 东哥拍板] 富途按需自动重连兜底：IB 拿不到价 + 富途 disabled 时，
        # 后台自动重连富途一次（不阻塞取价链）。节流 30s，避免每 3s 一轮取价狂重连。
        # 本地模式仍保留"手动点按钮"语义（启动不主动握手）；这里只在真正需要美股价、
        # 且 IB 已确认拿不到时按需触发，等价于"代码替东哥点富途按钮"。
        self._futu_autoreconnect_ts: float = 0.0
        self.FUTU_AUTORECONNECT_COOLDOWN = 30.0

        # [V10.1] 熔断器状态：{source_key: consecutive_failures}
        self._source_failures: Dict[str, int] = {}
        # [V10.1] 熔断器冷却：{source_key: tripped_at_timestamp}
        self._source_tripped: Dict[str, float] = {}

        # [2026-12-15 东哥定] 取价故障分类告警 + route=IB 禁富途兜底：
        #   集合登记"当前取不到价的标的"，只有该源**全部**失败标的都恢复后才 clear，
        #   避免 30 只标的交叉调用时"一只成功就误清整条告警"。
        self._ib_fail_symbols: Dict[str, float] = {}     # symbol -> 首次失败时间戳
        self._futu_fail_symbols: Dict[str, float] = {}
        self._quote_fail_lock = threading.Lock()

        # [2026-12-15 东哥定] 已知无行情源标的（quote_permission.state='no'）不报取价故障。
        # 这批标的（COMT/QQQ/NASDAQ 独家等）库表已明确标注"IB API 无权限、不追"，取不到价是
        # 设计内预期（主看板已显示"无取价源"），再刷"富途取价故障"告警是噪音。
        # 只影响告警登记，不碰取价/订阅白名单。300s TTL 缓存，配置可在前端改后自动生效。
        self._known_no_source: frozenset = frozenset()
        self._known_no_source_ts: float = 0.0
        self.KNOWN_NO_SOURCE_TTL = 300.0

        # [2026-12-15 东哥定·方案A] 展示进程富途兜底开关 —— 默认【关闭】。
        #   背景：IB 每天北京时间 13:15 左右因服务器自动重启导致数据场短线（ticket 已申请换 location），
        #   这段窗口 route=IB 的 ETF 全部取不到价 → 主看板"无取价源"一片空，A股盘中看不到溢价率。
        # ✅ 展示进程（8000 LOFarb）在 main.py 显式置 True：IB 无价时用富途价兜底【仅显示】，
        #    并在返回里标注 source='富途兜底' + fallback=True，前端可区分来源。
        # 🔴 下单进程（8001 LOFTrader）【不置此标志，保持 False】：route=IB 标的 IB 无价 ⇒ None
        #    ⇒ fail-closed 不下单。下单链 one line 未动，富途价绝不渗入下单决策。
        # 两进程各自 new 一个 MarketDataService（不同 OS 进程，实例内存不共享），故此标志物理隔离。
        self.display_futu_fallback = False

        # [2026-12-06 东哥拍板] 标的开市判定缓存 {(日期, 符号): bool}，跨日自动失效（TTL=当日）。
        #   52 只基金 × 每轮取价都查一次交易所日历代价不低（exchange_calendars 首次加载很重），
        #   按天缓存后一天只算一次；超 1024 条整体清空即可，无需定时器。
        self._mkt_open_cache: Dict[Any, bool] = {}

        # [AI-2026-08-03] 云端看板模式（ARM 无人值守）：富途必须自动连接且断线自愈。
        # 原实现只在启动时 reconnect 一次，OpenD 若晚起/重启/掉线就永久 disabled，无人可点按钮 → 看板实时源全废。
        # 改为常驻守护线程：巡检 disabled/connected，掉线即重连（重连前顺带清富途熔断），失败指数退避。
        # 必须放在熔断器状态字典初始化之后（守护线程会调用 _circuit_reset）。
        # [2026-12-20 东哥拍板] 启动门禁 /startup 已取代"手点侧栏按钮"：
        #   门禁负责要求 IB Gateway / 富途 OpenD 必须先起来；本守护只负责"程序自动连上 +
        #   断线自愈"。因此本地模式（含 Ctrl+C 后直接跑 runback.py 的场景）也常驻这两个守护，
        #   不再要求手点 5173 侧栏按钮。每次重连前先探客户端端口，没起就 5s 后再探，
        #   避免客户端未启动时反复跑 reconnect()（内部 3 次试连 + sleep）刷屏。
        _is_cloud_mode = os.environ.get('ARB_DASHBOARD_MODE', '0') == '1'
        # 🔴 2026-12-20 实测纠正：8001/LOFTrader 通过 sys.path 复用本文件，它的 IBReader 是
        #   **下单侧**（clientId=1，受 trading_session_gate 09:15-15:05 约束）。若这里也开
        #   行情守护，收盘/周末会与 8001 的 auto_connect_loop「主动断开」打架 → 每秒重连刷屏。
        #   start.bat / runback.bat 都设 LOFT_ENABLE_TRADING_SERVICE=1，用它区分 8001；
        #   8000 不设该变量，仍照常本地自动连接行情源。
        _is_trader_process = os.environ.get('LOFT_ENABLE_TRADING_SERVICE', '0') == '1'
        if self.futu_reader is not None:
            threading.Thread(target=self._futu_autoconnect_loop, daemon=True,
                             name='futu-autoconnect').start()
            logger.info("富途 OpenD 自动连接守护线程已启动（本地/云端，断线自愈）")
        if self.ib_reader is not None and not _is_trader_process:
            threading.Thread(target=self._ib_autoconnect_loop, daemon=True,
                             name='ib-autoconnect').start()
            logger.info("IB Gateway 自动连接守护线程已启动（本地/云端行情侧，断线自愈）")

        # [2026-11-30 东哥拍板] GIFT Nifty 延迟流采集守护（仅本机，独立 clientId=92）：
        #   🔴 绝不在主看板 clientId=2 的连接上设 type3——会把 XOP/GLD/USO 夜盘免费实时盘口全降级。
        #   独立连接每 5 分钟抓一次 NIFTYZ26，写 gift_nifty_quotes(source='ib_delayed_rt3')，
        #   印度基金 HRV 读这张表。本机不开程序就不采（HRV 本来也只在套利时看）。
        if not _is_cloud_mode and os.environ.get('LOF_GIFT_COLLECTOR', '1') != '0':
            try:
                from arbcore.fetchers.ib_gift_collector import start_gift_collector
                if start_gift_collector(getattr(db_manager, 'db_path', None)):
                    logger.info("GIFT Nifty 延迟流采集守护已启动（独立 clientId=92、type3、每5分钟写表）")
            except Exception as e:
                logger.warning("GIFT Nifty 采集守护启动失败（印度 HRV 将无报价）: %s", e)
        
        # 启动实时引擎（A股数据源）
        # [V4.2] 移至 lifespan 异步启动，避免与 TradingService 冲突
        # self.realtime_manager.start()

    # ── [AI-2026-08-03] 富途 OpenD 自动连接守护（仅 ARB_DASHBOARD_MODE=1 无头看板启用）──
    FUTU_AUTOCONNECT_OK_INTERVAL = 60    # 连接健康时的巡检间隔（秒）
    FUTU_AUTOCONNECT_MIN_BACKOFF = 30    # 重连失败首次退避（秒）
    FUTU_AUTOCONNECT_MAX_BACKOFF = 300   # 重连失败最大退避（秒）

    def _get_futu_symbols(self) -> List[str]:
        """收集富途需要订阅的美股/港股代码 = DB 权威篮子 ∪ IB 核心池（订阅白名单唯一来源）。

        [AI-2026-09-22] 两处修复，本函数同时升级为「订阅白名单」构建器：
          1) 原 SQL 写 `SELECT DISTINCT symbol FROM fund_basket_weights`，而表内真实列名为
             `underlying_symbol` → 抛异常被 `except Exception: return []` 吞掉 → 恒返回空。
             静默失效客观上起了"止血"作用（正好挡住超额订阅），但并非设计意图；
             现在改回真实列名，并把 except 改为告警，不再静默。
          2) 篮子取「每只基金自身最新日期」，不吃历史调仓标的（全表 DISTINCT 含已调出成分，
             会把订阅清单撑大）。

        调用方必须在注入前清楚：本结果会作为**订阅白名单**下发给 FutuReader，
        未列入者一律不订阅（含 QUOTE 与 ORDER_BOOK，1 标的 = 2 额度）。
        """
        try:
            syms: List[str] = []
            # [AI-2026-09-22] 取连接必须用 DatabaseManager._get_conn()：该类**没有** get_connection()，
            # 旧写法 `self.db.get_connection() if hasattr(...) else None` 会静默拿到 None → 本方法恒返回
            # 空清单（白名单永远注入不上、DASHBOARD_MODE 播种拿到 0 个标的），是比列名写错更隐蔽的坑。
            # 与 config_service 等处的取连接方式对齐。
            _con = self.db._get_conn()
            try:
                # [2026-12-09 东哥定] IB 核心池来源从 YAML `ib_core_symbols` 改为库表
                # `quote_permission.route='IB'`（前端「主标的取源」单选写这一列）。
                # ⚠️ 这批标的**必须**留在富途订阅白名单里：IB 拿不到价时要落富途兜底，
                #    兜底走的是 futu_reader.get_prices()，没订阅就兜不住。
                from arbcore.config.source_routing import get_ib_route_symbols
                syms += list(get_ib_route_symbols())

                # 每只基金自身最新日期的篮子成分（DB 唯一权威口径，不读 yaml/json 旧篮子）
                # [AI-2026-09-22] 排除 unified_fund_list.paused=1 的基金 —— 这些基金不订阅任何标的，
                # 额度即让出（额度 = 标的数 × 2：get_prices 对每个标的兼订 QUOTE + ORDER_BOOK）。
                _bw = _con.execute(
                    "SELECT DISTINCT b.underlying_symbol FROM fund_basket_weights b "
                    "WHERE b.date = (SELECT MAX(date) FROM fund_basket_weights WHERE fund_code = b.fund_code) "
                    "AND NOT EXISTS (SELECT 1 FROM unified_fund_list u "
                    "WHERE u.fund_code = b.fund_code AND COALESCE(u.paused, 0) = 1)"
                ).fetchall()
                syms += [r[0] for r in _bw if r[0]]
            finally:
                _con.close()
            return sorted(set(syms))
        except Exception as e:
            # [AI-2026-09-22] 由 warning 升为 error + 堆栈：本方法的静默失效（连接取不到 / SQL 列名错）
            # 曾让订阅白名单长期为空且无人察觉，必须让它在日志里显形。
            logger.error(f"[富途] 收集订阅标的失败（本次不注入白名单，保持旧行为）: {e}", exc_info=True)
            return []

    def _seed_futu_prices(self):
        """连上 OpenD 后主动播种订阅+取盘口（本地模式也跑，不再依赖双源轮询/云端模式分支）"""
        try:
            reader = self.futu_reader
            if reader is None or getattr(reader, 'disabled', True) or not getattr(reader, 'connected', False):
                return
            syms = self._get_futu_symbols()
            if syms:
                reader.get_prices(syms)
        except Exception as e:
            logger.warning(f"[富途] 自动播种订阅失败: {e}")

    # [2026-12-20] 本地模式自动连接前的客户端探活：只探端口，不起连接、不写数据。
    QUOTE_CLIENT_PROBE_INTERVAL = 5  # 客户端没起来时的重探间隔（秒）

    @staticmethod
    def _quote_client_alive(source: str) -> bool:
        """IB Gateway / 富途 OpenD 的进程端口是否在听（0.3s 超时）。

        与 /startup 门禁同一判据（IB 4001 / 富途 11111），但这里不缓存：
        守护线程 5s 一次，探到客户端起来即可立刻重连。
        """
        if source == "IB":
            try:
                from services import ib_mcl_quote as _mcl
                host = getattr(_mcl, "HOST", "127.0.0.1")
                port = int(getattr(_mcl, "PORT", 4001))
            except Exception:
                host, port = "127.0.0.1", 4001
        else:
            host = os.environ.get("FUTU_HOST", "127.0.0.1")
            port = int(os.environ.get("FUTU_PORT", "11111"))
        try:
            with socket.create_connection((host, port), timeout=0.3):
                return True
        except Exception:
            return False

    def _futu_autoconnect_loop(self):
        """常驻守护：保证无人值守环境下富途 OpenD 始终在线且有盘口。

        触发重连的两种情况：
          1) 启动时 OpenD 尚未就绪（reconnect 失败被置 disabled）
          2) 运行中 OpenD 重启/网络抖动（get_prices 异常把 connected 置 False 或 disabled 置 True）
        重连前必须先清富途熔断，否则连上了也会被 _circuit_is_tripped 挡住取不到价。
        连上后主动播种 get_prices（订阅+取盘口），否则 connected=True 但 prices 空 → 按钮"无数据"灰。
        """
        backoff = self.FUTU_AUTOCONNECT_MIN_BACKOFF
        while True:
            try:
                reader = self.futu_reader
                if reader is None:
                    time.sleep(self.FUTU_AUTOCONNECT_OK_INTERVAL)
                    continue

                connected = (not getattr(reader, 'disabled', True)) and getattr(reader, 'connected', False)
                if connected:
                    # 已连：价格空则补种（主看板不跑双源轮询，必须这里主动取），每周期一次不刷屏
                    if not getattr(reader, 'prices', {}):
                        self._seed_futu_prices()
                    # [AI-2026-09-22] 白名单按自然日刷新一次（篮子日更；进程常驻数周时
                    # 避免一直用启动那天的陈旧清单导致新成分永远订不上）
                    _today = time.strftime('%Y-%m-%d')
                    if getattr(self, '_futu_allowlist_date', None) != _today:
                        self._futu_allowlist_date = _today
                        _syms = self._get_futu_symbols()
                        if _syms:
                            reader.set_subscription_allowlist(_syms)
                    backoff = self.FUTU_AUTOCONNECT_MIN_BACKOFF
                    time.sleep(self.FUTU_AUTOCONNECT_OK_INTERVAL)
                    continue

                # [2026-12-20] 客户端没起来就只探端口，不跑 reconnect（3 试连 + sleep）刷屏
                if not self._quote_client_alive("富途"):
                    time.sleep(self.QUOTE_CLIENT_PROBE_INTERVAL)
                    continue
                self._circuit_reset('富途')
                ok, msg = reader.reconnect()
                if ok:
                    self._seed_futu_prices()
                    backoff = self.FUTU_AUTOCONNECT_MIN_BACKOFF
                    logger.info(f"[DASHBOARD_MODE] 富途 OpenD 自动连接成功: {msg}")
                    time.sleep(self.FUTU_AUTOCONNECT_OK_INTERVAL)
                else:
                    logger.warning(f"[DASHBOARD_MODE] 富途 OpenD 自动连接失败: {msg}；{backoff}s 后重试")
                    time.sleep(backoff)
                    backoff = min(backoff * 2, self.FUTU_AUTOCONNECT_MAX_BACKOFF)
            except Exception as e:
                logger.warning(f"[DASHBOARD_MODE] 富途自动连接守护异常: {e}")
                time.sleep(self.FUTU_AUTOCONNECT_MAX_BACKOFF)

    # ── [2026-12-07 东哥拍板] 富途按需自动重连（本地模式：IB 无价时代码替东哥点"富途"按钮）──
    def _maybe_autoreconnect_futu(self, symbol: str):
        """IB 拿不到价、富途又 disabled（没点按钮/掉线）时，后台自动重连富途一次。

        设计约束（务必遵守）：
          - 后台线程执行，不阻塞取价链（reconnect 同步最长 ~17s）；
          - 30s 节流：取价每 3s 一轮，不能每轮都触发重连；
          - 只在富途 disabled 或未连时触发，已连但不推价不重连（避免误伤正常连接）；
          - 重连成功后主动 _seed_futu_prices() 播种订阅，否则连上但 prices 空、按钮灰；
          - 保留本地"启动不主动握手"语义：只有真的有美股取价需求且 IB 无价才触发。
          - OpenD 没起时 reconnect 会失败 → 记 warning（30s 节流不刷屏），不影响其他源。
        """
        reader = self.futu_reader
        if reader is None:
            return
        # 已连接则不需要重连（可能只是暂时没推送，交给熔断/懒重连处理）
        if not getattr(reader, 'disabled', False) and getattr(reader, 'connected', False):
            return
        now = time.time()
        if now - self._futu_autoreconnect_ts < self.FUTU_AUTORECONNECT_COOLDOWN:
            return
        self._futu_autoreconnect_ts = now

        def _do():
            try:
                self._circuit_reset('富途')
                ok, msg = reader.reconnect()
                if ok:
                    self._seed_futu_prices()
                    system_status_msg = f"富途自动重连成功({symbol}触发): {msg}"
                    logger.info(system_status_msg)
                    try:
                        from arbcore.services import system_status as _ss
                        _ss.add_milestone("SUCCESS", system_status_msg)
                    except Exception:
                        pass
                else:
                    logger.warning(f"富途自动重连失败({symbol}触发): {msg}")
            except Exception as e:
                logger.warning(f"富途自动重连异常({symbol}触发): {e}")

        threading.Thread(target=_do, daemon=True, name='futu-demand-reconnect').start()

    # ── [AI-2026-08-20] IB Gateway 自动连接守护（本地/云端均启用，与富途守护同源）──
    def _ib_autoconnect_loop(self):
        """常驻守护：客户端(IB Gateway)开着时启动即连、断线自愈。

        触发重连：
          1) 启动时 IB Gateway 尚未就绪（main.py:495 那次 reconnect 失败）
          2) 运行中 IB Gateway 重启/网络抖动（connected 被置 False 或 disabled 置 True）
        重连前先清 IB 熔断，否则连上了也被 _circuit_is_tripped 挡住取不到价。
        """
        backoff = self.FUTU_AUTOCONNECT_MIN_BACKOFF
        while True:
            try:
                reader = self.ib_reader
                if reader is None:
                    time.sleep(self.FUTU_AUTOCONNECT_OK_INTERVAL)
                    continue

                healthy = getattr(reader, 'connected', False) and not getattr(reader, 'disabled', True)
                if healthy:
                    backoff = self.FUTU_AUTOCONNECT_MIN_BACKOFF
                    time.sleep(self.FUTU_AUTOCONNECT_OK_INTERVAL)
                    continue

                # [2026-12-20] Gateway 没起来时只探端口，不跑 reconnect 刷屏
                if not self._quote_client_alive("IB"):
                    time.sleep(self.QUOTE_CLIENT_PROBE_INTERVAL)
                    continue
                self._circuit_reset('IB')
                ok, msg = reader.reconnect()
                if ok:
                    backoff = self.FUTU_AUTOCONNECT_MIN_BACKOFF
                    logger.info(f"IB Gateway 自动连接成功: {msg}")
                    time.sleep(self.FUTU_AUTOCONNECT_OK_INTERVAL)
                else:
                    logger.warning(f"IB Gateway 自动连接失败: {msg}；{backoff}s 后重试")
                    time.sleep(backoff)
                    backoff = min(backoff * 2, self.FUTU_AUTOCONNECT_MAX_BACKOFF)
            except Exception as e:
                logger.warning(f"IB Gateway 自动连接守护异常: {e}")
                time.sleep(self.FUTU_AUTOCONNECT_MAX_BACKOFF)

    # ── 熔断器方法 ──
    # [AI-2026-08-03] 熔断半开：原实现一旦 tripped 就 return None 永不再试，
    # 也就永远等不到 _circuit_record_success 复位 → 无人值守环境等同永久失明。
    # 超过冷却时长后自动放行一次（半开），成功则由 _circuit_record_success 彻底恢复。
    CIRCUIT_HALF_OPEN_SEC = 180

    def _circuit_is_tripped(self, source_key: str) -> bool:
        """检查数据源是否被熔断（超过冷却时长自动半开重试）

        [2026-12-07 东哥拍板] 富途不再熔断：它是 IB 无价时唯一的兜底源，
        连续失败 2 次就禁用会把兜底整段掐断（11:11 触发过一次，紧接着又恢复，
        禁用↔恢复抖动反而制造取价空窗）。失败已由 _futu_warn_cooldown(300s) 去重，
        禁用判断（futu_reader.disabled，本地手动连接语义）仍然保留，与熔断无关。
        IB 熔断不受影响。
        """
        if source_key == '富途':
            return False
        tripped_at = self._source_tripped.get(source_key)
        if tripped_at is None:
            return False
        if time.time() - tripped_at >= self.CIRCUIT_HALF_OPEN_SEC:
            self._source_failures.pop(source_key, None)
            self._source_tripped.pop(source_key, None)
            logger.info(f"🟡 [半开] {source_key} 熔断冷却 {self.CIRCUIT_HALF_OPEN_SEC}s 到期，放行重试")
            return False
        return True

    def _circuit_record_failure(self, source_key: str):
        """记录一次失败，达到阈值则熔断（富途除外，见 12-07 东哥拍板）"""
        if source_key == '富途':
            return  # 富途不熔断：兜底源禁用↔恢复抖动会制造取价空窗
        self._source_failures[source_key] = self._source_failures.get(source_key, 0) + 1
        if self._source_failures[source_key] >= self.CIRCUIT_BREAKER_THRESHOLD:
            self._source_tripped[source_key] = time.time()
            logger.warning(f"🔴 [熔断] {source_key} 连续失败 {self._source_failures[source_key]} 次，已自动禁用")

    def _circuit_record_success(self, source_key: str):
        """记录一次成功，重置失败计数"""
        self._source_failures.pop(source_key, None)
        # 如果之前被熔断，现在恢复
        if source_key in self._source_tripped:
            del self._source_tripped[source_key]
            logger.info(f"🟢 [恢复] {source_key} 已恢复正常")

    def _circuit_reset(self, source_key: str):
        """手动重置熔断器（用户点击重连按钮时调用）"""
        self._source_failures.pop(source_key, None)
        self._source_tripped.pop(source_key, None)
        logger.info(f"🔄 [重置] {source_key} 熔断器已重置")

    def get_circuit_status(self) -> Dict[str, Any]:
        """获取所有数据源的熔断状态"""
        return {
            'threshold': self.CIRCUIT_BREAKER_THRESHOLD,
            'failures': dict(self._source_failures),
            'tripped': {k: v for k, v in self._source_tripped.items()},
        }

    # ── [2026-12-15 东哥定] 取价故障分类告警（ib_quote_fail / futu_quote_fail）──
    # 语义：
    #   route=IB 的标的取不到 IB 价 ⇒ 'ib_quote_fail' (error)，**不再走富途兜底**
    #     （东哥：担心 IB 故障时富途价误导下单判断——IB 才是真实下单通道，没价就明说没价）。
    #   route=FUTU 的标的（QQQ 系/混装）没价 ⇒ 'futu_quote_fail' (warning)，富途本就是它们的主源。
    # 集合管理：一只标的成功取价只清它自己；全部恢复才 clear 整条告警，避免多标的互相误清。
    def _is_known_no_source(self, symbol: str) -> bool:
        """该标的库表已标注"无行情源"(state='no')？是则取不到价属预期，不报故障告警。

        数据源：quote_permission.state='no'（现有 23 只，COMT/QQQ/NASDAQ 独家等）。
        只读 state 列，不改取价/订阅白名单。缓存 300s，配置变更后自动刷新。
        """
        now = time.time()
        if now - self._known_no_source_ts > self.KNOWN_NO_SOURCE_TTL:
            try:
                _con = self.db._get_conn()
                try:
                    rows = _con.execute(
                        "SELECT UPPER(symbol) FROM quote_permission WHERE state='no'"
                    ).fetchall()
                    self._known_no_source = frozenset(str(r[0]).upper() for r in rows)
                finally:
                    try:
                        _con.close()
                    except Exception:
                        pass
            except Exception as e:
                silent_failures.note('services.market_data_service.known_no_source', e)
                # 读失败时保持上一版缓存（首次则为空集 ⇒ 退化为原行为，不影响正确性）
            self._known_no_source_ts = now
        return str(symbol or '').strip().upper() in self._known_no_source

    def _note_quote_fail(self, source: str, symbol: str, reason: str = "") -> None:
        """登记一条取价故障（同 code 覆盖式写，TTL 30 分钟）。

        [2026-12-15 东哥定] 已知无源标的（state='no'）跳过：主看板已显示"无取价源"，
        状态栏再刷一条故障告警是重复噪音。取价/订阅逻辑完全不动。
        """
        if self._is_known_no_source(symbol):
            return
        bucket = self._ib_fail_symbols if source == 'IB' else self._futu_fail_symbols
        code = 'ib_quote_fail' if source == 'IB' else 'futu_quote_fail'
        with self._quote_fail_lock:
            bucket.setdefault(symbol, time.time())
            failed = sorted(bucket.keys())
        try:
            from services import degrade_notice as _dn
            if source == 'IB':
                _dn.note(
                    code,
                    text=f"IB 取价故障：{len(failed)} 只走 IB 的美股 ETF 拿不到实时价（已停用富途兜底，"
                         f"避免误导 IB 下单）。相关基金实时估值会为空，不是程序坏了。",
                    short=f"IB 取价故障 {len(failed)} 只",
                    detail=f"标的: {', '.join(failed)}；最近 {symbol}: {reason}",
                    level='error', ttl=1800.0,
                )
            else:
                _dn.note(
                    code,
                    text=f"富途取价故障：{len(failed)} 只走富途的美股 ETF（QQQ 系等）拿不到实时价，"
                         f"相关基金实时估值会为空。请检查富途 OpenD 连接与订阅。",
                    short=f"富途取价故障 {len(failed)} 只",
                    detail=f"标的: {', '.join(failed)}；最近 {symbol}: {reason}",
                    level='warning', ttl=1800.0,
                )
        except Exception as e:
            silent_failures.note('services.market_data_service.note_quote_fail', e)

    def _clear_quote_fail(self, source: str, symbol: str) -> None:
        """某标的恢复取价：从失败集合移除；全部恢复才 clear 整条告警。"""
        bucket = self._ib_fail_symbols if source == 'IB' else self._futu_fail_symbols
        code = 'ib_quote_fail' if source == 'IB' else 'futu_quote_fail'
        with self._quote_fail_lock:
            bucket.pop(symbol, None)
            still_failed = len(bucket)
        if still_failed == 0:
            try:
                from services import degrade_notice as _dn
                _dn.clear(code)
            except Exception as e:
                silent_failures.note('services.market_data_service.clear_quote_fail', e)

    # ── [2026-12-06 东哥拍板] 标的开市判断 + 日历按天缓存（替代原 A 股日期级总闸）──
    # CME Globex 近 24h 品种：只有「北京时间周六 06:00 之后 ~ 周一 07:00 之前」无盘，
    # 另每日 06:00-07:00 北京（ET 17:00-18:00）为结算维护。冬令时换算，夏令时整体早 1 小时。
    _FUTURES_23H = frozenset({'MGC', 'MCL', 'MES', 'MNQ', 'GC', 'CL', 'SI', 'HG', 'ES', 'NQ', 'NK'})
    # 新浪合成指数符号 → 交易所（symbol_to_exchange 不认下划线形式，会误判成"无法识别"）
    _ZNB_EX = {'znb_dax': 'XSWX', 'znb_cac': 'XSWX', 'znb_nky': 'JPX', 'znb_topix': 'JPX'}

    @staticmethod
    def _norm_symbol(symbol: str) -> str:
        """与 get_realtime_quote 主体同一套归一化（^前缀 / 地区后缀 / SH-SZ 前缀），供缓存与判市用。"""
        s = (symbol or '').strip().upper().lstrip('^')
        for suffix in ('-EU', '-JP', '-HK'):
            if s.endswith(suffix):
                s = s[:-len(suffix)]
                break
        if len(s) > 2 and s[:2] in ('SH', 'SZ') and s[2:].isdigit():
            s = s[2:]
        return s

    def market_open(self, symbol: str) -> bool:
        """公开入口：该标的所属市场「今天」是否开市（供展示层解释空白原因）。"""
        return self._target_market_open(self._norm_symbol(symbol))

    def _target_market_open(self, symbol: str) -> bool:
        """日历结果按 (日期, 符号) 缓存，跨日自动失效（TTL = 当日 24:00，无需定时清理）。"""
        import datetime as _dt
        today = _dt.date.today()
        key = (today.isoformat(), symbol)
        hit = self._mkt_open_cache.get(key)
        if hit is not None:
            return hit
        val = self._calc_market_open(symbol, today)
        if len(self._mkt_open_cache) > 1024:
            self._mkt_open_cache.clear()
        self._mkt_open_cache[key] = val
        return val

    def _calc_market_open(self, symbol: str, today) -> bool:
        import datetime as _dt
        # ① 期货（Globex 近 24h）：周日整天无盘；周六 06:00 后无盘；每日 06:00-07:00 维护
        if symbol in self._FUTURES_23H:
            wd, hm = today.weekday(), _dt.datetime.now().hour * 60 + _dt.datetime.now().minute
            if wd == 6:
                return False
            if wd == 5:
                return hm < 6 * 60
            return not (6 * 60 <= hm < 7 * 60)
        # ② 其余按交易所日历
        try:
            from arbcore.utils.market_calendar import symbol_to_exchange, is_trading_day
            ex = self._ZNB_EX.get(symbol.lower())
            if not ex:
                # symbol_to_exchange 不认的形态：日股 2644.T / 伦股 BRNT.L / 港股 5 位代码 00700
                if symbol.endswith('.T'):
                    ex = 'JPX'
                elif symbol.endswith('.L'):
                    ex = 'LSE'
                elif symbol.isdigit() and len(symbol) == 5:
                    ex = 'XHKG'
                else:
                    ex = symbol_to_exchange(symbol)
            if ex:
                return bool(is_trading_day(ex, today))
        except Exception as e:
            logger.debug(f"[MDS] {symbol} 交易所日历判定异常: {e}")
        # ③ 无法识别（港股 5 位代码 / 2644.T / BRNT.L 等）→ 维持旧口径：跟 A 股日历（保守，不放开）
        try:
            from arbcore.utils import is_a_share_trading_day
            return bool(is_a_share_trading_day())
        except Exception:
            return True

    def _stale_quote_result(self, symbol: str) -> Optional[Dict[str, Any]]:
        """[2026-12-09 东哥定·残档 fail-closed] 该标的是"富途无实时报价"时返回占位结果，否则 None。

        背景（实测，见 futu_reader._fetch_snapshot_sanity 注释）：富途对 XOP 这类标的的
        ORDER_BOOK 会给几小时前的残档（167.65/172.86，价差 3.06%），而 get_market_snapshot
        的 bid_price/ask_price 都是 0。残档一旦进估值，折溢价率会整块跑偏
        （162411 从真实的 +0.995% 偏到 +1.793% / −1.123%），危害是"假没机会"导致漏平仓。

        返回语义：
          - `bid`/`ask`/`price` = 0  ⇒ 算不出折溢价率，也不会被当成"有价"
          - `stale` = True           ⇒ 调用方据此拒算/标注（唯一的语义载体）
          - `source` = '富途无报价'  ⇒ 界面据此明确标注，而不是显示一个假的"富途"价

        ⚠️ bid/ask 用 0 而不是 None：全仓有多处 `q.get('bid', 0) > 0` 的写法，
        key 存在而值为 None 时 `get` 的默认值不生效，会抛 TypeError（Python3 里 None > 0）。
        用 0 数值上处处安全，语义由 stale 标记承载。
        """
        if not self.futu_reader:
            return None
        try:
            if not self.futu_reader.is_stale(symbol):
                return None
        except Exception:
            # is_stale 不可用（老版本 reader / 属性缺失）时退回旧行为，绝不因此阻断取价
            return None
        return {
            'symbol': symbol,
            'price': 0,
            'bid': 0,
            'ask': 0,
            'bid_size': 0,
            'ask_size': 0,
            'amount': 0,
            'source': '富途无报价',
            'stale': True,
        }

    def get_realtime_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """[2026-12-06] 统一入口：先判标的市场是否开市，休市则零网络请求直接 None。"""
        _sym = self._norm_symbol(symbol)
        if not _sym:
            return None
        if not self._target_market_open(_sym):
            logger.debug(f"[MDS] {_sym} 所属市场今日休市，跳过取价（零请求）")
            return None
        return self._get_realtime_quote_impl(symbol)

    def _get_realtime_quote_impl(self, symbol: str) -> Optional[Dict[str, Any]]:
        """获取实时行情（原主体）

        [统一格式] 处理完整符号（如 ^INDA-EU → INDA）
        - 去掉 ^ 前缀
        - 去掉 -EU, -JP, -HK 等地区后缀
        """
        import datetime
        # [2026-12-06 东哥拍板] 原 V10.4「A 股休市日不获取实时数据」的**日期级总闸已拆除**，
        #   改为按【标的所属市场】判断（见 _target_market_open）。总闸的真实目的是
        #   「没人在看时别反复爬数据」，但它把周末+法定假日 33.7% 的时间、以及
        #   「A 股休市而美股/日经/期货照开」的长假（如 2027 春节 6 个工作日）一起黑了，
        #   导致节后跳空无从预判。改后：标的休市 → 零请求直接 None（比总闸更省请求）；
        #   标的开市 → 走原 IB/富途/新浪路径，逻辑一行未动。
        # 🔴 信号侧不变：8001 trading_session_gate(09:15-15:05) 与 SmartMonitor 取价未动；
        #   标的休市时本函数仍返回 None，绝不拿陈旧价喂出假折价。
        symbol = symbol.strip().upper().lstrip('^')
        # 去掉地区后缀（如 -EU, -JP, -HK）
        for suffix in ['-EU', '-JP', '-HK']:
            if symbol.endswith(suffix):
                symbol = symbol[:-len(suffix)]
                break
        # [AI-2026-08-15] 去 SH/SZ 前缀：fund_basket_weights 存的是带前缀代码（如 'SZ159560'），
        # 而新浪行情池 key 为 'sz159560'、腾讯为去前缀 '159560'，带前缀直查全部 miss
        # （501225 篮子成分 SZ159560 因此实时估值永远 None、盘后无"冻"）。源头统一去前缀，
        # 'SZ159560' → '159560' 命中腾讯行情池。
        if len(symbol) > 2 and symbol[:2] in ('SH', 'SZ') and symbol[2:].isdigit():
            symbol = symbol[2:]
        
        from arbcore.config.source_routing import get_symbol_source
        source = get_symbol_source(symbol)
        
        # [FIX] 根据 source 决定是否走美股通道
        if source == 'IB':
            # [AI-2026-10-09 东哥拍板] 取消 is_quote_window 时间门禁：程序估值与时间无关，行情展示数据驱动。
            # IB 分支已有 `bid>0 且 bid!=ask` 真实盘口门槛 + 下面的陈旧闸门，无需时间判断。
            # 不影响 Lazy_trader 夜盘下单（其直连 ib_reader，不经此路径）。
            # [2026-12-09 东哥定·最终版] 全局开关 USE_FUTU_FOR_US_QUOTES 已删除（见文件头）。
            #   能不能走到这里，完全由 `source_routing.get_symbol_source()` 查库表
            #   `quote_permission.route` 决定 —— route='IB' 才会进本分支。
            # [2026-12-09 东哥定] 原 is_ib_night 名字叫「夜盘」，实际答的是「A 股交易窗口」。
            #   旧判据 = 北京 09:00–16:50（冬）/ 08:00–15:50（夏），成立前提是「没买 IB 订阅、
            #   只有 EARLY 段免费给数据」。东哥 2026-12-09 19:07 已购 NYSE Network B（ARCA），
            #   且 IB 时段模型改为 EARLY(美东20-21点) + 扩展(21:00→20:00 T+1) 24h 连续，
            #   旧前提全部消失 ⇒ 语义正名为 in_window（业务窗口）。
            in_window = False
            if self.ib_reader:
                fn = getattr(self.ib_reader, 'is_a_share_session', None) \
                    or getattr(self.ib_reader, 'is_us_night_session', None)
                if callable(fn):
                    in_window = fn()
            # [V10.1] 熔断检查
            if self._circuit_is_tripped('IB'):
                logger.debug(f"🔴 IB 已熔断，跳过 {symbol}")
                return None

            # 1. 尝试从 IB 获取
            if in_window and self.ib_reader and self.ib_reader.connected:
                prices = getattr(self.ib_reader, 'prices', {})
                if symbol in prices and prices[symbol]:
                    price_data = prices[symbol]
                    bid = price_data.get('bid', 0) if isinstance(price_data, dict) else 0
                    ask = price_data.get('ask', 0) if isinstance(price_data, dict) else 0
                    last = price_data.get('last', 0) if isinstance(price_data, dict) else 0
                    # 🔴 [2026-12-09 东哥定] 报价陈旧闸门 —— 切回 IB 的**前置条件**。
                    #   事故复盘（12-09 10:01 裸空 30 股 GLD）：原判据只有 `bid>0 and bid!=ask`，
                    #   而 IB 停推之后 `prices[sym]` 里的旧值**永远不会变**，
                    #   于是一个冻在 343.08 的价被当成"真实卖一"返回，拿去挂了 6 分钟不成交的限价单。
                    #   `ib_reader.last_tick_time[sym]` 每收到一个 tick 就打点（含 bid/ask/last 任一），
                    #   这里判"这个 tick 是几秒前的"，超时一律视为无报价。
                    #   [2026-12-15 东哥定] 禁富途兜底后：陈旧 ⇒ 判无报价 ⇒ 告警 ib_quote_fail + None。
                    #   ⚠️ 宁可误判陈旧（宁缺毋假），也绝不把冻价当真实盘口喂给 IB 下单。
                    _tick_ts = (getattr(self.ib_reader, 'last_tick_time', {}) or {}).get(symbol, 0)
                    _age = (time.time() - _tick_ts) if _tick_ts else None
                    if _age is None or _age > IB_STALE_SEC:
                        _now = time.time()
                        if not hasattr(self, '_ib_stale_log_time'):
                            self._ib_stale_log_time = {}
                        if _now - self._ib_stale_log_time.get(symbol, 0) > 300:
                            self._ib_stale_log_time[symbol] = _now
                            logger.warning(
                                f"⏳ [IB陈旧] {symbol} 最后一次 tick "
                                f"{'从未收到' if _age is None else f'{int(_age)}s 前'}"
                                f"（阈值 {IB_STALE_SEC}s）⇒ 判为无报价，告警不兜底")
                        bid = ask = last = 0
                    # [AI-2026-08-03] 仅当长连接推送了真实盘口（买一价≠卖一价）才返回 IB 实时盘口。
                    # bid==ask 说明长连接未推送真实盘口（仅历史成交价快照或无数据），严禁把成交价
                    # 伪装成买一卖一返回（违反 014 文档红线11：禁止只保留 tickType=4 丢弃 1/2）。
                    # 无真实盘口时不返回 IB，让前端走其他数据源或显示"等待数据"，避免误导。
                    if bid > 0 and bid != ask:
                        self._circuit_record_success('IB')
                        self._clear_quote_fail('IB', symbol)  # [2026-12-15] 取到真价 → 从故障集合移除
                        # [AI-2026-08-03] 补齐买一/卖一盘口数量：bid_size(买一量)/ask_size(卖一量)
                        # 均来自 IB tickSize 回调写入 prices[sym]。amount 保持兼容(=买一量)。
                        bid_size = price_data.get('bid_size', 0) if isinstance(price_data, dict) else 0
                        ask_size = price_data.get('ask_size', 0) if isinstance(price_data, dict) else 0
                        return {
                            'symbol': symbol,
                            'price': last if last > 0 else bid,
                            'bid': bid,
                            'ask': ask,
                            'bid_size': bid_size,
                            'ask_size': ask_size,
                            'amount': bid_size,
                            'source': 'IB',
                            'stale': False,
                        }
                    # bid==ask 或 bid<=0：无真实盘口，不返回 IB（不伪装成交价）
                # IB已连接但prices中没有该symbol，启动轮询线程
                if not getattr(self.ib_reader, 'running', False):
                    self.ib_reader.start_polling()
                now = time.time()
                if not hasattr(self, '_ib_wait_log_time'):
                    self._ib_wait_log_time = {}
                last_log = self._ib_wait_log_time.get(symbol, 0)
                if now - last_log > 30:
                    logger.info(f"⏳ IB正在获取{symbol}，请稍后...")
                    self._ib_wait_log_time[symbol] = now
                # [2026-12-15 东哥定] IB 连接正常但没盘口/没该标的 ⇒ 登记故障，不兜底。
                self._note_quote_fail('IB', symbol, "IB 已连接但无真实盘口/未推送该标的")
            elif not in_window and self.ib_reader and self.ib_reader.connected:
                # 窗口外（08:00 前 / 17:00 后 / 周末）：非交易时段，不告警、不兜底，返回占位。
                logger.debug(f"[MDS] 行情窗口外，IB 不取价 {symbol}")
            elif self.ib_reader and not self.ib_reader.connected:
                # IB 未连接（用户没点 IB 按钮）⇒ 告警 IB 故障，不落富途。
                self._note_quote_fail('IB', symbol, "IB 未连接（请点侧栏「IB」按钮）")
            else:
                self._note_quote_fail('IB', symbol, "IB Reader 未初始化")

            # ── [2026-12-15 东哥定·铁律] route=IB 标的【下单链禁富途兜底】──
            # 东哥原话：担心 IB 故障时走富途行情会误导下单（真正下单走 IB，富途有价也会下单失败），
            # ⇒ 下单进程（8001，display_futu_fallback=False）取不到 IB 真价就是 None + 告警，fail-closed。
            # ── [2026-12-15 东哥定·方案A] 展示进程（8000，标志=True）例外 ──
            # 展示只需"看得见价"，不涉及下单：IB 无价时用富途兜底显示（source 标注"富途兜底"），
            # 兜底成功即撤销该标的的 IB 故障登记（有价了就不报故障）。下单进程永不进此分支。
            # [2026-12-15 东哥二次拍板] 展示兜底不受 in_window 限制：富途 5×23h 全时段有价，
            # 展示进程(8000)只要 IB 没拿到真价就该用富途兜底显示——盘后 17:00 之后同样要看得见价。
            # 窗口判据 is_a_share_session() 只管 IB 订阅开不开，不该闸住走富途的兜底。
            # 下单进程(8001) display_futu_fallback=False，永不进此分支，fail-closed 红线不动。
            if getattr(self, 'display_futu_fallback', False):
                _fb = self._futu_display_fallback(symbol)
                if _fb is not None:
                    self._clear_quote_fail('IB', symbol)
                    return _fb
            if in_window:
                return None  # 下单进程 / 兜底失败：IB 无价 ⇒ None（告警已在上面登记）
            if self.ib_reader and self.ib_reader.connected:
                return {       # 窗口外：IB有连接但没行情，返回占位（非故障）
                    'symbol': symbol,
                    'price': 0,
                    'bid': None,
                    'ask': None,
                    'amount': 0,
                    'source': '窗口外无报价'
                }
            return None # [FIX] 美股不能继续往下走A股引擎

        elif source == 'FUTU':
            # [V10.1] 熔断检查
            # [AI-2026-07-15] 增加 disabled 检查，避免禁用状态下调 get_prices 产生刷屏 WARNING
            if self._circuit_is_tripped('富途') or getattr(self.futu_reader, 'disabled', False):
                logger.debug(f"🔴 富途已熔断/禁用，跳过 {symbol}")
                return None
            # [2026-12-09 东哥定·残档 fail-closed] 同 IB 分支：已知残档直接返回"无报价"占位
            _stale = self._stale_quote_result(symbol)
            if _stale is not None:
                return _stale
            # 直接走富途通道
            if self.futu_reader:
                try:
                    success, msg, prices = self.futu_reader.get_prices([symbol])
                    if success and symbol in prices:
                        quote = prices[symbol]
                        bid = quote.get('bid', 0)
                        ask = quote.get('ask', 0)
                        last = quote.get('last', 0)
                        # [AI-2026-08-03] 同 IB 分支备用源：富途全 0 视为无数据，不返回错误 0 价。
                        if bid > 0 or ask > 0 or last > 0:
                            self._circuit_record_success('富途')
                            self._clear_quote_fail('FUTU', symbol)  # [2026-12-15] 取到富途价 → 移除故障登记
                            bid_size = quote.get('bid_size', 0)
                            ask_size = quote.get('ask_size', 0)
                            return {
                                'symbol': symbol,
                                'price': last if last > 0 else bid,
                                'bid': bid,
                                'ask': ask if ask > 0 else bid,
                                'bid_size': bid_size,
                                'ask_size': ask_size,
                                'source': '富途'
                            }
                    else:
                        # [AI-2026-07-15] 禁用状态不计数（用户未手动连接）
                        # [AI-2026-08-04] A股非交易时段(session_closed)是预期行为，不计熔断、不刷 WARNING
                        if not getattr(self.futu_reader, 'disabled', False) \
                                and not getattr(self.futu_reader, 'session_closed', False):
                            # [AI-2026-09-22] 白名单外标的是"设计内不订阅"（非 DB 权威篮子/IB 核心池），
                            # 拿不到价属预期，不计熔断、不刷 WARNING，避免禁用↔恢复抖动
                            if not self.futu_reader.is_subscribable(symbol):
                                logger.debug(f"[富途] {symbol} 不在订阅白名单，不计熔断")
                            elif self.futu_reader.is_stale(symbol):
                                # [2026-12-09 东哥定·残档 fail-closed] 同 IB 分支，残档不计熔断
                                logger.debug(f"[富途] {symbol} 残档（富途无报价），不计熔断")
                            else:
                                self._circuit_record_failure('富途')
                                # [2026-12-15 东哥定] route=FUTU 标的取价失败 ⇒ 登记"富途故障"告警。
                                # 上面已排除未连接/休市/白名单外/残档这些预期情况，这里才是真故障。
                                self._note_quote_fail('FUTU', symbol, msg)
                                # [V10.1] 去重：同一 symbol 300 秒内只记一次 warning
                                now = time.time()
                                last_warn = self._futu_warn_cooldown.get(f'futu_{symbol}', 0)
                                if now - last_warn > 300:
                                    logger.warning(f"⚠️ 富途获取{symbol}失败: {msg}")
                                    self._futu_warn_cooldown[f'futu_{symbol}'] = now
                except Exception as e:
                    if not getattr(self.futu_reader, 'disabled', False):
                        self._circuit_record_failure('富途')
                        self._note_quote_fail('FUTU', symbol, str(e)[:80])
                    # [V10.1] 异常也加去重
                    now = time.time()
                    last_err = self._futu_warn_cooldown.get(f'futu_err_{symbol}', 0)
                    if now - last_err > 300:
                        logger.error(f"⚠️ 富途获取{symbol}异常: {e}")
                        self._futu_warn_cooldown[f'futu_err_{symbol}'] = now
            return None # [FIX] 无论如何，美股不能继续往下走A股引擎
        
        elif source == 'SINA':
            # 国际期货（CME 微合约 MGC/MCL/MES/MNQ 等）从新浪 hf_ API 直取
            # [AI-2026-07-21] 加 NK（日经225期货）：新浪 hf_NK 有延期行情，富途无期货、IB 期货行情暂未购买
            if re.match(r'^(MGC|MCL|MES|MNQ|GC|CL|SI|HG|ES|NQ|NK)$', symbol):
                return self._get_sina_futures_quote(symbol)
            # 其他 SINA 源标的走 RealtimeMarketManager 备用源
            if symbol not in self.realtime_manager.symbols:
                self.realtime_manager.subscribe([symbol])
            return self.realtime_manager.get_quote(symbol)

        # A股/港股从RealtimeMarketManager获取
        if symbol not in self.realtime_manager.symbols:
            self.realtime_manager.subscribe([symbol])
        return self.realtime_manager.get_quote(symbol)

    def _futu_display_fallback(self, symbol: str) -> Optional[Dict[str, Any]]:
        """[2026-12-15 东哥定·方案A] 展示兜底：IB 无价时用富途盘口顶上，仅展示。

        调用方只有 get_realtime_quote 的 IB 分支，且必须 self.display_futu_fallback=True
        （只有 8000 展示进程置位；8001 下单进程永不调用本方法）。

        门禁与 FUTU 主分支一致（全 0 当无数据、熔断/禁用/休市不取），但**不登记任何取价故障告警**
        —— 兜底是展示的补丁，富途自己没价是另一回事，不应把 route=IB 标的的 IB 故障
        误记成 futu_quote_fail。返回的 quote 带 source='富途兜底' + fallback=True，
        让前端/估值展示能标注来源（东哥要"用富途兜底显示"，来源是透明的）。
        """
        reader = self.futu_reader
        if reader is None or getattr(reader, 'disabled', False) \
                or getattr(reader, 'session_closed', False):
            return None
        if self._circuit_is_tripped('富途'):
            logger.debug(f"[展示兜底] 富途已熔断，跳过 {symbol}")
            return None
        # 已知无源标的（COMT/QQQ 等 state='no'）：库表明确无行情源，兜底也无意义，直接放弃
        if self._is_known_no_source(symbol):
            return None
        try:
            success, _msg, prices = reader.get_prices([symbol])
            if not success or symbol not in prices:
                return None
            quote = prices[symbol] or {}
            bid = quote.get('bid', 0) or 0
            ask = quote.get('ask', 0) or 0
            last = quote.get('last', 0) or 0
            # 与 FUTU 主分支同门禁：全 0 = 无数据，不拿空价污染展示
            if not (bid > 0 or ask > 0 or last > 0):
                return None
            self._circuit_record_success('富途')  # 兜底拿到价也算富途活着
            return {
                'symbol': symbol,
                'price': last if last > 0 else bid,
                'bid': bid,
                'ask': ask if ask > 0 else bid,
                'bid_size': quote.get('bid_size', 0) or 0,
                'ask_size': quote.get('ask_size', 0) or 0,
                'amount': quote.get('bid_size', 0) or 0,
                'source': '富途兜底',
                'fallback': True,          # 前端/估值可据此标注"兜底价"
                'stale': False,
            }
        except Exception as e:
            logger.debug(f"[展示兜底] 富途取 {symbol} 异常: {e}")
            return None

    # [AI-2026-08-03] 双源盘口对比（仅展示用，不改任何计算路径）。
    # 实时估值计算仍只用 IB（见 get_realtime_quote 的 IB 优先逻辑），本方法把 IB 与富途
    # 两支行情源的原始盘口都返回，供用户对比时效/准确性。富途此处不做「全0当无数据」门禁
    # （门禁只用于估值路径），以便用户看到「富途刚连上仍在热身、暂时为0」这类对比信息。
    def get_dual_quote(self, symbol: str) -> Dict[str, Any]:
        """同时返回 IB 与富途两支行情源的原始盘中盘口，供前端对比展示。

        返回: {'symbol': str, 'ib': dict|None, 'futu': dict|None}
        每张盘口: {'price','bid','ask','bid_size','ask_size'}（均无门禁，原始值）
        """
        symbol = (symbol or '').strip().upper().lstrip('^')
        for suffix in ['-EU', '-JP', '-HK']:
            if symbol.endswith(suffix):
                symbol = symbol[:-len(suffix)]
                break

        # [AI-2026-08-07] 原整体窗口门禁（8:30-16:00）删除：
        # [AI-2026-10-09 东哥拍板] is_quote_window 全面取消（含原 IB 分支残留判断）：行情展示纯数据驱动——
        # 有真实盘口推送则显示，无推送/无数据则前端"等待数据"，不再用时间窗口拦截。

        # IB 原始盘口（仅夜盘有免费实时；其余时段 prices 可能为空/滞后，原样返回供对比）
        ib_q = None
        if self.ib_reader and getattr(self.ib_reader, 'connected', False):
            prices = getattr(self.ib_reader, 'prices', {}) or {}
            d = prices.get(symbol)
            if isinstance(d, dict):
                bid = d.get('bid', 0) or 0
                ask = d.get('ask', 0) or 0
                last = d.get('last', 0) or 0
                if bid > 0 or ask > 0 or last > 0:
                    ib_q = {
                        'price': last if last > 0 else bid,
                        'bid': bid,
                        'ask': ask,
                        'bid_size': d.get('bid_size', 0) or 0,
                        'ask_size': d.get('ask_size', 0) or 0,
                    }

        # 富途原始盘口（全时段，展示对比不做门禁）
        futu_q = None
        if self.futu_reader and not getattr(self.futu_reader, 'disabled', False):
            try:
                success, _msg, prices = self.futu_reader.get_prices([symbol])
                if success and symbol in prices:
                    d = prices[symbol] or {}
                    bid = d.get('bid', 0) or 0
                    ask = d.get('ask', 0) or 0
                    last = d.get('last', 0) or 0
                    futu_q = {
                        'price': last if last > 0 else bid,
                        'bid': bid,
                        'ask': ask,
                        'bid_size': d.get('bid_size', 0) or 0,
                        'ask_size': d.get('ask_size', 0) or 0,
                        # [AI-2026-08-17] 富途多档盘口（最多10档）穿透到前端，供红框区展示对比
                        'bid_levels': d.get('bid_levels', []) or [],
                        'ask_levels': d.get('ask_levels', []) or [],
                    }
            except Exception as e:
                logger.debug(f"[dual] 富途获取{symbol}异常: {e}")

        return {'symbol': symbol, 'ib': ib_q, 'futu': futu_q}

    # [AI-2026-07-13] 新浪 hf_ 期货盘口直取（含微合约备用源）
    # 微合约新浪不提供直接数据，从母合约取同价（报价单位相同）
    _MICRO_TO_PARENT = {
        'MGC': 'GC',
        'MCL': 'CL',
        'MES': 'ES',
        'MNQ': 'NQ',
    }

    def _get_sina_futures_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """从新浪 hf_ API 获取 CME 期货实时数据（最新价用作 bid/ask）"""
        try:
            headers = {'Referer': 'https://finance.sina.com.cn/'}

            # 尝试取目标合约
            # [AI-2026-08-26 东哥确认] 新浪从不提供微合约(MGC/MCL/MES/MNQ)，
            # 原"先试微合约再试母合约"导致每次批量都白带 hf_MGC 等无效标的
            # （sina_cache 负缓存每次写空）。改为微合约直接映射母合约抓取。
            targets = [self._MICRO_TO_PARENT.get(symbol, symbol)]

            last_price = 0.0
            used_symbol = symbol
            # [Plan C] 合并批量新浪：所有 targets 一次性批量抓取 + 跨调用 coalesce，
            # 不再对 targets 逐个调 _throttle_sina_request_mds（N 标的 = N×3 秒的根因）
            from arbcore.utils.sina_cache import get_sina_quotes
            _raw_map = get_sina_quotes([f"hf_{t}" for t in targets])
            for t in targets:
                raw = _raw_map.get(f"hf_{t}")
                if not raw:
                    continue
                parts = raw.split(',')
                # [AI-2026-07-23] hf_NK 实际格式（NK连续合约）:
                # parts[0]=最新价, parts[1]=今开(空), parts[2]=最高, parts[3]=最低
                # parts[5]=成交量, parts[9]=持仓量
                # 注意: parts[4] 是最高价，不是最新价！
                if len(parts) >= 1:
                    price = float(parts[0]) if parts[0] else 0.0
                    if price > 0:
                        last_price = price
                        used_symbol = t
                        break

            if last_price > 0:
                source = '新浪 hf_' if used_symbol == symbol else f'新浪 hf_({used_symbol})'
                # [AI-2026-07-23] NK 盘口: parts[3]=买价/卖价, 用于前端显示
                bid = float(parts[3]) if len(parts) > 3 and parts[3] else last_price
                ask = bid  # NK 连续合约买卖价相同
                logger.debug(f"[MDS] {symbol} 最新价 {last_price}, 买价 {bid} (来源 {source})")
                return {
                    'symbol': symbol,
                    'price': last_price,
                    'bid': bid,
                    'ask': ask,
                    'source': source
                }
            logger.warning(f"[MDS] {symbol} 新浪 hf_ 无有效最新价")
        except Exception as e:
            logger.error(f"[MDS] {symbol} 新浪 hf_ 异常: {e}")
        return None

    def get_historical_nav(self, symbol: str, **kwargs) -> List[Dict[str, Any]]:
        """获取历史净值"""
        df = self.historical_manager.get_nav(symbol, **kwargs)
        if not df.empty:
            # 转换日期格式方便前端
            df['date'] = df['date'].dt.strftime('%Y-%m-%d')
            return df.to_dict(orient='records')
        return []

    def get_historical_prices(self, symbol: str, **kwargs) -> List[Dict[str, Any]]:
        """获取历史价格"""
        df = self.historical_manager.get_prices(symbol, **kwargs)
        if not df.empty:
            df['date'] = df['date'].dt.strftime('%Y-%m-%d')
            return df.to_dict(orient='records')
        return []
        
    def restart_realtime_engine(self):
        """重新启动实时引擎（通常用于配置修改后）"""
        self.realtime_manager.stop()
        # 清除旧实例，重新读配置启动
        self.realtime_manager = RealtimeMarketManager(db_manager=self.db)
        self.realtime_manager.start()
        return {"status": "ok", "message": "Realtime engine restarted with new config"}

    def get_active_source_names(self) -> List[str]:
        """获取当前活跃的数据源名称（仅返回真正已连接的）"""
        sources = []
        for name, fetcher in self.realtime_manager.active_fetchers.items():
            if name in ('tdx', 'galaxy', 'guojin'):
                # [AI-2026-08-20] 客户端类：以真实连接态为准，避免熔断标志误判导致"有数据却灰"
                conn = getattr(fetcher, 'is_connected', False) or getattr(fetcher, 'connected', False)
                if getattr(fetcher, 'disabled', False) and not conn:
                    continue
                sources.append(name)
            else:
                # 跳过 disabled（连接失败 3 次后熔断）的 fetcher
                if getattr(fetcher, 'disabled', False):
                    continue
                sources.append(name)
        # 实时检测 IB 的真实连接状态
        if self.ib_reader is not None and getattr(self.ib_reader, 'connected', False) and not any("IB" in s for s in sources):
            sources.append("IB (Ready)")
        else:
            sources.append("IB (未运行)")
        # 检测富途真实数据状态：使用 connected 标志（与 IB 一致），避免旧缓存误标为 Ready
        if self.futu_reader is not None and not any("富途" in s for s in sources):
            if getattr(self.futu_reader, 'disabled', False):
                pass  # 已禁用，不加入列表 → 前端显示灰色
            elif getattr(self.futu_reader, 'connected', False):
                futu_prices = getattr(self.futu_reader, 'prices', {})
                if futu_prices and len(futu_prices) > 0:
                    sources.append("富途 (Ready)")
                else:
                    sources.append("富途 (无数据)")
            else:
                sources.append("富途 (未运行)")
        return sources
    
    # [AI-2026-07-03] 修复 SI 实时估值公式：对齐 Woody — 将 SI 转 CNY/kg 后与 AG0 昨结算比，而非直接用 SI 百分比涨跌幅
    def get_si_based_valuation(self, nav_t1: float, calibration_factor: float = 1.0, position: float = 0.95,
                                ag0_prev_settle: float = 0, ag0_realtime: float = 0,
                                sina_quotes: Optional[Dict] = None) -> Optional[Dict]:
        """基于 SI 国际银价的实时估值（和 Woody GetRealtimeNetValue 一致）
        
        Woody 公式（PHP）：
            ① _RealtimeCallback():
               $fPairVal = 1000.0 * hf_SI(美元/盎司) * fx_susdcnh(汇率) / 31.1035
               将 SI 从美元/盎司转为人民币/千克，和 AG0 同单位
            ② EstFromPair():
               $fVal = QdiiGetVal($fPairVal, $fCny, $this->fFactor)
               用 calibrationhistory 校准因子映射到基金净值
            ③ FundAdjustPosition():
               return FundAdjustPosition($position, $fVal, $lastCalibrationVal)
        
        本程序实现（无 calibrationhistory 表时）：
            si_cny_per_kg = SI(USD/oz) × CNH × 1000 / 31.1035   ← 同 Woody ①
            ratio = si_cny_per_kg / ag0_prev_settle              ← 与 AG0 昨结算比
            rt_val = nav_t1 × ratio                               ← 同 AG0 参考估值逻辑
        
        Args:
            nav_t1: T-1 日基金净值
            calibration_factor: 校准因子（暂未使用，保留参数）
            position: 仓位比率（默认 0.95）
            ag0_prev_settle: AG0 昨结算价（必需！做比值基准）
            ag0_realtime: AG0 实时价格（用于参考）
            sina_quotes: 可选，本轮看板预取快照 {symbol: raw}；传入后不再单独取新浪
        
        Returns:
            dict { 'nav', 'si_usd_oz', 'si_cny_per_kg', 'cnh_rate', 'ag0_prev_settle', 'position', 'source' } 或 None
        """
        try:
            # [AI-2026-12-06] 取数改造：SI/CNH 走 sina_cache 合并批量链路（与 nf_AG0、
            # 指数等共用一次 GET + 3s TTL 缓存），消除原"独立直连 GET + 全局节流锁"在
            # 7 条快照循环并发下被挤掉/超时 → "SI 实时价格获取失败"的历史性 bug（11-19 单日 86 次）。
            # 失败仍回退原直连函数（保留双保险，绝不静默用旧值兜底）。
            from arbcore.utils.sina_cache import get_sina_quotes
            # [2026-12-18] 看板循环已把 hf_SI/fx_susdcnh 并入本轮批量预取快照：
            #   传 sina_quotes 时只读快照（零取价、同一时点）；未传（独立调用）才自己取。
            _quotes = sina_quotes if sina_quotes is not None else get_sina_quotes(['hf_SI', 'fx_susdcnh'])

            si_usd_oz = 0.0
            cnh_rate = 0.0
            _si_raw = _quotes.get('hf_SI', '')
            if _si_raw:
                try:
                    _p = _si_raw.split(',')
                    if len(_p) >= 13 and float(_p[0]) > 0:
                        si_usd_oz = float(_p[0])   # ar[0] = 最新价（美元/盎司）
                except (ValueError, IndexError) as e:
                    silent_failures.note('services.market_data_service.get_si_based_valuation', e)
            _cnh_raw = _quotes.get('fx_susdcnh', '')
            if _cnh_raw:
                try:
                    _p = _cnh_raw.split(',')
                    if len(_p) >= 18 and float(_p[1]) > 0:
                        cnh_rate = float(_p[1])    # ar[1] = 实时离岸价
                except (ValueError, IndexError) as e:
                    silent_failures.note('services.market_data_service.get_si_based_valuation', e)

            # 回退：合并缓存未命中（罕见：批量请求窗口内该 symbol 无行情）→ 原直连函数
            if si_usd_oz <= 0:
                si_data = self.data_fetcher.fetch_si_from_sina()
                if si_data and si_data['price'] > 0:
                    si_usd_oz = si_data['price']
            if cnh_rate <= 0:
                cnh_data = self.data_fetcher.fetch_cnh_from_sina()
                if cnh_data and cnh_data['rate'] > 0:
                    cnh_rate = cnh_data['rate']

            if si_usd_oz <= 0:
                logger.warning("SI 实时价格获取失败（合并缓存+直连均未取到）")
                return None
            if cnh_rate <= 0:
                logger.warning("CNH 汇率获取失败（合并缓存+直连均未取到）")
                return None
            
            # 3. 需要 AG0 昨结算价做比值基准
            if ag0_prev_settle <= 0:
                logger.warning("AG0 昨结算价为 0，无法计算 SI 实时估值")
                return None
            
            # 4. 把 SI 从美元/盎司转为人民币/千克（同 Woody ①）
            #    1000 g/kg × CNH ¥/$ ÷ 31.1035 g/oz = 转换因子
            si_cny_per_kg = si_usd_oz * cnh_rate * 1000.0 / 31.1035
            
            # 5. 用 SI 折算人民币价与 AG0 昨结算的比值推算净值（同参考估值逻辑）
            ratio = si_cny_per_kg / ag0_prev_settle
            rt_val = nav_t1 * ratio
            
            logger.debug(f"[SI估值] SI={si_usd_oz}$/oz CNH={cnh_rate} → {si_cny_per_kg:.2f}¥/kg "
                        f"AG0昨结算={ag0_prev_settle} ratio={ratio:.6f} NAV={nav_t1} → val={rt_val:.4f}")
            
            return {
                'nav': round(rt_val, 4),
                'si_usd_oz': si_usd_oz,
                'si_cny_per_kg': round(si_cny_per_kg, 2),
                'cnh_rate': cnh_rate,
                'ag0_prev_settle': ag0_prev_settle,
                'si_ratio': round(ratio, 6),
                'position': position,
                'source': '新浪 hf_SI + fx_susdcnh'
            }
        except Exception as e:
            logger.error(f"SI 实时估值计算失败: {e}")
            return None
