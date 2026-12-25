# -*- coding: utf-8 -*-
# ib_reader.py - IB 盈透实时行情与交易基座模块

import threading
import time
import re
from datetime import datetime, timedelta
import yaml
import random
import os
import sys
import builtins
import logging

# 屏蔽 IBAPI 底层的 INFO 级别刷屏日志
logging.getLogger('ibapi.client').setLevel(logging.WARNING)
logging.getLogger('ibapi.wrapper').setLevel(logging.WARNING)
logging.getLogger('ibapi.utils').setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


# ============================================================================
# [2026-12-09 东哥定·最终版] 全局开关 `IB_QUOTE_ENABLED` 已**删除**
# ----------------------------------------------------------------------------
# 它原本是「没买 IB 订阅 ⇒ 干脆不订阅行情，全走富途」的总闸。该前提已于
# 2026-12-09 19:07 失效：东哥购买了 **NYSE Network B（ARCA）**，21:35 用 clientId=97
# 只读复测，31 只 ARCA/BATS 标的拿到真实 bid/ask/last（含 XOP / GLD / USO / SLV / SPY）。
# 剩下 18 只报 **10089**「对 API 需要额外订阅」（17 只 NASDAQ + TSM 的 NYSE），
# 东哥定：这批不追，对冲腿走富途。
#
# ⇒ 现在**没有全局开关**了。行情要不要订阅，逐标的由库表决定：
#      quote_permission.venue  = 实测能不能拿到（IB 权限事实）
#      quote_permission.route  = 现在选哪条通道（前端「主标的取源」单选，东哥的决定）
#   订阅池 = `source_routing.get_ib_route_symbols()` = SELECT symbol WHERE route='IB'
#   改一只标的不必改代码、不必重启，最多 60 秒（route 缓存 TTL）自动生效。
#
# 切回 IB 前必须已完成的两件事（均已完成，勿回滚）：
#   ① `_pick_mkt_exchange()` 按 `quote_permission.exchange` 查真实上市地
#      （GLD 用 SMART 报 10168 拿不到数据、用 ARCA 正常：bid 346.00 / ask 346.09）
#   ② IB 侧**报价陈旧检测**：`market_data_service` 的 IB 分支加了 `IB_STALE_SEC` 闸门，
#      超时视为无报价 → 落富途兜底。原缺陷：只判 `bid>0 且 bid!=ask`，
#      冻价会被当成真实卖一 —— 这正是 12-09 10:01 裸空 30 股 GLD 的根因。
#
# 历史背景（12-09 未买订阅时的事故，保留备查；现已买 ARCA，口径见下）：
#   当时 09:00-10:00 能拿到数据，是因为 EARLY 盘前时段 IB 免费给；
#   10:00 一到就零 tick，根因是**没买订阅(10168)**，不是"切 SMART"本身。
#   2026-12-09 实测：10:00:04 最后一次 tick → 10:10:10 看门狗才动（606s）→
#   10:20:10 又动一次（1206s）→ 10:20:32 手动重启才恢复。哑火整整 20 分钟。
#   ⇒ 12-09 19:07 已买 NYSE Network B(ARCA)：10:00 后 DAY 段走真实上市地
#     (GLD/XOP/SPY=ARCA、INDA=BATS)拿得到真盘口，此事故不再重演。
#   ⇒ 但 EARLY 段(09:00-09:59)仍只能用 EARLY，真实上市地全废（12-15 实测，见 docs/207_a F 节）。
#   期间所有盘口/折价全靠富途供数（富途每 30s 推一次 GLD，交易未受影响）。
#
# 🔴🔴 【本模块（clientId=2）只是 IB 三条连接之一 —— 以后别再误伤】
#     ① GIFT Nifty 延迟流：`arbcore/fetchers/ib_gift_collector.py`，**clientId=92**，
#        `reqMarketDataType(3)` 免费延迟快照，每 5 分钟写 `gift_nifty_quotes` 表
#        → 喂 **164824 印度基金**的 HRV 曲线。只喂曲线趋势，**不驱动下单**。
#        ⚠️ 它自己的注释写明「绝不在 clientId=2 上设 type3 —— 会降级 XOP 夜盘免费实时盘口」，
#           所以它必须是独立连接，不能合并进本模块。
#     ② MCL 原油期货：`services/ib_mcl_quote.py`，**clientId=96**，
#        喂 160723 / 161129 / 501018 三只原油的 MCL 行情。
#   ⇒ **「改 IB 美股行情」≠「动 GIFT」≠「动 MCL」。** 东哥 2026-12-09 13:22 专门确认过。
#   下单通道（place_us_order / execDetails / orderStatus / commissionReport /
#   fetch_executions / nextValidId / TCP 连接）与本模块的行情订阅**无关**，
#   SmartMonitor 的对冲腿走的是**同一个 IBReader 实例**，连接一断对冲就废。
#
# 还剩两个已知缺陷（未修，属稳健性改进，不阻塞）：
#   · `_polling_loop_inner` 只订阅一次，跨时段不会主动切 exchange，
#     要等 300s 死订阅检测才被动重订；
#   · `stale_reconnect_threshold = 600` 太慢（10 分钟），建议降到 120s，
#     并把看门狗状态暴露到前端顶栏（现在只在日志里，用户看不见行情卡了）。
# ============================================================================


# Windows GBK encoding safe print helper
# 同时兜住 OSError（WinError 1 等）：Windows 控制台 stdout 异常时 builtins.print
# 会抛 OSError，不兜住会导致轮询线程崩溃 → 重连 → 又崩的无限循环（2026-08-20 实测）。
def print(*args, **kwargs):
    try:
        builtins.print(*args, **kwargs)
    except (UnicodeEncodeError, OSError):
        try:
            encoding = sys.stdout.encoding or 'gbk'
            safe_args = [str(arg).encode(encoding, errors='replace').decode(encoding) for arg in args]
            builtins.print(*safe_args, **kwargs)
        except Exception:
            pass

try:
    from ibapi.client import EClient
    from ibapi.wrapper import EWrapper
    from ibapi.contract import Contract
    from ibapi.order import Order
    from ibapi.execution import ExecutionFilter, Execution
except ImportError:
    class EClient:
        def __init__(self, *args, **kwargs): pass
        def connect(self, *args, **kwargs): pass
        def disconnect(self, *args, **kwargs): pass
        def isConnected(self, *args, **kwargs): return False
    class EWrapper:
        def __init__(self, *args, **kwargs): pass
    class Contract: pass
    class Order: pass
    print("Warning: ibapi not installed. IBReader will not function.")

# [AI-2026-08-04] 协议层容错钩子：IB Gateway 重启瞬间可能发来含非 UTF-8 字节(如中文账户名/路径)的脏包，
# ibapi 内部 EReader 线程(_readerthread) 用 utf-8 解码失败抛 UnicodeDecodeError，该异常未捕获会导致
# 后端进程崩溃(后台 task 判定 failed)。此处注册全局线程异常钩子，仅拦截该已知协议杂音，触发 IBReader
# 自愈重连(断开并置 connected=False，由 _polling_loop 重连)，且不向 stderr 抛 traceback，避免进程被判失败。
# [AI-2026-12-07 口径更新] 旧 TOP1 红线「绝不动 OVERNIGHT」已作废：API 228+(1053) 硬拒 OVERNIGHT(10375)。
# 经东哥授权，行情订阅 :297/:506 已改 EARLY/SMART（详见文档 207_a §23.6）；订单路由 12-04 已改 SMART+includeEarly。
# 本钩子只做协议层容错，与 exchange 口径无关。
_IB_READER_INSTANCE = None
_ORIG_THREAD_EXCEPTHOOK = None

# [2026-12-07 东哥定] IB 行情未订阅状态（供 8000 看板顶部栏常驻提示）。
# 东哥确认：至今未买 IB 行情订阅，富途免费行情够用；XOP 等标的零 tick 是**预期行为**，不再刷 ERROR、不再反复 reconnect。
# 收到任一真实 tick 自动清除（万一以后买了订阅，提示自动消失）。
IB_QUOTE_UNAVAILABLE = {
    'active': False,
    'symbols': [],
    'since': '',
}

def _raised_inside_ibapi(exc_tb) -> bool:
    # [AI-2026-10-11] 判据由「线程名含 _readerthread」改为「异常栈帧位于 ibapi 包内」：
    #   Python 3.11 会把 Thread(target=self._readerthread) 自动命名为 `Thread-N (_readerthread)`，
    #   而 subprocess.py（main.py _is_script_running 的 PowerShell 调用）恰好有同名方法 —— 其
    #   GBK 解码 UnicodeDecodeError 曾被本钩子误判为 IB 协议杂音，误触发 disconnect_from_ib
    #   断连（幻影根因）。ibapi 包内 grep `_readerthread` 零命中，真实协议层解码在
    #   decoder/utils，栈帧必落在 ibapi 包目录下，按帧文件路径判定才准确。
    try:
        import ibapi as _ibapi_pkg
        import os as _os
        pkg_dir = _os.path.dirname(_os.path.abspath(_ibapi_pkg.__file__))
        while exc_tb is not None:
            fn = _os.path.abspath(exc_tb.tb_frame.f_code.co_filename)
            if fn.startswith(pkg_dir):
                return True
            exc_tb = exc_tb.tb_next
    except Exception:
        return False
    return False


def _ib_thread_excepthook(args):
    exc_type, exc_value, exc_tb, thread = (
        args.exc_type, args.exc_value, args.exc_traceback, args.thread
    )
    # 仅捕获 ibapi 包内抛出的协议层解码异常（已知的 Gateway 重启杂音），触发自愈重连
    if exc_type is UnicodeDecodeError and _raised_inside_ibapi(exc_tb):
        logger.warning(
            f"[IB] EReader线程解码异常(协议层杂音,非致命),触发自愈重连: {exc_value}"
        )
        inst = globals().get('_IB_READER_INSTANCE')
        if inst is not None:
            try:
                inst.disconnect_from_ib()
            except Exception:
                pass
            # [AI-2026-08-28] 关键修复：设置防抖标志，防止 _polling_loop 立即重连造成双重 socket
            # disconnect_from_ib 内部已调 time.sleep(1)，但 polling_loop 可能还在同一 tick 内运行
            inst._except_hook_set_disconnect = True
            inst.connected = False
            logger.info("[IB] EReader 异常已处理，等待 _polling_loop 下一轮重试")
        return
    # 其他线程异常按原样上报，不掩盖未知问题
    if _ORIG_THREAD_EXCEPTHOOK:
        _ORIG_THREAD_EXCEPTHOOK(args)

class IBReader(EWrapper, EClient):
    def __init__(self, client_id=None, on_price_update=None, db_manager=None):
        EClient.__init__(self, self)
        self.client_id = client_id if client_id is not None else random.randint(1000, 9999)
        self.on_price_update = on_price_update  # 注入回调函数解耦 SocketIO
        self.db_manager = db_manager # 注入数据库管理器
        # [端口优先级] 2026-12-20 东哥可能从 IB Gateway 实盘切到 TWS 实盘：
        #   4001=IB Gateway 实盘 > 7496=TWS 实盘 > 4002=IB Gateway 模拟 > 7497=TWS 模拟。
        #   两款实盘客户端共用同一套账户与行情权限，门禁/自动连接/降级提示同口径
        #   （degrade_notice.IB_CLIENT_PORTS）。⚠️ 7497 是 TWS 模拟端口，不是实盘。
        self.target_ports = [4001, 7496, 4002, 7497] 
        self.current_port_index = 0
        self.connected = False
        self.retry_delay = 1.0 
        self.max_retry_delay = 60.0 
        self.polling_interval = 15

        self.prices = {} 
        self.prev_closes = {} 
        self.sources = {} 
        self.last_update_time = None
        self.symbols = ["GLD", "USO", "XOP", "SLV"]
        self.req_id_counter = 1000 

        self.next_order_id = None
        self.req_events = {} 
        self.req_data = {} 
        self.placed_order_ids = set() # 记录本实例下发的所有订单 ID，用于精准撤单
        self.on_ib_fill = None        # [AI-2026-08-15] 成交回执回调槽(精确每笔部分成交)：on_ib_fill(orderId, symbol, side, shares, price)
        self.on_ib_order_done = None   # [AI-2026-08-15] 订单终态回调(全成/已撤)：on_ib_order_done(orderId, status)
        self.order_status = {}         # orderId -> {status, filled, remaining, avgFillPrice}
        self.order_errors = {}         # orderId -> {code, msg, ts} (异步拒单留痕，治假成功)
        self._order_ack_events = {}    # orderId -> threading.Event (可选短窗回执确认)

        # [AI-2026-08-15] 历史成交查询（reqExecutions）隔离区：与实时成交回执(reqId=-1)严格区分，
        # 历史回执只进 buffer 收集，绝不喂 on_ib_fill（避免错误触发 monitor 对冲）。
        self._history_req_ids = set()      # 历史查询使用的 reqId 集合
        self._history_buffer = []          # 收集的历史成交 dict 列表
        self._history_event = None         # threading.Event，execDetailsEnd 置位结束等待
        self._history_commissions = {}     # execId -> commission，commissionReport 回填

        # 内存长连接订阅池
        self.mkt_req_ids = {}
        self.symbol_req_ids = {}
        self.last_tick_time = {}
        self.running = False
        self.polling_thread = None

        # [V10.0] 连接控制：启动时不自动连接，用户点击页面"IB"按钮才重连
        self.disabled = True
        self.max_retries = 3
        self.last_connect_time = 0
        # [V10.0] 不再启动后台连接线程，用户手动触发 reconnect() 即可

        # [AI-2026-08-02] 陈旧数据强制重连看门狗参数（详见 014 文档第九节）
        self.stale_reconnect_threshold = 600   # [AI-2026-08-03] 已连接但长连接零 tick 超过此秒数(夜盘)则强制重连自愈；无备用源机制，纯靠长连接真实 tick 时间判定
        self.stale_reconnect_cooldown = 600    # 两次强制重连最小间隔(秒)，防抖动
        self._last_forced_reconnect = 0
        # [AI-2026-08-05] 断连自动重连（自愈断连）：连接彻底断了(非"连着无tick")时，夜盘时段自动重连，
        # 避免每天隔夜数据农场掉线后需手动点IB按钮。auto_reconnect_cooldown 控制重试节奏(避免日志刷屏)。
        self.auto_reconnect_cooldown = 300     # 断连后自动重连最小间隔(秒)，默认5分钟试一次
        self._last_auto_reconnect = 0
        self._stale_watchdog_running = False
        self._stale_watchdog_thread = None

        # [AI-2026-08-06] 连接就绪门禁：仅当行情农场(2104/2106)就绪后才订阅，避免 IB 静默丢弃
        # 连接握手期过早发出的 reqMktData(竞态根因，近期回归)。connection_ready 由 error() 收
        # 2104/2106 置 True，并由 connect_time + 保护超时强制置 True，防信号丢失永久不订阅。
        self.connection_ready = False
        self.connect_time = 0.0
        self.subscribe_time = {}            # sym -> 订阅发起时间戳(死订阅检测用)
        # [AI-2026-12-15] sym -> 建订阅时实际用的 exchange。跨时段(EARLY↔DAY)主动重订用：
        # 订阅一旦建立，Contract.exchange 就写死；us_session() 到点翻转后不会自动改，
        # 需比对"当前应有 exchange"与这里记录的值，不一致则 cancel 旧 ReqId 用新 exchange 重订。
        # 生命周期跟随 symbol_req_ids：断连/清池处即使漏清也只是重建时被覆盖，无害。
        self.symbol_req_exchange = {}
        # [AI-2026-08-06] 死订阅自愈参数：阈值 60→300(美东深夜/流动性差时 60s 零 tick 完全正常，
        # 原 60s 阈值实测导致 cancel+重订无限循环：13:13-13:22 触发 109 次，打断正常订阅并刷爆日志)；
        # 连续重订 sub_dead_max_retries 次仍零 tick → 停止重订并打 ERROR 提示重启 Gateway。
        self.sub_dead_threshold = 300       # 订阅后超过此秒数仍零 tick 视为死订阅，触发轻量重订
        self.sub_dead_max_retries = 3       # 每 symbol 连续重订上限，超限判定 Gateway 侧推流僵死
        self._dead_resub_count = {}         # sym -> 连续重订次数(收到首 tick 清零)
        self._last_dead_alarm = 0.0         # Gateway 僵死告警限频时间戳
        self._last_apachmds_disconnect = 0.0  # [AI-2026-09-15] 2105 农场断开时间戳，供自愈判断
        self._conn_lock = threading.RLock()     # 串行化 connect/disconnect/reconnect，防并发 Error 326
        self._order_id_lock = threading.Lock()  # 保护 next_order_id 取号+发单+自增（与期货下单共用）
        self._need_reconnect = False            # EReader 回调只置位，由看门狗/轮询线程执行重连
        self._need_disconnect = False           # EReader 回调只置位，不在回调线程内直接 sleep/disconnect
        self.connection_ready_fallback = 30  # [AI-2026-08-06] 连上 Gateway 后最多 30s 兜底置 connection_ready；[AI-2026-08-19] 回退：当日误把门禁改严(只认usfarm+180s硬超时)致行情"启动不来/很久才来"，恢复 30s 宽松兜底(东哥"先启IB立刻程序秒到"实测可行)

        # [AI-2026-08-04] 注册协议层容错钩子（进程内只注册一次）
        global _IB_READER_INSTANCE, _ORIG_THREAD_EXCEPTHOOK
        _IB_READER_INSTANCE = self
        if threading.excepthook is not _ib_thread_excepthook:
            _ORIG_THREAD_EXCEPTHOOK = threading.excepthook
            threading.excepthook = _ib_thread_excepthook
        # [2026-12-25] 登记到统一退出清理：Ctrl+C/重启 8000 时强制断开，防 IB 残留连接
        try:
            from arbcore.utils.ib_conn_registry import register as _ib_reg
            _ib_reg(self, "ib_reader")
        except Exception:
            pass

    # ══════════════════════════════════════════════════════════════════════
    # [2026-12-09 东哥定] 原 `is_us_night_session()` 一函数担两义，已拆开。
    #
    # 【为什么拆】旧函数名说「美股夜盘」，实际答的是「A股交易时段」：
    #   旧逻辑 = 北京 09:00–16:50（冬）/ 08:00–15:50（夏），即美东 20:00 起那段。
    #   当初这么写，是因为**没买 IB 订阅**、只有 EARLY 段免费给数据，
    #   过了那段必然零 tick，于是拿「夜盘」当开关把订阅掐掉。
    #   ⇒ 前提已全部消失：东哥 2026-12-09 19:07 已购 NYSE Network B（ARCA），
    #     且 IB 的时段模型也变了（见下），再叫「夜盘」会误导后来人。
    #
    # 【新时段模型（东哥 2026-12-09 21:53 确认）】
    #   美东 20:00–21:00  = EARLY   （小交易所，即原 overnight/Blue Ocean）
    #   美东 21:00–20:00T+1 = 扩展时段
    #   两者首尾相接 ⇒ **24 小时连续**，中间没有空档。
    #   换算北京（冬令时 ET+13）：EARLY = 09:00–10:00，其余全属扩展时段。
    #   ⇒ 东哥的 09:15–15:05 正好跨 EARLY + 扩展，全覆盖。
    #
    # 【两个问题必须分开问】
    #   ① 我现在要不要美股实时价？  → is_a_share_session()（业务窗口）
    #   ② 美股现在在哪个段？        → us_session()（决定 exchange 参数）
    # ══════════════════════════════════════════════════════════════════════

    # [2026-12-15 东哥定] 8000 行情取价/订阅窗口：北京时间 08:00–17:00（本地分钟数）。
    #   放宽原因：日本交易所 09:00 开、香港交易所到 16:00 收，8000 看板要提前预热、
    #   延后收尾，故比 A 股套利窗口宽松。🔴 这是「行情展示窗口」，与另两个窗口互相独立：
    #     · 8001 下单门禁 trading_session_gate   = 09:15–15:05（禁止放宽，另仓）
    #     · 15:00 估值冻结/分钟采样（market_calendar.is_a_share_session） = 09:15–15:00（不动）
    #   三者口径不同是刻意设计，勿互相套用。
    _A_SHARE_OPEN = 8 * 60        # 08:00 预热（原 09:15）
    _A_SHARE_CLOSE = 17 * 60      # 17:00 收（原 15:05）

    def is_a_share_session(self):
        """现在是否处于 8000 需要美股实时价的行情窗口：工作日 北京 08:00–17:00。

        取代旧的 `is_us_night_session()`。它回答的是**业务问题**
        （看板在展示/预热 ⇒ 估值/对冲需要美股实时价），不是美股开盘状态。
        [2026-12-15 东哥定] 窗口从 09:15–15:05 放宽到 08:00–17:00，覆盖日经开盘前预热
        与港股收盘后收尾。🔴 8001 下单门禁(09:15–15:05) 与 15:00 估值冻结均**不依赖本函数**，
        放宽本窗口不会让 8001 在非交易时段下单，也不会推迟 15:00 冻结。

        [2026-12-11 东哥定] 盘后也要看估值：环境变量 `ARB_IB_EXTENDED=1` 时，
        工作日全天（含盘后/夜盘）都保持 IB 订阅与取价；周末/节假日仍关，避免
        周末零 tick 触发死订阅重订刷日志。默认 '0' 维持 08:00–17:00 窗口。
        —— 本函数是「订阅端(_polling_loop_inner)」与「取价端(market_data_service)」
           共用的唯一窗口判据。已购 ARCA + EARLY/扩展 24h 连续，"窗口外 tick
           恒为 0"的旧前提已失效。陈旧闸门(IB_STALE_SEC)仍在，冻价不会被当真价。
        """
        now = datetime.now()
        if os.environ.get('ARB_IB_EXTENDED', '0') == '1':
            return 0 <= now.weekday() <= 4  # 盘后扩展：工作日全天，周末仍关
        mins = now.hour * 60 + now.minute
        return (0 <= now.weekday() <= 4) and (self._A_SHARE_OPEN <= mins <= self._A_SHARE_CLOSE)

    def us_session(self):
        """美股当前时段：'EARLY' | 'EXTENDED'。

        EARLY    = 美东 20:00–21:00（小交易所/Blue Ocean），冬令时=北京 09:00–10:00，
                   夏令时=北京 08:00–09:00。行情订阅需 exchange='EARLY'。
        EXTENDED = 美东 21:00–20:00(T+1)，覆盖其余全部小时，行情订阅用**真实上市地**。
        """
        now = datetime.now()
        # 夏令时 3-11 月：美东 UTC-4，EARLY(20:00 ET)=北京 08:00；冬令时差 13h=北京 09:00
        early_hour = 8 if 3 <= now.month <= 11 else 9
        return 'EARLY' if now.hour == early_hour else 'EXTENDED'

    def is_us_night_session(self):
        """[已废弃 · 2026-12-09] 保留别名，语义已改为 A 股交易窗口。

        仅为兼容尚未迁移的调用方（如 market_data_service 的 hasattr 探测）。
        新代码请直接用 `is_a_share_session()` / `us_session()`。
        """
        return self.is_a_share_session()

    def _exchange_map(self):
        """symbol -> IB 真实上市地（ARCA / BATS / NASDAQ / NYSE）。

        [2026-12-09 21:35 东哥定·实测] 来源 = quote_permission.exchange，
        该列由 reqContractDetails 的 primaryExchange 灌入（IB 权威返回，非人工推断），
        灌库脚本 arbcore/database/seed_quote_permission.py。

        为什么要这张表：GLD 用 exchange=SMART 报 10168「请求的市场数据没有订阅」，
        同一时刻换成 ARCA 立刻拿到 bid 346.00 / ask 346.09。GLD 是 6 只基金的
        主标的/核心成分，靠 SMART 猜上市地等于整批基金取不到价。

        60s TTL 缓存：重跑 seed 脚本后无需重启 8000 即可生效。
        """
        now = time.time()
        cache = getattr(self, '_exch_cache', None)
        if cache and (now - cache[0]) < 60:
            return cache[1]
        m = {}
        try:
            import sqlite3
            from arbcore.database.db_manager import _resolve_db_path
            con = sqlite3.connect(_resolve_db_path(), timeout=5)
            try:
                for sym, exch in con.execute(
                        "SELECT symbol, exchange FROM quote_permission "
                        "WHERE asset_type='ETF' AND IFNULL(exchange,'')<>''"):
                    m[str(sym).upper()] = str(exch)
            finally:
                con.close()
        except Exception as e:
            logger.debug(f"[IB] 读 quote_permission.exchange 失败，回退 SMART：{e}")
        self._exch_cache = (now, m)
        return m

    def _pick_mkt_exchange(self, symbol=''):
        """行情订阅选 exchange。

        [AI-2026-12-07] EARLY 段（美东 20:00-21:00 = 冬令时北京 09:00-10:00 /
        夏令时北京 08:00-09:00）用 exchange=EARLY：实测 OVERNIGHT 被 10375 硬拒，
        该段只有 EARLY 拿得到真盘口。与订单路由的 SMART+includeEarly 是两套机制，勿混。

        [2026-12-09 21:35 东哥定] 非 EARLY 段**不再返回 SMART**，改按标的真实上市地
        （quote_permission.exchange）。实测 SMART 对 GLD 报 10168 拿不到数据，
        而 ARCA 正常；SMART 的跨市场路由假设在这里是错的。
        表里没有该标的时回退 SMART（保持旧行为，不至于取不到价）。

        ⚠️ EARLY 段（北京 09:00–10:00）仍返回 "EARLY" —— 该段是 IB 的小交易所
        （原 overnight / Blue Ocean），行情要用 exchange="EARLY" 才拿得到。
        [2026-12-15 09:16 实测·已坐实] 买了 Network B 后 EARLY 段**仍只能用 EARLY**：
        INDA/GLD/XOP/SPY/QQQ 用 EARLY 全拿到真盘口；改用真实上市地 ARCA/BATS
        只回 last、bid/ask=-1，QQQ@NASDAQ 报 10089。⇒ EARLY 段不要改成真实上市地。
        真实上市地只在 10:00 后的 DAY 段有效。详见 docs/207_a F 节。
        """
        if self.us_session() == 'EARLY':
            return "EARLY"
        exch = self._exchange_map().get(str(symbol or '').upper(), '')
        return exch or "SMART"

    def _get_next_req_id(self):
        self.req_id_counter += 1
        return self.req_id_counter

    def connect_to_ib(self):
        if self.disabled:
            logger.debug("[IB] 已禁用，跳过连接")
            return False
        with self._conn_lock:
            target_port = self.target_ports[self.current_port_index]
            print(f"[IBReader] 尝试连接 IB Gateway/TWS (端口: {target_port}, ClientId: {self.client_id})...")
            self.next_order_id = None  # [AI-2026-07-02] 每次新连接重置订单ID
            try:
                self.connect("127.0.0.1", target_port, clientId=self.client_id)
                api_thread = threading.Thread(target=self.run, daemon=True)
                api_thread.start()
                time.sleep(2)
                if self.isConnected():
                    self.connected = True
                    self._need_reconnect = False
                    self._need_disconnect = False
                    self.retry_delay = 1.0
                    self.connection_ready = False   # [AI-2026-08-06] 重置，等 2104/2106 或保护超时
                    self.connect_time = time.time()
                    try:
                        from arbcore.utils.ib_conn_registry import register as _ib_reg
                        _ib_reg(self, "ib_reader")
                    except Exception:
                        pass
                    print(f"[IBReader] [OK] 连接成功 (端口: {target_port})")
                    return True
                else:
                    print(f"[IBReader] [ERROR] 连接失败 (端口: {target_port})")
                    self.disconnect()
                    self.connected = False
                    self.current_port_index = (self.current_port_index + 1) % len(self.target_ports)
                    return False
            except Exception as e:
                print(f"[IBReader] [ERROR] 连接异常 (端口: {target_port}): {e}")
                self.disconnect()
                self.connected = False
                self.current_port_index = (self.current_port_index + 1) % len(self.target_ports)
                return False

    def disconnect_from_ib(self):
        # [AI-2026-08-05] 修复僵尸socket：无条件调用 disconnect()，不再依赖 isConnected() 判断。
        # isConnected()可能返回False但TCP socket仍alive（EReader线程崩溃后的僵尸状态），
        # 此时不断开旧socket则reconnect()时IB Gateway因重复ClientId拒绝新连接(Error 326)，
        # 导致3次重连全部失败。ibapi disconnect()内部检查socket非None才关闭，安全调用。
        with self._conn_lock:
            try:
                self.disconnect()
                self.connected = False
                self.prices = {}  # [AI-2026-07-15] 断连时清除缓存价格，避免前端误判为 Ready
                self.last_update_time = None
                time.sleep(1)  # 给 TCP FIN 包传播到 TWS/Gateway 的时间，防止进程立即退出导致连接残留
                logger.info("[IB] 已断开与 Gateway 的连接")
            except Exception as e:
                logger.warning(f"[IB] 断开连接异常(自愈不影响重连): {e}")
            finally:
                # [AI-2026-08-03] 断连清空心跳时间戳，重连后看门狗从零计时，避免误判"已连接无数据"
                self.last_tick_time = {}
                # [AI-2026-08-04] 断连清空订阅池(mkt/symbol req_ids)，放 finally 确保 self.disconnect() 抛异常(EReader崩溃后常见)时也清空，
                # 任何重连路径(含 excepthook 自愈)都会重新 reqMktData，避免旧 ReqId 残留导致重连后不重新订阅、收不到 tick。
                self.mkt_req_ids.clear()
                self.symbol_req_ids.clear()
                self.connection_ready = False   # [AI-2026-08-06] 断连后需重新等行情农场就绪
                self.subscribe_time.clear()
                self._dead_resub_count.clear()

    def fetch_prev_closes_once(self):
        """如果昨收数据为空，则尝试获取一次。"""
        if not self.connected or self.prev_closes:
            return

        # 🛡️ 核心修复：防止刚连上Socket但握手未完成时请求数据导致的 NoneType 比较崩溃
        if not self.serverVersion():
            return

        # 🛡️ 核心修复：增加 60 秒的冷却时间，防止因为取不到历史数据而频繁卡顿 API 5 秒
        current_time = time.time()
        if current_time - getattr(self, '_last_prev_close_attempt', 0) < 60:
            return
        self._last_prev_close_attempt = current_time

        print("[IBReader] 昨收数据为空，尝试获取一次...")
        current_prev_closes = {}
        req_ids = []
        for sym in self.symbols:
            req_id_prev = self._get_next_req_id()
            req_ids.append(req_id_prev)
            c_prev = Contract()
            c_prev.symbol = sym
            c_prev.secType = "IND" if sym == "VIX" else "STK"
            # [AI-2026-12-07 口径更新] API 228+(1053) 起 OVERNIGHT 被 10375 硬拒（历史订阅同样哑火）。
            # 实测历史快照用 EARLY：拿到最新昨收 344.22(date=12-06) 无错误；SMART/ARCA 报 2188 需额外订阅且返回 12-04 老数据。
            # 历史请求不受时段开关限制（EARLY 交易所盘后仍能答历史 bar），故固定 EARLY。
            c_prev.exchange = "CBOE" if sym == "VIX" else "EARLY"
            c_prev.currency = "USD"
            self.req_events[req_id_prev] = threading.Event()
            self.reqHistoricalData(req_id_prev, c_prev, "", "1 D", "1 day", "TRADES", 1, 1, False, [])
            # 🛡️ 增加微小延时，防止瞬间并发多个历史请求触发 IB 的 Pacing Violation (防刷限制)
            time.sleep(0.05)

        # 等待所有请求完成，最多15秒 (IB历史数据服务器排队响应时可能较慢)
        start_time = time.time()
        while not all(self.req_events.get(req_id, threading.Event()).is_set() for req_id in req_ids) and (time.time() - start_time < 15):
            time.sleep(0.1)

        for req_id, sym in zip(req_ids, self.symbols):
             prev_close_bar = self.req_data.get(req_id)
             if prev_close_bar: current_prev_closes[sym] = prev_close_bar
             
        if current_prev_closes:
            self.prev_closes = current_prev_closes
            print(f"[IBReader] [INFO] 已获取昨日收盘价: " + ", ".join([f"{k}=${v:.2f}" for k, v in self.prev_closes.items()]))
        else:
            # 🛡️ 核心修复：如果获取失败，直接填入占位符，
            # 让 self.prev_closes 不再为空，从而彻底掐断无限重试的死循环，还控制台清净！
            print("[IBReader] [WARNING] 未能获取到昨日收盘价(可能是并发超限、超时或非交易日无数据)。已终止重试。")
            self.prev_closes = {sym: 0.0 for sym in self.symbols}

    def start_polling(self):
        # [AI-2026-08-02] 防重入：若轮询线程已在运行则跳过，避免强制重连时新旧线程叠加
        if self.running and self.polling_thread and self.polling_thread.is_alive():
            logger.debug("[IB] 轮询线程已在运行，跳过重复启动")
            return
        if not self.running:
            self.running = True
            self.polling_thread = threading.Thread(target=self._polling_loop, daemon=True)
            self.polling_thread.start()
            print("[IBReader] 启动 IB 后台轮询线程")
        # [AI-2026-08-02] 陈旧数据看门狗随轮询一同启动（独立线程，避免自 join 死锁）
        if not self._stale_watchdog_running:
            self._stale_watchdog_running = True
            self._stale_watchdog_thread = threading.Thread(target=self._stale_watchdog_loop, daemon=True)
            self._stale_watchdog_thread.start()

    def stop_polling(self):
        self.running = False
        if self.polling_thread:
            self.polling_thread.join(timeout=5)
        # [AI-2026-08-02] 停止看门狗；若在看门狗线程内调用则不自 join（防死锁）
        self._stale_watchdog_running = False
        if self._stale_watchdog_thread and threading.current_thread() is not self._stale_watchdog_thread:
            self._stale_watchdog_thread.join(timeout=5)
            self._stale_watchdog_thread = None

    def _stale_watchdog_loop(self):
        """[AI-2026-08-02] 陈旧数据强制重连看门狗（独立线程，避免与轮询线程相互 join 死锁）

        唯一触发条件（满足才动作）：
          - self.connected / EClient.isConnected() 为假（连接确实断了）
            且当前处于 A 股交易窗口 is_a_share_session()（原「夜盘」判据，2026-12-09 更正）
          → 自动重连（自愈隔夜/盘中掉线）。

        [AI-2026-08-07] 移除原"情况A：已连接但停滞600s强制断开重连"分支。
          理由：① "连着但零tick"多为农场切换/低流动性/订阅待激活，IB会自行恢复，
                不等于连接死了；② 强制拆连接引发 client_id 互踢(Error326)与订阅竞态，
                且 stop_polling() 把看门狗自己关掉、reconnect() 失败分支不重启看门狗→
                看门狗永久自杀（2026-08-07 实测 10:22 后静默死）。
          连接存活但无 tick 已由订阅级"死订阅重订"负责，无需拆连接。
          红线约束（disconnect_from_ib/reconnect）在 Job1 自动重连时同样严守：
          - 即时停用开关：环境变量 ARB_IB_STALE_GUARD=0 可不经改代码关闭本看门狗。
        """
        # [2026-12-09 东哥定·最终版] 全局开关 IB_QUOTE_ENABLED 已**删除**。
        #   行情要不要订阅，不再由一个全局布尔决定，而是逐标的由库表
        #   `quote_permission.route` 决定（前端「主标的取源」单选）。
        #   下面这句只保留环境变量级的应急刹车，默认开。
        if os.environ.get('ARB_IB_STALE_GUARD', '1') == '0':
            self._stale_watchdog_running = False
            logger.info("[IB] 陈旧数据看门狗已被环境变量 ARB_IB_STALE_GUARD=0 禁用")
            return
        while self._stale_watchdog_running:
            time.sleep(30)
            try:
                # [2026-12-25 修] 先消费 EReader 回调线程异步投递的断连/重连请求：
                # 原实现包在 `if self.connected and isConnected() and is_a_share_session():` 内，
                # 但 error(504/1100) 置位 _need_disconnect 前已将 self.connected 置 False，导致该分支永远不执行。
                if getattr(self, '_need_disconnect', False):
                    self._need_disconnect = False
                    self.disconnect_from_ib()
                    continue
                if getattr(self, '_need_reconnect', False):
                    self._need_reconnect = False
                    try:
                        ok, msg = self.reconnect()
                        logger.info(f"[IB] 异步自愈重连结果: ok={ok} {msg}")
                    except Exception as e:
                        logger.warning(f"[IB] 异步自愈重连异常: {e}")
                    continue
                # [AI-2026-08-05] 情况B：连接彻底断了(非"连着无tick")。隔夜数据农场掉线后，
                # self.connected 变 False，原逻辑直接 continue 跳过 → 需手动点IB按钮。
                # 改为：夜盘时段 + 未连接 + 冷却已过 → 自动重连，实现"隔夜断连早上自愈"。
                if (not self.connected or not self.isConnected()) and self.is_a_share_session():
                    now_ts = time.time()
                    if now_ts - self._last_auto_reconnect < self.auto_reconnect_cooldown:
                        continue
                    self._last_auto_reconnect = now_ts
                    logger.info("[IB] 看门狗：检测到未连接且处于 A 股交易窗口，尝试自动重连(自愈断连)")
                    try:
                        # reconnect() 内含 disconnect_from_ib()(已修僵尸socket) + 重订阅；
                        # 若 IB Gateway 已恢复则成功，否则失败(下个冷却周期再试)。
                        ok, msg = self.reconnect()
                        if ok:
                            logger.info(f"[IB] 看门狗自动重连成功: {msg}")
                        else:
                            logger.warning(f"[IB] 看门狗自动重连暂未成功(IB Gateway可能未启动): {msg}")
                    except Exception as e:
                        logger.warning(f"[IB] 看门狗自动重连异常: {e}")
                    continue
                # [AI-2026-08-07] 情况A（连着但停滞→强制断开重连）已移除：见函数 docstring。
                # 连接存活但无 tick 交给订阅级"死订阅重订"处理，看门狗只负责真断自愈。
                # 此处 fall-through 到循环顶部 30s 后再次判定，不执行任何拆连接动作。
                #
                # [AI-2026-09-15] 补充：若连接存活但零 tick 超过阈值，用 subscribe_time 最早
                # 订阅时间 fallback（last_tick_time 为空时 min() 会崩溃）。
                if self.connected and self.isConnected() and self.is_a_share_session():
                    now_ts = time.time()
                    # 仅当「整条连接」全部标的都无 tick 才判陈旧（用 max，不用 min，防冷门标的误清全池）
                    if self.last_tick_time:
                        oldest_tick = max(self.last_tick_time.values())
                    elif self.subscribe_time:
                        # fallback：last_tick_time 为空（零 tick），用最早订阅时间
                        oldest_tick = min(self.subscribe_time.values())
                    else:
                        oldest_tick = 0
                    if oldest_tick > 0 and (now_ts - oldest_tick) > self.stale_reconnect_threshold:
                        if now_ts - self._last_forced_reconnect > self.stale_reconnect_cooldown:
                            self._last_forced_reconnect = now_ts
                            logger.warning(
                                f"[IB] 陈旧数据看门狗触发：已连接但零 tick 持续 {int(now_ts-oldest_tick)}s "
                                f"(超过 {self.stale_reconnect_threshold}s)，尝试 reconnect() 自愈")
                            try:
                                ok, msg = self.reconnect()
                                if ok:
                                    logger.info(f"[IB] 陈旧看门狗重连成功: {msg}")
                                else:
                                    logger.warning(f"[IB] 陈旧看门狗重连失败: {msg}")
                            except Exception as e:
                                logger.warning(f"[IB] 陈旧看门狗重连异常: {e}")
            except Exception as e:
                logger.warning(f"[IB] 看门狗循环异常: {e}")

    def _polling_loop(self):
        # [AI-2026-08-03] 外层 try/except 防线程意外退出后 self.running 卡在 True 导致 start_polling 防重入误判
        try:
            self._polling_loop_inner()
        except Exception as e:
            logger.error(f"[IB] 轮询线程异常退出: {e}", exc_info=True)
            self.running = False

    def _polling_loop_inner(self):
        while self.running:
            # 兼容原有的 YAML 动态读取，并且优先支持从数据库加载白名单
            try:
                # [V7.3] IB 只订阅核心套利标的，不拉取全量 SYMBOL_SOURCE_MAP
                # [2026-12-09 东哥定] 名单来源从 YAML `ib_core_symbols` 改为库表
                #   `quote_permission.route='IB'`（前端「主标的取源」单选写这一列）。
                from arbcore.config.source_routing import get_ib_route_symbols
                new_symbols = list(get_ib_route_symbols())
                # [AI-2026-08-06] 仅当标的列表变化时才打印，避免每 5s 轮询循环反复刷屏
                if new_symbols != getattr(self, '_last_printed_symbols', None):
                    self._last_printed_symbols = new_symbols
                    print(f"[IBReader] 核心套利标的: {new_symbols} ({len(new_symbols)} 只)")
                self.symbols = new_symbols
            except Exception as e:
                # [AI-2026-09-22] 不再在此硬编码默认标的：旧写死 7 只（GLD/USO/XOP/SLV/SPY/QQQ/INDA），
                # 而 yaml `ib_core_symbols` 已增至 12 只 → 越用越偏，且构成第二份真相源。
                # 载入失败时保持上一次成功值不变（首次失败则沿用 __init__ 初值），5s 后下一轮自愈。
                print(f"[IBReader] 加载核心套利标的异常: {e}，保持上一次标的集（{len(self.symbols)} 只）")
            
            if not self.connected:
                # [AI-2026-08-28] 防抖：excepthook 刚处理完 disconnect，等待 2s 让旧 socket 释放
                # 否则 polling_loop 立即重连会创建双重 socket，导致 Error 326 重连失败
                if getattr(self, '_except_hook_set_disconnect', False):
                    self._except_hook_set_disconnect = False
                    logger.info("[IB] excepthook 已处理 disconnect，等待 2s 防抖后重试...")
                    time.sleep(2)
                print(f"[IBReader] 未连接，等待 {self.retry_delay:.1f}s 后重试...")
                if self.connect_to_ib():
                    self.retry_delay = 1.0
                    # 重连后清空订阅池，触发重新订阅
                    self.mkt_req_ids.clear()
                    self.symbol_req_ids.clear()
                else:
                    time.sleep(self.retry_delay)
                    self.retry_delay = min(self.retry_delay * 2, self.max_retry_delay)
                continue
            
            self.fetch_prev_closes_once()

            # [2026-12-09 东哥定] 全局开关 IB_QUOTE_ENABLED 已删除（见文件头）。
            #   行情订阅不再有「总闸」，逐标的由 quote_permission.route 决定：
            #   route='IB' 的标的进订阅池，其余走富途。要全停就前端把它们都点成富途。
            #   订阅池每轮（5s）重新读一次 route 缓存（source_routing 内部 60s TTL），
            #   所以东哥点完单选最多 60 秒自动生效，不用重启。

            # [2026-12-09 东哥定] 判据从「美股夜盘」改为「A 股交易窗口」。
            #   旧逻辑的初衷是「没买订阅、只有 EARLY 免费，过了就零 tick，不如掐掉」，
            #   前提已消失（已购 ARCA 行情、EARLY+扩展 24h 连续）。
            #   保留「窗口外取消订阅」本身仍有价值，但理由变了：
            #     · 窗口外 tick 恒为 0，留着只会让「死订阅重订」反复触发、刷日志；
            #     · 周末连推 0 tick 更明显（周五四 20:00 ET 收盘后到周日 21:00 才开）。
            #   ⇒ 语义 = 省资源 / 防误重订，**不再是**「没数据所以放弃」。
            in_window = self.is_a_share_session()

            if not in_window:
                self.prices, self.sources, self.last_update_time = {}, {}, datetime.now()
                # A 股窗口外：取消所有订阅以释放资源（见上注释，非「没订阅」）
                for req_id in list(self.mkt_req_ids.keys()):
                    self.cancelMktData(req_id)
                self.mkt_req_ids.clear()
                self.symbol_req_ids.clear()
                time.sleep(self.polling_interval * 2)  # 窗口外降低轮询频率
                continue

            # [AI-2026-08-06] 订阅门禁：未连接握手完成(行情农场 2104/2106 就绪)前不订阅，
            # 避免 IB 静默丢弃连接握手期过早发出的 reqMktData(竞态根因，近期回归)。
            # [AI-2026-08-19] 回退：恢复 30s 宽松兜底，不筛 usfarm/不拉 180s 硬超时(旧行为"先启IB立刻程序秒到"验证可行)
            if not self.connection_ready:
                if (time.time() - self.connect_time) > self.connection_ready_fallback:
                    self.connection_ready = True
                    logger.info(f"[IB] 订阅门禁兜底解除(连上 {self.connection_ready_fallback}s 未收到2104/2106则强制订阅)")
                else:
                    time.sleep(2)
                    continue

            for sym in self.symbols:
                # [AI-2026-12-15] 跨时段主动重订：Contract.exchange 在建订阅时写死，
                # us_session() 到点翻转(EARLY↔DAY)不会自动改。每轮比对"当前应有 exchange"
                # 与订阅时记录的值，不一致就 cancel 旧 ReqId + 清映射，让下面用新 exchange 重订。
                # 每天只在 09:00(→EARLY) 和 10:00(→真实上市地) 边界各触发一次，正常时段零开销。
                want_exch = "CBOE" if sym == "VIX" else self._pick_mkt_exchange(sym)
                if sym in self.symbol_req_ids and self.symbol_req_exchange.get(sym) != want_exch:
                    old_rid = self.symbol_req_ids.pop(sym)
                    self.mkt_req_ids.pop(old_rid, None)
                    self.symbol_req_exchange.pop(sym, None)
                    self.subscribe_time.pop(sym, None)
                    self.last_tick_time.pop(sym, None)      # 新 exchange 重新计时，不沿用旧时段 tick
                    self._dead_resub_count.pop(sym, None)   # 时段切换不算死订阅重订，计数清零
                    try:
                        self.cancelMktData(old_rid)
                    except Exception:
                        pass
                    logger.info(
                        f"[IB] {sym} 跨时段切换 exchange → {want_exch}，"
                        f"已取消旧 ReqId={old_rid}，本轮用新 exchange 重订")

                # 1. 建立并维持内存长连接订阅 (零违规风险)
                if sym not in self.symbol_req_ids:
                    req_id = self._get_next_req_id()
                    self.symbol_req_ids[sym] = req_id
                    self.mkt_req_ids[req_id] = sym
                    
                    c = Contract()
                    c.symbol = sym
                    c.secType = "IND" if sym == "VIX" else "STK"
                    # 实时订阅 exchange 由 _pick_mkt_exchange() 按当前时段选（见该函数 docstring）：
                    #   EARLY 段(冬令时北京 09:00-09:59) → "EARLY"（12-15 实测唯一可用）；
                    #   其余 DAY 段 → 真实上市地(ARCA/BATS/NASDAQ)，表缺才回退 SMART。
                    # VIX 是指数，固定 CBOE。不要在这里写死任何时段或 exchange。
                    c.exchange = want_exch  # 用循环开头算好的当前时段 exchange（跨时段重订同样走这里）
                    c.currency = "USD"
                    # snapshot=False 开启持续长连接推送
                    self.reqMktData(req_id, c, "", False, False, [])
                    self.sources[sym] = "订阅请求中..."
                    self.subscribe_time[sym] = time.time()  # [AI-2026-08-06] 记录订阅时刻(死订阅检测用)
                    self.symbol_req_exchange[sym] = want_exch  # [AI-2026-12-15] 记录本次订阅实际用的 exchange（跨时段比对基准）
                    # [AI-2026-08-03] 提升为 print 级别：用户需要看到订阅是否成功发出，debug 级别在控制台不可见
                    print(f"[IBReader] 已发起 {sym} 夜盘长连接订阅 (ReqId: {req_id}, exchange={want_exch})")

            # [AI-2026-08-06] 死订阅自愈：已订阅但超过 sub_dead_threshold 仍零 tick(连接健康)，
            # 取消并移除，让下一轮循环用新 ReqId 重订，无需整连。(last_tick_time 现仅在首 tick 打点)
            # ⚠️ 重订上限：连续 sub_dead_max_retries 次仍零 tick → 停止重订并告警"疑似 Gateway 侧推流僵死"，
            # 避免 cancel+重订无限循环(今日 13:13-13:22 实测 60s 阈值误伤触发 109 次，打断正常订阅并刷爆日志)。
            for sym in list(self.symbol_req_ids.keys()):
                st = self.subscribe_time.get(sym)
                if st is None:
                    continue
                if self.last_tick_time.get(sym) is None and (time.time() - st) > self.sub_dead_threshold:
                    cnt = self._dead_resub_count.get(sym, 0) + 1
                    if cnt > self.sub_dead_max_retries:
                        # [2026-12-07 东哥定] 未买 IB 行情订阅 ⇒ 零 tick 是预期行为，不是 Gateway 僵死。
                        # 旧逻辑每 5min 刷 ERROR + 反复 reconnect()（实测 27 次）纯属噪音：
                        # 没订阅就算重连 100 次也不会有 tick。改为：首次打一条 INFO + 置状态供看板顶部栏常驻提示，
                        # 之后静默、不再重连。收到任一真实 tick 自动清除状态（将来买了订阅会自愈）。
                        global IB_QUOTE_UNAVAILABLE
                        was_active = IB_QUOTE_UNAVAILABLE['active']
                        if sym not in IB_QUOTE_UNAVAILABLE['symbols']:
                            IB_QUOTE_UNAVAILABLE['symbols'].append(sym)
                        if not was_active:
                            from datetime import datetime as _dt
                            IB_QUOTE_UNAVAILABLE['active'] = True
                            IB_QUOTE_UNAVAILABLE['since'] = _dt.now().strftime('%Y-%m-%d %H:%M:%S')
                            logger.info(
                                f"[IB] {sym} 订阅 {int(time.time()-st)}s 零 tick（未买 IB 行情订阅，属预期）；"
                                f"已标记行情不可用，看板顶部栏提示；外盘价走富途。不再刷屏/反复重连。")
                        # 不再 cancel / reconnect：没订阅时折腾无效，且会打断正常标的
                        continue
                    self._dead_resub_count[sym] = cnt
                    rid = self.symbol_req_ids.pop(sym)
                    self.mkt_req_ids.pop(rid, None)
                    self.subscribe_time.pop(sym, None)
                    try:
                        self.cancelMktData(rid)
                    except Exception:
                        pass
                    logger.warning(f"[IB] 死订阅自愈: {sym} 订阅 {int(time.time()-st)}s 零 tick，已取消待重订(第{cnt}次)")

            # [AI-2026-08-03] 已彻底移除"历史 BID/TRADES 快照备用源"：东哥红线——任何时候都不写
            # 历史快照冒充实时盘口（bid=ask=last 单一值）。没有真实盘口时前端显示"等待数据"，
            # 由 stale 看门狗负责长连接零 tick 自愈重连。底层的 tickPrice/tickSize 会毫秒级更新字典，
            # 此处仅做短暂停留。
            time.sleep(5)

    def _try_connect_silent(self):
        """静默尝试连接 IB，最多 max_retries 次"""
        if self.disabled:
            return
        for attempt in range(1, self.max_retries + 1):
            try:
                if self.connect_to_ib():
                    logger.info(f"{'='*50}\n[IB] 连接成功 (第 {attempt} 次尝试)\n{'='*50}")
                    self.disabled = False
                    return
            except Exception as e:
                logger.debug(f"[IB] 连接尝试 {attempt}/{self.max_retries} 失败: {e}")
                time.sleep(1)
        logger.warning("[IB] 连接失败（已尝试 {} 次），已禁用 IB 读取器。如需启用，请点击页面顶部的'IB'标签重试。".format(self.max_retries))
        self.disabled = True
        self.connected = False
    
    def reconnect(self):
        """手动重连（供用户点击"IB"按钮时调用）"""
        # [V10.4] 已连接时原本直接 return(避免 Error 326)，但会丢失"连着无数据"的自愈机会。
        # [AI-2026-08-06] 改为清空订阅池触发 polling 循环立即重订(不重连 socket)，自愈死订阅/竞态：
        # 连着但零 tick 时点按钮也能救，不必重启 Gateway。
        if self.isConnected():
            logger.info("[IB] 已连接，清空订阅池以触发重订阅(自愈死订阅/竞态，不清 socket)")
            self.mkt_req_ids.clear()
            self.symbol_req_ids.clear()
            self.subscribe_time.clear()
            if not self.running:
                self.start_polling()
            return True, "IB 已连接，已触发重订阅"
        # [AI-2026-08-05] 修复：重连前先彻底断开旧连接（含僵尸TCP socket）。
        # isConnected()返回False时旧socket可能仍alive，不先断开则IB Gateway因重复
        # ClientId拒绝新连接(Error 326)，3次重连全失败。disconnect_from_ib()已改为
        # 无条件disconnect()，能关闭僵尸socket。
        self.disconnect_from_ib()
        logger.info("[IB] 用户手动触发重连...")
        self.disabled = False
        self.connected = False
        self.last_connect_time = 0
        self.current_port_index = 0
        self.next_order_id = None  # [AI-2026-07-02] 重连后重置订单ID，确保 reqIds 重新获取
        for attempt in range(1, self.max_retries + 1):
            try:
                if self.connect_to_ib():
                    logger.info(f"[IB] 手动重连成功 (第 {attempt} 次)")
                    self.disabled = False
                    # [AI-2026-08-04] 重连成功后清空订阅池，确保 polling_loop 重新 reqMktData 收到 tick；
                    # 否则旧 ReqId 残留会导致重连后跳过订阅、主看板实时估值仍空白（自愈重连假连接）。
                    self.mkt_req_ids.clear()
                    self.symbol_req_ids.clear()
                    # [AI-2026-07-02] 连接成功后立即启动轮询线程，不等前端请求懒加载
                    self.start_polling()
                    return True, f"IB 连接成功 (第 {attempt} 次尝试)"
            except Exception as e:
                logger.warning(f"[IB] 重连失败 (第 {attempt}/{self.max_retries} 次): {e}")
                time.sleep(1)
        self.disabled = True
        logger.warning("[IB] 手动重连失败（已尝试 {} 次），请检查 TWS/Gateway 是否运行".format(self.max_retries))
        return False, f"IB 重连失败（已尝试 {self.max_retries} 次），请确认 TWS/Gateway 已启动"
    
    def nextValidId(self, orderId: int):
        super().nextValidId(orderId)
        self.next_order_id = orderId
        print(f"[IBReader] [OK] 获取到下一个可用订单 ID: {orderId}")

    def error(self, reqId, *args):
        if len(args) >= 2:
            if isinstance(args[0], int) and args[0] > 1000000000:
                errorCode, errorString = args[1], (args[2] if len(args) > 2 else "")
            else:
                errorCode, errorString = args[0], args[1]
        else:
            return
        # 🤫 彻底屏蔽 10089(延时警告) 和 10346(持仓通道被TWS强制抢占警告)
        # [V10.11] 新增 502（连接被拒/端口不对）— 端口重试过程中的 502 是预期行为，不应触发断连
        # [AI-2026-08-06] 2104/2106=行情农场连接正常，是"可订阅"的就绪信号；收到即置 connection_ready
        # 解除订阅门禁(配合 connect_time 保护超时，防信号丢失永久不订阅)。
        # [AI-2026-08-19] 回退：任何 2104/2106 即就绪(不再解析农场名/筛 usfarm)——旧行为实测"先启IB立刻程序秒到"；
        # 严格等 usfarm 是把空窗拉到 180s 的退化，已废弃。
        if errorCode in [2104, 2106]:
            if not self.connection_ready:
                self.connection_ready = True
                logger.info("[IB] 行情农场就绪信号(2104/2106)，解除订阅门禁")
            return
        # [2026-12-25 治假成功] 若是本程序已发出订单的真实拒单/废单回执，记录并唤醒短窗确认等待
        if reqId in getattr(self, 'placed_order_ids', set()) and errorCode in (110, 200, 201, 202, 203, 321, 399, 10268, 10375):
            self.order_errors[int(reqId)] = {
                'code': int(errorCode), 'msg': str(errorString), 'ts': time.time()
            }
            _cur_st = self.order_status.get(int(reqId)) or {}
            if _cur_st.get('status') != 'Filled':
                self.order_status[int(reqId)] = {
                    'status': 'Rejected',
                    'filled': _cur_st.get('filled', 0),
                    'remaining': _cur_st.get('remaining', 0),
                    'avgFillPrice': _cur_st.get('avgFillPrice', 0),
                    'error_code': int(errorCode),
                    'error_msg': str(errorString),
                }
            _ack_ev = getattr(self, '_order_ack_events', {}).get(int(reqId))
            if _ack_ev is not None:
                _ack_ev.set()
            logger.critical(f"[IB] 🔴 订单被拒/报错 orderId={reqId} code={errorCode}: {errorString}")

        if errorCode in [200, 502, 2107, 2108, 2157, 2158, 10091, 10197, 10089, 10346]:
            return
            
        if errorCode in [2103, 2105]:
            now_ts = time.time()
            # [AI-2026-09-15] 记录农场断开时间，供后续判断是否需重连
            if errorCode == 2105:
                self._last_apachmds_disconnect = now_ts
            # 若农场断开超过阈值（180s）且距上次重连已冷却，触发自愈
            if getattr(self, '_last_apachmds_disconnect', 0) > 0:
                elapsed = now_ts - self._last_apachmds_disconnect
                if elapsed > 180 and now_ts - self._last_forced_reconnect > self.stale_reconnect_cooldown:
                    self._last_forced_reconnect = now_ts
                    self._need_reconnect = True  # 不在 EReader 回调线程内直接 reconnect，交给看门狗线程执行
                    logger.warning(
                        f"[IB] 农场断连 2105 持续 {int(elapsed)}s，已标记异步 reconnect() 自愈")
                else:
                    logger.warning(f"[IB] IB数据农场连接断开 (代码 {errorCode}): {errorString} "
                                   f"(已 {int(elapsed)}s，{180 - int(elapsed)}s 后触发自愈)")
            else:
                logger.warning(f"[IB] IB数据农场连接断开 (代码 {errorCode}): {errorString}")
            return

        # 智能诊断：拦截典型的“无行情订阅权限”错误码
        if errorCode in [354, 10090, 10167, 10168]:
            logger.info(f"[IB] 提示 (代码 {errorCode}): 您的账号无美股实时行情订阅权限，将无法显示实时盘口（前端显示等待数据），需检查 IB 行情订阅。")
            return

        # [AI-2026-09-03] 🔴 关键修复：1101/1102 = "连接已恢复"，是好消息，绝不能当故障处理！
        # 原实现把 1101/1102 与 504/1100 一并判为故障 → disconnect_from_ib()，造成死循环：
        #   断连重连成功 → Gateway 广播 1101/1102「已恢复」 → 程序又把自己拆掉 → 再重连 → 再拆…
        # 实测表现：日志里「2104 农场就绪」后 62ms 立刻「已断开」，12 个订阅永远来不及生效
        #   → 主看板美股盘口整列空。独立探针(不处理这些码)却能正常收到 tick，即为此证。
        if errorCode in [1101, 1102]:
            logger.info(f"[IB] 收到连接已恢复信号({errorCode})，保持订阅不变")
            if not self.connected:
                self.connected = True
            return

        # [AI-2026-09-03] 错误码必须进日志：原实现用 print 输出，不进日志文件，
        # 导致每次断连都只能看到「已断开」而看不到原因（诊断盲区），无法定性。
        logger.warning(f"[IB] Error {errorCode} (ReqId: {reqId}): {errorString}")

        # 🛡️ 核心修复：如果一个同步请求(如历史数据)发生错误，必须设置其Event，否则主线程会卡死
        if reqId in self.req_events:
            logger.info(f"[IB] 提示: 请求 {reqId} 发生错误，已解除其等待锁。")
            self.req_events[reqId].set()

        # 只有真·断连才重连：504=Not connected(请求发到死socket)、1100=与TWS连接丢失
        # 不在 EReader 回调线程内直接 sleep/disconnect，只置标志交由看门狗/轮询线程清理重连
        if errorCode in [504, 1100]:
            logger.warning(f"[IB] 检测到连接中断(代码 {errorCode})，已标记异步断开并自愈重连")
            self.connected = False
            self._need_disconnect = True
            self.mkt_req_ids.clear()
            self.symbol_req_ids.clear()

    def tickPrice(self, reqId, tickType, price, attrib):
        # 🛡️ 核心修复：兼容新版 IBAPI，将 Decimal 强转为 float，防止后续 JSON 序列化崩溃
        try:
            price = float(price)
        except Exception:
            pass
        if price > 0:
            sym = self.mkt_req_ids.get(reqId)
            if sym:
                if sym not in self.prices or not isinstance(self.prices[sym], dict):
                    self.prices[sym] = {'bid': 0.0, 'ask': 0.0, 'last': 0.0, 'bid_size': 0, 'ask_size': 0}
                
                # 💡 只要长连接有任何跳动，都喂一口看门狗，重置30秒倒计时
                if tickType in [1, 2, 4, 66, 67, 68]:
                    self.last_tick_time[sym] = time.time()
                    # [AI-2026-08-06] 收到真实 tick → 清零该 symbol 的连续重订计数(死订阅自愈恢复正常)
                    self._dead_resub_count.pop(sym, None)
                    # [2026-12-07] 收到真实 tick → 清除「IB 行情未订阅」状态（将来买了订阅自动摘掉提示）
                    if IB_QUOTE_UNAVAILABLE['active']:
                        IB_QUOTE_UNAVAILABLE['active'] = False
                        IB_QUOTE_UNAVAILABLE['symbols'] = []
                        IB_QUOTE_UNAVAILABLE['since'] = ''
                        logger.info("[IB] 收到真实 tick，已清除「行情未订阅」提示")
                
                # 实时价格类型映射
                tick_names = {
                    1: "Bid(实时买一)", 2: "Ask(实时卖一)", 4: "Last(实时最新)",
                    66: "Bid(延迟买一)", 67: "Ask(延迟卖一)", 68: "Last(延迟最新)"
                }
                
                if tickType in [1, 66]: # Bid
                    self.prices[sym]['bid'] = price
                    self.sources[sym] = "长连接"
                elif tickType in [2, 67]: # Ask
                    self.prices[sym]['ask'] = price
                elif tickType in [4, 68]: # [AI-2026-08-03] Last 仅写入 last，绝不回填 bid/ask。
                    # 长连接未推盘口(bid==0)时只保留 last，不把成交价伪装成买一卖一（违反 014 红线11）
                    self.prices[sym]['last'] = price
                
                self.last_update_time = datetime.now()
                
                # 触发外部传入的回调函数，将实时数据传给外层环境(如 Flask/Socket)
                if tickType in tick_names and self.on_price_update:
                    now_str = datetime.now().strftime('%H:%M:%S.%f')[:-3]
                    self.on_price_update({
                        'symbol': sym,
                        'price': price,
                        'tickType': tickType,
                        'tickName': tick_names[tickType],
                        'timestamp': now_str,
                        'prices': self.prices
                    })
            else:
                if tickType in [1, 66]:
                    self.req_data[reqId] = price
                    if reqId in self.req_events: self.req_events[reqId].set()

    def tickSize(self, reqId, tickType, size):
        """接收 IB 推送的盘口挂单数量"""
        # 🛡️ 核心修复：兼容新版 IBAPI，将 Decimal 强转为 float/int，防止 JSON 序列化报错
        try:
            size = float(size)
        except Exception:
            pass
        sym = self.mkt_req_ids.get(reqId)
        if sym:
            if sym not in self.prices or not isinstance(self.prices[sym], dict):
                self.prices[sym] = {'bid': 0.0, 'ask': 0.0, 'last': 0.0, 'bid_size': 0, 'ask_size': 0}
                
            # 💡 只要长连接有任何跳动，都喂一口看门狗，防止被断线判定
            if tickType in [0, 3, 5, 69, 70, 71]:
                self.last_tick_time[sym] = time.time()
                # [AI-2026-08-06] 收到真实 tick → 清零该 symbol 的连续重订计数(死订阅自愈恢复正常)
                self._dead_resub_count.pop(sym, None)
                # [2026-12-07] 收到真实 tick → 清除「IB 行情未订阅」状态
                if IB_QUOTE_UNAVAILABLE['active']:
                    IB_QUOTE_UNAVAILABLE['active'] = False
                    IB_QUOTE_UNAVAILABLE['symbols'] = []
                    IB_QUOTE_UNAVAILABLE['since'] = ''
                
            tick_names = {
                0: "BidSize(买一量)", 3: "AskSize(卖一量)", 5: "LastSize(最新量)",
                69: "BidSize(延迟买一量)", 70: "AskSize(延迟卖一量)", 71: "LastSize(延迟最新量)"
            }
            
            if tickType in [0, 69]: # 买盘数量
                self.prices[sym]['bid_size'] = size
            elif tickType in [3, 70]: # 卖盘数量
                self.prices[sym]['ask_size'] = size
                
            self.last_update_time = datetime.now()
            
            # 同样推送给后端的 Socket 回调，保持 Web 端的极速更新
            if tickType in tick_names and self.on_price_update:
                now_str = datetime.now().strftime('%H:%M:%S.%f')[:-3]
                self.on_price_update({
                    'symbol': sym,
                    'size': size,
                    'tickType': tickType,
                    'tickName': tick_names[tickType],
                    'timestamp': now_str,
                    'prices': self.prices
                })

    def historicalData(self, reqId, bar):
        # 🛡️ 核心修复：兼容新版 IBAPI，将昨收盘价强转为 float，防止 JSON 序列化报 500 错误
        try:
            self.req_data[reqId] = float(bar.close)
        except Exception:
            self.req_data[reqId] = bar.close

    def historicalDataEnd(self, reqId, start, end):
        if reqId in self.req_events: self.req_events[reqId].set()

    def place_us_order(self, symbol, action, quantity, price, confirm_timeout: float = 0.0):
        """核心恢复：IB 盈透盘前夜盘下单指令发送"""
        if not self.isConnected():
            return False, "IB 未连接", None
            
        if self.next_order_id is None:
            self.reqIds(-1)
            for _ in range(10):
                if self.next_order_id is not None: break
                time.sleep(0.1)
                
        if self.next_order_id is None:
            return False, "无法获取有效订单 ID，请检查 TWS 是否开启了 '只读API' 限制", None
            
        contract = Contract()
        contract.symbol = symbol
        contract.secType = "STK"
        
        # 🛡️ 智能追加 Primary Exchange (主交易所)
        # 直接路由时，如果没有 primaryExchange，极易被系统当作歧义合约而瞬间拒单 (Error 201)
        primary_map = {"QQQ": "NASDAQ", "SPY": "ARCA", "GLD": "ARCA", "USO": "ARCA", "XOP": "ARCA", "XBI": "ARCA", "SLV": "ARCA"}
        # [AI-2026-12-04] 23×5 路由切换：夜盘由 OVERNIGHT(直路由) 改为 SMART(智能路由)，
        # primaryExchange 恢复对全部时段设置——19.4 实证手机 APP 走 SMART(带主交易所)能成交。
        if symbol in primary_map:
            contract.primaryExchange = primary_map[symbol]

        # [AI-2026-12-04] 12-06 23×5：OVERNIGHT 交易所 02:00 ET 后停用，统一改 SMART。
        # 官方正解 = SMART + includeEarly=True（覆盖 EARLY+extended 全天）；
        # 单用 exchange="EARLY" 只覆盖 20:00-21:00 ET 1 小时，覆盖不到 extended 段会漏对冲→裸多敞口。
        # includeEarly 在下方 order 构造处按夜盘设置；outsideRth=True 保留（覆盖 extended）。
        contract.exchange = "SMART"
        print("[IBReader] 智能路由: 统一使用 SMART（12-06 23×5，夜盘配 includeEarly）")
        contract.currency = "USD"
        
        order = Order()
        order.action = action # 'BUY' 或 'SELL'
        
        # 🛡️ 核心修复：API卖空指令的正确姿势。Gateway 不会像 TWS 界面那样自动转换，必须显式声明融券来源
        if action == "SELL":
            order.shortSaleSlot = 1
            
        order.orderType = "LMT"
        order.totalQuantity = float(quantity)
        order.lmtPrice = float(price)
        order.tif = "DAY"
        order.outsideRth = True # 允许盘外交易（extended 段仍需；官方仅禁"直接 exchange=EARLY"单带此标志，我们走 SMART 不受限）
        # [2026-12-09 东哥定] includeEarly **恒 True**，不再按时间切。
        #
        # 历史：原按 is_us_night_session() 判断（北京 09:00–16:50 才开），理由是
        #   「非夜盘=常规盘，SMART 本来就覆盖 RTH，不需要 EARLY 段」。
        #
        # 改因（东哥 2026-12-09 21:53 确认的时段模型）：
        #   EARLY   = 美东 20:00–21:00（小交易所/Blue Ocean）
        #   扩展时段 = 美东 21:00–20:00(T+1)
        #   两者首尾相接 ⇒ 24h 连续。IB 官方给出的正解就是
        #   `Contract.exchange="SMART"` + `Order.includeEarly=True` 覆盖全天
        #   （见 2026-12-09 IB 邮件「Extended trading hours are now 21:00-20:00 (T+1)」，
        #    并注明 EARLY 专用功能需 TWS API 10.53.01 / client 228+；本项目 ibapi=1053.1 已满足）。
        #   ⇒ 恒 True 后任何时刻下单都覆盖 EARLY + 扩展，不必再判断时段。
        #   ⚠️ 待验证：SMART + includeEarly + outsideRth 三者同开能否被 IB 受理 ——
        #      用 backend/tests/test_ib_includeearly_alltime.py（paper 4002）验，东哥定明天测。
        order.includeEarly = True
        # [AI-2026-07-02] 显式清零 EtradeOnly，防部分 TWS/Gateway 版本拒单 (Error 10268)
        order.eTradeOnly = False
        order.firmQuoteOnly = False
        
        ack_ev = threading.Event() if confirm_timeout and confirm_timeout > 0 else None
        with self._order_id_lock:
            order_id = self.next_order_id
            self.placed_order_ids.add(order_id)
            if ack_ev is not None:
                self._order_ack_events[order_id] = ack_ev
            self.placeOrder(order_id, contract, order)
            self.next_order_id += 1 # 内部自增以便连续下单

        # [2026-12-25 治假成功] 可选短窗回执确认（默认 0.0 兼容旧调用，传入 >0 时等待 Submitted/Filled 或拒单）
        if ack_ev is not None:
            try:
                ack_ev.wait(timeout=float(confirm_timeout))
            finally:
                self._order_ack_events.pop(order_id, None)
            err = self.order_errors.get(order_id)
            if err:
                return False, f"IB 拒单({err['code']}): {err['msg']}", order_id
            st = self.order_status.get(order_id) or {}
            status_str = str(st.get('status') or '')
            if status_str in ('Rejected', 'Inactive', 'Cancelled', 'ApiCancelled'):
                return False, f"IB 订单未生效({status_str}): {st.get('error_msg') or action + ' ' + symbol}", order_id
            if status_str in ('Submitted', 'PreSubmitted', 'Filled'):
                return True, f"IB 已受理({status_str}): {action} {quantity}股 {symbol} @ {price} (路由: {contract.exchange})", order_id
            return True, f"指令已发送(待回执超时 {confirm_timeout}s，请核对 IB APP): {action} {quantity}股 {symbol} @ {price} (路由: {contract.exchange})", order_id

        return True, f"指令已发送: {action} {quantity}股 {symbol} @ {price} (路由: {contract.exchange})", order_id

    def cancel_all_orders(self):
        """精准撤单：只撤销本程序沙盘发出的订单，绝不误伤手机APP挂的单"""
        if not self.isConnected():
            return False, "IB 未连接"
        try:
            import inspect
            sig = inspect.signature(self.cancelOrder)
            
            # 仅精准撤销本程序下发的活动订单，对手机APP手动单秋毫无犯
            for oid in list(self.placed_order_ids):
                if 'orderCancel' in sig.parameters:
                    try:
                        from ibapi.order_cancel import OrderCancel
                        self.cancelOrder(oid, OrderCancel())
                    except ImportError:
                        self.cancelOrder(oid, None)
                elif 'manualOrderCancelTime' in sig.parameters:
                    self.cancelOrder(oid, "")
                else:
                    self.cancelOrder(oid)
                    
            self.placed_order_ids.clear()
            return True, "沙盘挂单已精准撤销 (您的手机手动MOC单不受影响)"
        except Exception as e:
            return False, f"撤单异常: {str(e)}"

    def cancel_order(self, order_id):
        """[2026-12-11 东哥定] 单笔精准撤单：只撤本程序自己发出的单，绝不碰手机 APP 手动单。

        用途：`ib_first` 改成「GLD 挂目标价等成交」后，LOF 卖一价变动需撤旧单、按新目标价重挂。
        安全闸：orderId 必须在本程序 `placed_order_ids` 里，否则拒绝（防误撤人工单）。
        ⚠️ 本方法只发撤单指令，**不判断是否撤成**；调用方必须查 order_status 到
           Cancelled/ApiCancelled 后才能重挂，否则会双份空单。
        """
        if not self.isConnected():
            return False, "IB 未连接"
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return False, f"非法 orderId: {order_id}"
        if oid not in self.placed_order_ids:
            return False, f"orderId {oid} 不在本程序下单记录内，拒绝撤单（防误撤手动单）"
        try:
            import inspect
            sig = inspect.signature(self.cancelOrder)
            if 'orderCancel' in sig.parameters:
                try:
                    from ibapi.order_cancel import OrderCancel
                    self.cancelOrder(oid, OrderCancel())
                except ImportError:
                    self.cancelOrder(oid, None)
            elif 'manualOrderCancelTime' in sig.parameters:
                self.cancelOrder(oid, "")
            else:
                self.cancelOrder(oid)
            self.placed_order_ids.discard(oid)
            logger.info(f"[IBReader] 单笔撤单指令已发送 orderId={oid}")
            return True, f"撤单指令已发送 orderId={oid}"
        except Exception as e:
            return False, f"撤单异常: {str(e)}"

    def get_order_state(self, order_id):
        """[2026-12-11] 查本程序某笔单的最新状态（orderStatus 回调缓存）。
        返回 dict 或 None；None = 尚未收到任何回执（不是"未成交"，调用方必须 fail-closed）。"""
        try:
            return self.order_status.get(int(order_id))
        except (TypeError, ValueError):
            return None

    def get_order_error(self, order_id):
        """[2026-12-25] 查本程序某笔单的异步拒单错误（{code, msg, ts} 或 None）。"""
        try:
            return self.order_errors.get(int(order_id))
        except (TypeError, ValueError):
            return None

    # ── [AI-2026-08-15] 成交回执回调：精确每笔部分成交，取代持仓 delta 推断 ──
    def execDetails(self, reqId, contract, execution):
        """每笔成交回执(symbol/side/shares/price/orderId)。
        [AI-2026-08-15] 按 reqId 隔离：历史查询(reqId 在 _history_req_ids)只收集进 buffer，
        绝不喂 on_ib_fill；实时成交(IB 广播 reqId=-1)走原逻辑喂 monitor 对冲。"""
        try:
            symbol = getattr(contract, 'symbol', None)
            order_id = getattr(execution, 'orderId', None)
            side = getattr(execution, 'side', None)      # 'BOT' / 'SLD'
            shares = float(getattr(execution, 'shares', 0) or 0)
            price = float(getattr(execution, 'price', 0) or 0)
            # [AI-2026-08-15] 历史查询回执：仅收集进流水 buffer，绝不触发 monitor 对冲
            if reqId in getattr(self, '_history_req_ids', set()):
                self._history_buffer.append({
                    'exec_id': getattr(execution, 'execId', None),
                    'order_id': order_id,
                    'symbol': symbol,
                    'side': side,
                    'shares': shares,
                    'price': price,
                    'trade_time': getattr(execution, 'time', None),
                    'account': getattr(execution, 'acctNumber', None) or getattr(execution, 'acctId', None),
                    'commission': None,
                    'currency': None,
                })
                logger.info(f"[IBReader] 📜 历史成交收集: {side} {shares} {symbol} @ {price} execId={getattr(execution, 'execId', None)}")
                return
            logger.info(f"[IBReader] ⚡ execDetails: {side} {shares} {symbol} @ {price} orderId={order_id}")
            cb = getattr(self, 'on_ib_fill', None)
            if callable(cb):
                cb(order_id, symbol, side, shares, price)
        except Exception as e:
            logger.warning(f"[IBReader] execDetails 解析异常: {e}")

    # ── [AI-2026-08-15] 历史成交查询（reqExecutions）：手动触发拉取过去 N 天真实成交 ──
    def execDetailsEnd(self, reqId):
        """历史查询结束标记：置位 Event 唤醒 fetch_executions 的等待。"""
        if reqId in getattr(self, '_history_req_ids', set()):
            if self._history_event:
                self._history_event.set()
            logger.info(f"[IBReader] ✅ 历史成交查询结束 reqId={reqId} (共 {len(self._history_buffer)} 笔)")

    def commissionReport(self, commissionReport):
        """手续费回执（老版 ibapi）：按 execId 关联回填到历史成交 buffer。"""
        self._apply_commission_report(
            getattr(commissionReport, 'execId', None),
            getattr(commissionReport, 'commission', 0),
            getattr(commissionReport, 'currency', None),
        )

    def commissionAndFeesReport(self, commissionAndFeesReport):
        """[2026-12-07] ibapi 1053.1 的 EWrapper 已改回调名：
          · 老 commissionReport(report.commission)  → 新 commissionAndFeesReport(report.commissionAndFees)
          · decoder.py:1190/1206 只调新方法，老方法永远不被触发
        补这个入口，金额字段归一后走同一套回填逻辑。两条路径互不调用，避免重复归集。"""
        self._apply_commission_report(
            getattr(commissionAndFeesReport, 'execId', None),
            getattr(commissionAndFeesReport, 'commissionAndFees', 0),
            getattr(commissionAndFeesReport, 'currency', None),
        )

    def _apply_commission_report(self, eid, comm, currency=None):
        """佣金回填共用实现（历史成交 buffer + 日志）。金额字段由两个入口归一后传入。"""
        try:
            comm = float(comm or 0)
            if not eid:
                return
            for rec in getattr(self, '_history_buffer', []):
                if rec.get('exec_id') == eid:
                    rec['commission'] = comm
                    rec['currency'] = currency
                    break
            else:
                # 回执晚于 execDetailsEnd 到达：暂存，fetch_executions 收尾时合并
                self._history_commissions[eid] = comm
            logger.info(f"[IBReader] 💰 commissionReport: execId={eid} commission={comm} {currency or ''}")
        except Exception as e:
            logger.warning(f"[IBReader] commissionReport 解析异常: {e}")

    def fetch_executions(self, days: int = 30, account: str = None) -> dict:
        """拉取过去 days 天的真实成交（需已连接 IB Gateway/TWS）。
        返回 {ok, count, since, data:[{exec_id,order_id,symbol,side,shares,price,trade_time,account,commission,currency}], error?}
        注意：本方法走独立 reqId，回执由 execDetails(reqId 在 _history_req_ids)收集，绝不触发 monitor 对冲。"""
        if not self.isConnected():
            return {"ok": False, "error": "IB 未连接（请先点页面 IB 按钮连接 Gateway）", "data": []}
        try:
            from ibapi.execution import ExecutionFilter
        except ImportError:
            return {"ok": False, "error": "ibapi.execution 不可用", "data": []}
        req_id = self._get_next_req_id()
        self._history_req_ids.add(req_id)
        self._history_buffer = []
        self._history_commissions = {}
        self._history_event = threading.Event()
        f = ExecutionFilter()
        since = datetime.utcnow() - timedelta(days=days)
        f.time = since.strftime("%Y%m%d-%H:%M:%S")   # IB 时间窗格式(UTC；IB 2174 警告要求 yyyymmdd-hh:mm:ss UTC，减号非空格)
        if account:
            f.acctCode = account
        try:
            self.reqExecutions(req_id, f)
        except Exception as e:
            self._history_req_ids.discard(req_id)
            return {"ok": False, "error": f"reqExecutions 调用失败: {e}", "data": []}
        finished = self._history_event.wait(timeout=60)
        if finished:
            time.sleep(3)   # 等手续费回执(可能晚于 execDetailsEnd 到达)
        # 合并晚到的手续费
        for rec in self._history_buffer:
            eid = rec.get('exec_id')
            if eid and eid in self._history_commissions:
                rec['commission'] = self._history_commissions[eid]
        self._history_req_ids.discard(req_id)
        return {
            "ok": True,
            "count": len(self._history_buffer),
            "since": since.strftime("%Y-%m-%d"),
            "data": self._history_buffer,
        }

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, *args):
        """订单终态/进度回执。记录到 order_status；全成/已撤时回调 on_ib_order_done。"""
        try:
            self.order_status[orderId] = {
                'status': status, 'filled': filled,
                'remaining': remaining, 'avgFillPrice': avgFillPrice
            }
            logger.info(f"[IBReader] orderStatus: orderId={orderId} status={status} filled={filled} remaining={remaining}")
            if status in ('Submitted', 'PreSubmitted', 'Filled', 'Cancelled', 'ApiCancelled', 'Inactive', 'Rejected'):
                _ack_ev = getattr(self, '_order_ack_events', {}).get(int(orderId))
                if _ack_ev is not None:
                    _ack_ev.set()
            if status in ('Filled', 'Cancelled', 'ApiCancelled'):
                cb = getattr(self, 'on_ib_order_done', None)
                if callable(cb):
                    cb(orderId, status)
        except Exception as e:
            logger.warning(f"[IBReader] orderStatus 解析异常: {e}")
