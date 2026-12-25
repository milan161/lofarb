"""IB MCL 实时行情（Level 1 top-of-book）常驻只读服务 —— 8000 侧唯一取价入口。

[2026-12-01 东哥定] 背景与边界
--------------------------------
东哥 12-01 买了 **NYMEX 交易所实时行情**（CL 和 MCL 同源、都已买，东哥 21:40 确认），
没买 COMEX（MGC/GC 无实时）。本模块本轮只接 **MCL**：
  · MGC/GC（COMEX 无权限）一律不碰，继续走新浪 hf_CL 延迟价；
  · **CL 有 NYMEX 实时权限，但本轮白名单只接 MCL，仍走新浪**——是范围选择，不是权限缺失；
    禁止把 CL 写成"无实时权限"。
  · 🔴 本模块只在东哥本地有效：IB Gateway 1052 不在 ARM/AMD，那两端连 4001 必然失败，
    按设计回退新浪——属正常路径，不是故障（详见 LOFTrader/docs/207_a §22.3）。

🔴 为什么是"常驻长连接"而不是像 8001 ib_futures_quote 那样"每次建连"
--------------------------------------------------------------------
8001 侧 ib_futures_quote 一天只问几次（下单算手数），短连接 3~4s 可接受。
8000 侧盘口 5s 轮询 + 分时曲线 3s tick + 估值页，短连接根本撑不住：
  · 每次建连 3~4s ⇒ 盘口永远滞后，且反复 connect/disconnect 会触发 IB Error326(客户端互踢)。
所以本模块：
  · 单例 + 后台常驻一条 IB 连接（默认 clientId=96，env ARB_IB_MCL_CLIENT_ID 可覆盖；
    326=被占用时自动换高段随机号重连，见 arbcore/utils/ib_client_id.py）；
  · 按需 reqMktData 订阅被请求的合约月（近月 2701 / 2702 / 2703 各自独立 reqId）；
  · tickPrice 回调把 BID/ASK/LAST 写进内存字典 ⇒ 取价函数零网络 IO、毫秒级返回；
  · 断线自动重连并恢复全部订阅；tick 超过 FRESH_SEC 视为陈旧 ⇒ 抛错让调用方回退新浪（宁缺毋假）。

安全（硬保护）
--------------
  · reqMarketDataType(1) = LIVE；reqMktData(snapshot=False)，不动快照额度。
  · 只认 marketDataType ∈ (None, 1) + 实时 tickType 1=BID / 2=ASK / 4=LAST；
    服务端若回落到 type=3（延迟）则拒绝，绝不把延迟价当实时价。
  · placeOrder / globalCancel 覆盖成直接抛异常 —— 本模块没有任何下单路径。
  · 不启停任何 IB 服务；除 `mcl_quotes` 分钟行（东哥 12-25 要求的分钟入库）外不写任何表。

[2026-12-25 东哥定] 单连接 + 分钟入库 + 3s 快照（与 Nifty 采集器同构）
--------------------------------
  · 8000 持有唯一 MCL 常驻连接（96）；8001（LOFT_ENABLE_TRADING_SERVICE=1）不再自连，
    get_levels/get_last/get_snapshot 改走 HTTP `/api/market/mcl/rt` 读 8000 内存快照，
    失败照旧回退新浪 hf_CL（fail-closed 不变）。326 双进程抢号从此消失。
  · 分钟入库：每分钟 1 行写 `mcl_quotes`（contract+分钟末，3s tick 不入库）。
  · 3s 快照：get_snapshot(contract) 只读内存，供 8001 盘口表/曲线。

调用方（8000 侧三处取价函数，全部"IB 优先、失败回退新浪"）：
  · holding_service._fetch_cl_realtime(contract)      → get_last(contract)
  · holding_service.fetch_cl_quote_levels(contract)   → get_levels(contract)
  · sampler_service._fetch_cl_quote(contract)         → get_levels(contract)
冻结采样 cl_freeze_sampler.fetch_cl() 是**历史基准价存档**（三时点），不调本模块，永不切实时。
"""
from __future__ import annotations

import atexit
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from arbcore.utils import silent_failures
from arbcore.utils.ib_client_id import (
    base_client_id, alt_client_id, CLIENT_ID_IN_USE)

logger = logging.getLogger(__name__)

try:
    from ibapi.client import EClient
    from ibapi.wrapper import EWrapper
    from ibapi.contract import Contract
    IBAPI_OK = True
except ImportError:  # pragma: no cover
    IBAPI_OK = False
    EClient = EWrapper = object  # type: ignore
    Contract = None  # type: ignore

HOST = "127.0.0.1"
PORT = 4001                 # 行情权限挂在实盘账户，必须连实盘 GW（4002 模拟测不到 MCL 实时）
CLIENT_ID = base_client_id("ARB_IB_MCL_CLIENT_ID", 96)  # 默认 96（错开 87/88-90/91/93/94/95）；env 可覆盖；326 占用时自动换号
REQ_BASE = 96000
CONNECT_WAIT_SEC = 3.0
FRESH_SEC = 30.0            # tick 超过 30s 未更新视为陈旧 → 回退新浪，防用旧价画假盘口
DEFAULT_WAIT_SEC = 1.5      # 首次取价最多等 1.5s 拿 tick（[2026-12-25] 原 3s：IB 不可用/休市
                            #  白等太久；L1 首 tick 通常 <1s，慢了宁可退新浪延时价）

# 本轮只接 MCL（NYMEX 实时；CL 同有权限但本轮未接白名单，仍走新浪；MGC/GC COMEX 无权限）
# 要加 CL 属改交易参数，须东哥授权。
REALTIME_ROOTS = {"MCL"}

# [2026-12-25] 分钟入库（mcl_quotes）+ 跨进程快照
SOURCE = "ib_live_rt1"
SINA_SOURCE = "sina_hf_CL"   # ARM 新浪补缺源（IB 优先，新浪只填空）
_OWNER_DB_ENV = "ARB_MASTER_DB"


def _resolve_db(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env = os.environ.get(_OWNER_DB_ENV)
    if env:
        return env
    return r"D:\Study\ARB\_shared\arb_master.db"


def _is_trader_process() -> bool:
    """8001（LOFTrader 交易进程）：不自连 MCL，取价走 8000 HTTP 快照（单连接归 8000）。"""
    return os.environ.get('LOFT_ENABLE_TRADING_SERVICE', '0') == '1'


def write_mcl_minute_row(db: str, contract: str, minute_key: str,
                         last: float, bid: float, ask: float,
                         source: str = SOURCE, delayed: int = 0,
                         prefer: bool = False) -> int:
    """分钟行入库。quote_ts_bj=分钟末 :00。last 可为 0（盘口只有 bid/ask）。

    🔴 双源优先级（东哥 12-25）：本机 IB（prefer=True → INSERT OR REPLACE）覆盖新浪补缺行；
    ARM 新浪（prefer=False → INSERT OR IGNORE）只填本地空缺分钟，绝不覆盖 IB 行。
    """
    if not ((last and last > 0) or (bid and bid > 0) or (ask and ask > 0)):
        return 0
    ts_bj = f"{minute_key}:00"
    conn = sqlite3.connect(db, timeout=5)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mcl_quotes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, contract TEXT, quote_ts_bj TEXT, "
            "last REAL, bid REAL, ask REAL, source TEXT, delayed INTEGER, fetched_at TEXT)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_mcl_quote_ts "
            "ON mcl_quotes(contract, quote_ts_bj)")
        verb = "INSERT OR REPLACE" if prefer else "INSERT OR IGNORE"
        cur = conn.execute(
            f"{verb} INTO mcl_quotes "
            "(contract, quote_ts_bj, last, bid, ask, source, delayed, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (contract, ts_bj,
             last if (last and last > 0) else None,
             bid if (bid and bid > 0) else None,
             ask if (ask and ask > 0) else None,
             source, delayed, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def sync_mcl_quotes_from_arm(db: str, date: str | None = None) -> dict:
    """[2026-12-25 东哥定] ARM 新浪 MCL 分钟 → 本机补缺（只填空，绝不覆盖 IB 行）。

    场景：本机 9:30 未开机，ARM 用新浪采到 9:30–10:00 的 mcl_quotes；
    10:00 本机 IB 起来后先补这段缺口，此后整点用 IB 分钟（prefer=True 覆盖新浪）。
    失败只返回 dict，不抛错（fail-closed：宁缺毋假）。
    """
    import base64
    import json
    import subprocess
    date = date or datetime.now().strftime('%Y-%m-%d')
    remote = f"""import sqlite3, json, base64
c = sqlite3.connect('/home/ubuntu/arbtest/database/arb_master.db')
rows = c.execute(\"SELECT contract, quote_ts_bj, last, bid, ask, source, delayed, fetched_at \"
                 \"FROM mcl_quotes WHERE quote_ts_bj>=? ORDER BY quote_ts_bj\", ({date!r},)).fetchall()
print(base64.b64encode(json.dumps([list(r) for r in rows]).encode()).decode())
"""
    try:
        r = subprocess.run(
            ['ssh', '-o', 'ConnectTimeout=15', '-o', 'BatchMode=yes', 'arm', 'python3 -'],
            input=remote.encode('utf-8'), capture_output=True, timeout=30)
        if r.returncode != 0:
            return {"status": "error", "message": (r.stderr or r.stdout or b'').decode('utf-8', 'ignore')[:200]}
        out = (r.stdout or b'').decode('utf-8', 'ignore').strip().splitlines()
        if not out:
            return {"status": "ok", "filled": 0}
        rows = json.loads(base64.b64decode(out[-1]).decode('utf-8'))
    except Exception as e:
        return {"status": "error", "message": str(e)[:200]}
    if not rows:
        return {"status": "ok", "filled": 0}
    conn = sqlite3.connect(db, timeout=5)
    filled = 0
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mcl_quotes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, contract TEXT, quote_ts_bj TEXT, "
            "last REAL, bid REAL, ask REAL, source TEXT, delayed INTEGER, fetched_at TEXT)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_mcl_quote_ts "
            "ON mcl_quotes(contract, quote_ts_bj)")
        for r in rows:
            # 只填空：同 (contract, quote_ts_bj) 已存在（含 IB 行）→ 跳过
            cur = conn.execute(
                "INSERT OR IGNORE INTO mcl_quotes "
                "(contract, quote_ts_bj, last, bid, ask, source, delayed, fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (r[0], r[1], r[2], r[3], r[4], r[5] or SINA_SOURCE, r[6] if r[6] is not None else 1,
                 r[7] or datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            filled += cur.rowcount
        conn.commit()
        return {"status": "ok", "filled": filled, "fetched": len(rows)}
    except Exception as e:
        return {"status": "error", "message": str(e)[:200]}
    finally:
        conn.close()


# ── [2026-12-06 东哥定] 交易时段门控：休市/周末完全不碰 IB ──────────────────
# 背景：周末不开盘，根本没有实时行情需求，但原实现守护线程每 2s 连 4001、前端每
#   20s 轮询 × 3 合约各等 3s，IB Gateway 没开时日志疯狂刷 warning、取价白白变慢。
#   东哥问"周末没必要检测 IB 开不开"——对，直接按美东交易日历门控，休市即熔断。
# 口径（美东时区，NYMEX MCL 近似 23×5）：
#   · 休市：美东周六全天 + 周日 18:00 前 + 每日 17:00-18:00 维护窗 → 不连 IB，秒回退新浪；
#   · 开盘：美东周日 18:00 → 周五 17:00 → 正常走 IB 实时（连不上才退避重连）。
#   用美东日历判断，避免北京时间周六上午误判（那其实是美东周五盘、有实时价）。
try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    _ET = None


def _mcl_market_open(now: datetime = None) -> bool:
    """美东时间判断 MCL(NYMEX) 当前是否可能有实时行情。判断失败保守返回 True（不误停实时价）。"""
    try:
        if now is None:
            now = datetime.now(_ET) if _ET else datetime.now()
        et = now.astimezone(_ET) if (_ET and now.tzinfo is None) else now
        wd = et.weekday()  # 0=Mon .. 6=Sun
        if wd == 5:            # 周六全天休市
            return False
        if wd == 6 and et.hour < 18:   # 周日 18:00 前休市
            return False
        if et.hour == 17:      # 每日 17:00-18:00 结算维护窗
            return False
        return True
    except Exception:
        return True  # 时区/日历异常时保守：照常尝试 IB，不因判断失败误停实时价


def normalize_month(contract: str) -> str:
    """新浪合约月 '2701'(YYMM) → IB '202701'(YYYYMM)；已是 6 位原样返回。"""
    s = str(contract or "").strip()
    if len(s) == 4 and s.isdigit():
        return "20" + s
    return s


def build_mcl_contract(contract: str):
    """构造 MCL 近/远月合约对象（只构造不订阅）。"""
    c = Contract()
    c.symbol = "MCL"
    c.secType = "FUT"
    c.lastTradeDateOrContractMonth = normalize_month(contract)
    c.exchange = "NYMEX"
    c.currency = "USD"
    c.multiplier = "100"
    c.includeExpired = False
    return c


class _QuoteClient(EWrapper, EClient):
    """后台 IB 客户端：只订阅 MCL，tick 通过 service._on_tick 写内存。"""

    def __init__(self, service: "MCLQuoteService"):
        EClient.__init__(self, self)
        self.svc = service
        self.ready = threading.Event()
        self.id_in_use = threading.Event()   # [2026-12-16] 收到 326=clientId 被占用时置位，触发自动换号
        self.mode = None

    def nextValidId(self, orderId):
        self.ready.set()

    def marketDataType(self, reqId, marketDataType):
        self.mode = marketDataType
        self.svc._set_mode(marketDataType)

    def tickPrice(self, reqId, tickType, price, attrib):
        if tickType not in (1, 2, 4):   # 1=BID 2=ASK 4=LAST；延迟字段 66/67/68 故意不认
            return
        if price is None or price <= 0:
            # [2026-12-25 圣诞探针实测] 休市时 IB 回 bid=-1/ask=-1（+tickType9 CLOSE），
            # 永远没有 LAST ⇒ 标记"无盘口"，get_levels 快速退新浪，不再白等 wait_sec。
            self.svc._on_no_market(reqId)
            return
        self.svc._on_tick(reqId, tickType, float(price))

    def connectionClosed(self):
        self.svc._on_disconnected()

    def error(self, reqId, *args):
        # [2026-12-07] 兼容 ibapi 两套回调签名：9.73+ 是 (reqId, errorTime, errorCode, errorString[, json])，
        # 老式是 (reqId, errorCode, errorString[, json])。原签名写死 4 参，ibapi 9.81 传 5 参时直接
        # TypeError（单次启动刷 76 条），真实 IB 错误被异常盖掉、日志只剩 TypeError。
        # 判别方式与 arbcore/fetchers/ib_reader.py 一致：第 2 参若是毫秒时间戳（>1e9）即为新式。
        if len(args) >= 2:
            if isinstance(args[0], (int, float)) and args[0] > 1e9:
                errorCode, errorString = args[1], (args[2] if len(args) > 2 else "")
            else:
                errorCode, errorString = args[0], args[1]
        else:
            return
        # 农场/连接类通知不算失败；354(未订阅)/2152(无深度许可)等记入诊断
        if errorCode in (10197, 2104, 2106, 2107, 2157, 2158, 2108, 2119, 2105):
            return
        # [2026-12-16] 326=clientId 已被占用（旧进程残留未释放）⇒ 置位让 _connect 换号重连
        if errorCode == CLIENT_ID_IN_USE:
            self.id_in_use.set()
        self.svc._on_error(reqId, errorCode, str(errorString)[:120])

    # 🔴 硬保护：本服务只读行情
    def placeOrder(self, *args, **kwargs):
        raise RuntimeError("ib_mcl_quote 是只读行情模块，禁止 placeOrder")

    def globalCancel(self, *args, **kwargs):
        raise RuntimeError("ib_mcl_quote 是只读行情模块，禁止 globalCancel")


class MCLQuoteService:
    """单例常驻 MCL Level1 行情服务。线程安全；取价函数零网络 IO。"""

    _instance = None
    _instance_lock = threading.Lock()

    def __new__(cls):
        with cls._instance_lock:
            if cls._instance is None:
                obj = super().__new__(cls)
                obj._setup()
                cls._instance = obj
            return cls._instance

    def _setup(self):
        self._lock = threading.RLock()
        self._client = None
        self._client_id = CLIENT_ID   # [2026-12-16] 当前生效号，326 占用时改为高段随机号
        self._subs = {}       # contract(4位) -> reqId
        self._levels = {}     # contract(4位) -> dict(last,bid,ask,ts)
        self._no_market = {}  # contract(4位) -> wall ts：IB 明说无盘口（bid/ask=-1，休市信号）
        self._nm_bail_until = {}  # contract(4位) -> monotonic：无盘口快速退避截止（期内秒退新浪）
        self._mode = None
        self._errors = []
        self._started = False
        self._stop = threading.Event()
        self._daemon = None
        self._min_bucket = {}   # contract -> [min_key, last, bid, ask]（分钟桶，12-25 分钟入库）
        self._sealed = []       # 待落库封口桶 [(contract, min_key, last, bid, ask), ...]
        self._last_arm_sync = 0.0   # [2026-12-25] ARM 新浪补缺同步节流（5 分钟）
        self._arm_sync_inflight = False
        # [2026-12-06 降噪] 断线重连指数退避：2s→4→8→16→30s 上限。
        #   IB Gateway 未开时原实现每 2s 连一次、每 8s 刷一条"握手超时"warning，
        #   前端 20s 轮询 × 3 合约又各等 3s → 日志刷屏且取价慢。改退避后静默。
        self._reconnect_interval = 2.0
        self._MAX_RECONNECT = 30.0

    # ── 后台守护 ─────────────────────────────────────────────
    def start(self):
        if _is_trader_process():
            return   # 8001 客户端模式：绝不自连 MCL（单连接归 8000）
        with self._lock:
            if self._started:
                return
            self._started = True
        atexit.register(self.stop)   # [2026-12-25] 进程退出优雅断开，防僵尸连接占 clientId(326 根因)
        self._daemon = threading.Thread(
            target=self._guard, daemon=True, name="ib-mcl-quote-guard")
        self._daemon.start()

    def stop(self):
        """[2026-12-25] 优雅断开并释放 clientId。只由 atexit 触发；不启停任何服务。

        背景（东哥 12-25 追问 Error 326）：进程被杀/重启时旧连接不释放，IB 侧成
        僵尸连接继续占用 clientId=96，新进程再用 96 就报 326。正常退出走本方法
        disconnect() 即时释放；被 taskkill /F 硬杀时仍有残余，由 _connect 换号兜底。
        """
        self._stop.set()
        c = self._client
        if c is not None:
            try:
                c.disconnect()
            except Exception:
                pass
        try:
            self._flush_minutes()   # 退出前把已封口分钟桶尽量落库
        except Exception:
            pass

    def _guard(self):
        while not self._stop.is_set():
            try:
                if not _mcl_market_open():
                    # [2026-12-06] 休市/周末：零握手，60s 巡检一次等开盘；已连的保留不断开
                    #   （连着只是空耗，但断开重连成本更高；休市期间无 tick 自然陈旧回退新浪）。
                    self._stop.wait(60.0)
                    continue
                if not self._connected():
                    self._connect()
            except Exception as e:
                logger.debug("[mcl-quote] 守护重连异常: %s", e)
            try:
                self._flush_minutes()   # [2026-12-25] 分钟行落库（mcl_quotes）
            except Exception as e:
                logger.debug("[mcl-quote] 分钟行落库异常: %s", e)
            # [2026-12-25 东哥定] ARM 新浪补缺：本机未开机时段 ARM 采的分钟同步回来，
            #   只填空不覆盖 IB 行；ARM 云机（ARB_DASHBOARD_MODE=1）跳过（源就在本机）。
            try:
                _now = time.monotonic()
                if (_now - self._last_arm_sync > 300.0
                        and not self._arm_sync_inflight
                        and os.environ.get('ARB_DASHBOARD_MODE') != '1'):
                    self._last_arm_sync = _now
                    self._arm_sync_inflight = True
                    def _bg_sync_mcl():
                        try:
                            ret = sync_mcl_quotes_from_arm(_resolve_db())
                            if ret.get('filled'):
                                logger.info("[mcl-quote] ARM 新浪补缺 %s 行", ret['filled'])
                        except Exception as _se:
                            logger.debug("[mcl-quote] ARM 补缺异常: %s", _se)
                        finally:
                            self._arm_sync_inflight = False
                    threading.Thread(target=_bg_sync_mcl, daemon=True, name="mcl-arm-sync").start()
            except Exception as e:
                logger.debug("[mcl-quote] ARM 补缺异常: %s", e)
            # [2026-12-06 降噪] 未连按退避间隔、连上转 2s 巡检；Event.wait 可被 stop 立即唤醒。
            delay = self._reconnect_interval if not self._connected() else 2.0
            self._stop.wait(delay)

    def _connected(self) -> bool:
        c = self._client
        return bool(c and c.isConnected() and c.ready.is_set())

    def _connect(self):
        if not IBAPI_OK:
            return
        # [2026-12-25] 326(号被占)改为**原地立即换号重试**（最多 3 号），不再回守护睡 2s：
        #   旧流程 326 后 return → _guard 等 2s 才用新号连，期间 get_levels 白等 3s 超时
        #   （东哥报"错误码=[326,326]，等待 3.0s"即此窗口）。326 是"号被占"不是"网关没开"，
        #   没理由退避。换号后连上即用，日志口径保持"自动换号 → N 并立即重连"。
        tried = set()
        for _attempt in range(3):
            with self._lock:
                cid = self._client_id
            tried.add(cid)
            c = _QuoteClient(self)
            try:
                c.connect(HOST, PORT, clientId=cid)
            except Exception as e:
                self._reconnect_interval = min(self._reconnect_interval * 2, self._MAX_RECONNECT)
                logger.debug("[mcl-quote] 连接 4001 失败: %s", e)  # 降噪：改为 debug，退避拉长即可
                return
            threading.Thread(target=c.run, daemon=True, name="ib-mcl-quote-client").start()
            # [2026-12-16] 326(被占用)与 nextValidId 竞速：326 先到 ⇒ 立刻换高段号重试，
            #   不退避（这是"号被占"不是"网关没开"，退避只会拖慢恢复）。
            deadline = time.monotonic() + CONNECT_WAIT_SEC
            hit_326 = False
            while not c.ready.is_set() and time.monotonic() < deadline:
                if c.id_in_use.is_set():
                    hit_326 = True
                    break
                time.sleep(0.02)
            if hit_326:
                try:
                    c.disconnect()
                except Exception as e:
                    silent_failures.note('services.ib_mcl_quote._connect.326', e)
                with self._lock:
                    self._client_id = alt_client_id(tried)
                    self._errors.append((CLIENT_ID_IN_USE, f"clientId={cid} 被占用，已换号 {self._client_id}"))
                logger.warning("[mcl-quote] clientId=%d 被占用(326)，自动换号 → %d 并立即重连", cid, self._client_id)
                self._reconnect_interval = 2.0   # 立即用新号进下一轮 for，不回守护退避
                continue
            if not c.ready.is_set():
                try:
                    c.disconnect()
                except Exception as e:
                    silent_failures.note('services.ib_mcl_quote._connect', e)
                self._reconnect_interval = min(self._reconnect_interval * 2, self._MAX_RECONNECT)
                logger.debug("[mcl-quote] 连接握手超时")  # 降噪：IB 没开是常态，不再每次刷 warning
                return
            with self._lock:
                self._client = c
                self._mode = None
                subs = list(self._subs.keys())
                self._subs.clear()      # 重连后 reqId 需重新发，先清
            # [2026-12-25] 登记统一退出清理：Ctrl+C/重启时 registry 兜底断开，
            #   与本模块 atexit.stop() 双保险，防 IB 残留连接占 clientId。
            try:
                from arbcore.utils.ib_conn_registry import register as _ib_reg
                _ib_reg(c, "mcl_quote")
            except Exception:
                pass
            self._reconnect_interval = 2.0  # 连上立即复位退避，网络恢复后秒级重连
            c.reqMarketDataType(1)      # LIVE（只认实时，回落 type3 会被拒）
            for contract in subs:
                self._subscribe(contract)
            logger.info("[mcl-quote] ✅ 已连接 IB 4001 clientId=%d，恢复订阅 %s", cid, subs)
            return
        # 连续 3 个号都被占（理论极不可能）：交回守护退避，下一轮再试
        self._reconnect_interval = min(self._reconnect_interval * 2, self._MAX_RECONNECT)
        logger.warning("[mcl-quote] 连续 %d 个 clientId 均被占用(326)，交回守护退避重试", len(tried))

    def _on_disconnected(self):
        with self._lock:
            self._client = None

    def _set_mode(self, mode):
        with self._lock:
            self._mode = mode

    def _on_error(self, req_id, code, msg):
        with self._lock:
            self._errors.append((code, msg))
            if len(self._errors) > 30:
                self._errors = self._errors[-30:]

    def _on_tick(self, req_id, field, price):
        with self._lock:
            contract = next((k for k, v in self._subs.items() if v == req_id), None)
            if not contract:
                return
            self._no_market.pop(contract, None)  # 有正价 tick ⇒ 盘口恢复，撤无盘口标记
            d = self._levels.setdefault(contract, {"last": 0.0, "bid": 0.0, "ask": 0.0, "ts": 0.0, "last_ts": 0.0})
            now_ts = time.time()
            if field == 1:
                d["bid"] = price
            elif field == 2:
                d["ask"] = price
            elif field == 4:
                d["last"] = price
                d["last_ts"] = now_ts
            else:
                return
            d["ts"] = now_ts
            # [2026-12-25] 分钟桶（分钟入库）：分钟切换时旧桶封口，由 _guard 落库
            mk = datetime.now().strftime("%Y-%m-%d %H:%M")
            b = self._min_bucket.get(contract)
            if b is None or b[0] != mk:
                if b is not None:
                    self._sealed.append((contract, b[0], b[1], b[2], b[3]))
                self._min_bucket[contract] = [mk, d["last"], d["bid"], d["ask"]]
            else:
                b[1], b[2], b[3] = d["last"], d["bid"], d["ask"]

    def _on_no_market(self, req_id):
        """[2026-12-25] IB 用 -1 明说"无盘口"（休市/节假日）：记标记供 get_levels 快速退新浪。"""
        with self._lock:
            contract = next((k for k, v in self._subs.items() if v == req_id), None)
            if contract:
                self._no_market[contract] = time.time()

    def _flush_minutes(self):
        """[2026-12-25] 把封口分钟桶写 mcl_quotes（每分钟 1 行，3s tick 不入库）。"""
        with self._lock:
            sealed = list(self._sealed)
            self._sealed.clear()
        if not sealed:
            return
        db = _resolve_db()
        for contract, mk, last, bid, ask in sealed:
            try:
                # prefer=True：IB 分钟覆盖同分钟新浪补缺行（IB 优先）
                write_mcl_minute_row(db, contract, mk, last, bid, ask, prefer=True)
            except Exception as e:
                if silent_failures:
                    silent_failures.note('services.ib_mcl_quote._flush_minutes', e)

    def _subscribe(self, contract: str):
        c = self._client
        if not c or not c.isConnected():
            return False
        with self._lock:
            if contract in self._subs:
                return True
            self._next_req_id = getattr(self, "_next_req_id", REQ_BASE) + 1
            rid = self._next_req_id
            self._subs[contract] = rid
        try:
            c.reqMktData(rid, build_mcl_contract(contract), "", False, False, [])
            return True
        except Exception as e:
            with self._lock:
                self._subs.pop(contract, None)
            logger.warning("[mcl-quote] 订阅 %s 失败: %s", contract, e)
            return False

    # ── 对外取价 ─────────────────────────────────────────────
    def get_levels(self, contract: str, wait_sec: float = DEFAULT_WAIT_SEC):
        """返回 MCL 实时三档 (last, bid, ask, quote_time_str)。失败抛异常让调用方回退新浪。

        [2026-12-25 东哥质疑"查不到为何白等 3s"后改] 三种"注定拿不到"的场景快速失败，
        不再烧满 wait_sec（圣诞探针实测：休市订阅后 IB 回 bid/ask=-1，永远无 LAST）：
          ① 无盘口冷却期（60s）内 → 0s 秒退；
          ② IB 已明说无盘口（bid/ask=-1）→ 最多等 0.6s（容一拍正价 tick）即退；
          ③ 连不上（326 换号中 / 网关没开）→ 最多等 1.0s（冷启动握手≈0.5s）即退。
        只有"已连接在等首 tick"才用满 wait_sec。
        """
        contract = str(contract or "").strip()
        if not contract:
            raise ValueError("合约月为空")
        # [2026-12-06] 休市/周末：秒退让调用方回退新浪，不 start 守护、不白等 3s。
        #   周末不开盘无实时价可言，IB 开没开都不该等——这是刷屏+慢取价的总根源。
        if not _mcl_market_open():
            raise RuntimeError("IB MCL 休市（周末/维护窗），走新浪回退")
        with self._lock:
            if time.monotonic() < self._nm_bail_until.get(contract, 0.0):
                raise RuntimeError("IB MCL 无盘口（休市冷却中），走新浪回退")
        self.start()
        t0 = time.monotonic()
        deadline = t0 + wait_sec
        connect_grace = min(1.0, wait_sec)   # 未连接时最多等这么久
        while True:
            now = time.monotonic()
            if self._connected():
                self._subscribe(contract)
                with self._lock:
                    d = self._levels.get(contract)
                    mode = self._mode
                    nm = contract in self._no_market
                    last_ts = d.get("last_ts", 0.0) if d else 0.0
                    fresh = bool(d and d["last"] > 0 and last_ts > 0 and (time.time() - last_ts) < FRESH_SEC)
                if fresh and mode in (None, 1):
                    with self._lock:
                        return (d["last"], d["bid"], d["ask"],
                                datetime.fromtimestamp(d["last_ts"]).strftime("%Y-%m-%d %H:%M:%S"))
                if mode not in (None, 1):
                    raise RuntimeError(f"IB 非实时模式 marketDataType={mode}（拒绝当实时价）")
                # ② 休市/节假日：IB 已回 bid/ask=-1，等 LAST 无意义 → 快速退新浪
                if nm and not fresh and (now - t0) >= 0.6:
                    with self._lock:
                        self._nm_bail_until[contract] = time.monotonic() + 60.0
                    raise RuntimeError(f"IB MCL {contract} 无盘口（休市/节假日信号），快速回退新浪")
            else:
                # ③ 连接都建立不了（326 换号中 / 网关没开）：别烧完 wait_sec
                if (now - t0) >= connect_grace:
                    with self._lock:
                        codes = [e[0] for e in self._errors[-5:]]
                    raise RuntimeError(
                        f"IB MCL 未连接（错误码={codes or '无'}，等待 {now - t0:.1f}s），回退新浪")
            if now >= deadline:
                with self._lock:
                    codes = [e[0] for e in self._errors[-5:]]
                raise RuntimeError(f"IB MCL 实时价未就绪（错误码={codes or '无'}，等待 {wait_sec}s）")
            time.sleep(0.1)

    def get_last(self, contract: str, wait_sec: float = DEFAULT_WAIT_SEC):
        """返回 (last, quote_time_str) —— 与 holding_service._fetch_cl_realtime 同签名。"""
        last, _bid, _ask, ts = self.get_levels(contract, wait_sec)
        return last, ts

    def status(self):
        """只读诊断快照（供 /api 或日志核对来源）。"""
        with self._lock:
            return {
                "connected": self._connected(),
                "mode": self._mode,
                "client_id": self._client_id,   # [2026-12-16] 当前生效号（326 换号后可能 ≠ 默认 96）
                "client_id_default": CLIENT_ID,
                "subs": dict(self._subs),
                "levels": {k: dict(v) for k, v in self._levels.items()},
                "no_market": dict(self._no_market),  # [2026-12-25] 休市/无盘口信号标记
                "errors": list(self._errors[-10:]),
            }

    def snapshot(self, contract: str | None = None) -> dict:
        """[2026-12-25] 3s 内存快照（/api/market/mcl/rt 用；不读库不写库）。"""
        out = {"ok": False, "contract": contract, "last": None, "bid": None, "ask": None,
               "ts": None, "age_sec": None, "mode": None, "connected": False,
               "source": SOURCE, "reason": ""}
        with self._lock:
            out["connected"] = self._connected()
            out["mode"] = self._mode
            keys = [contract] if contract else list(self._levels.keys())
            best = None
            for k in keys:
                d = self._levels.get(k)
                if d and d.get("ts") and (best is None or d["ts"] > best[1]["ts"]):
                    best = (k, d)
        if not out["connected"]:
            out["reason"] = "IB 未连接（网关未开或 8000 未连 MCL）"
            return out
        if contract:
            with self._lock:
                need_sub = contract not in self._levels
            if need_sub:
                self._subscribe(contract)   # 订阅了等下一拍 tick
        if not best or best[1]["last"] <= 0:
            out["reason"] = "尚无 MCL 实时价（未订阅或未收到 tick）"
            return out
        k, d = best
        last_ts = d.get("last_ts") or d["ts"]
        age = max(0.0, time.time() - last_ts)
        out.update(contract=k, last=d["last"], bid=d["bid"], ask=d["ask"],
                   ts=datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M:%S"),
                   age_sec=round(age, 1))
        if age > FRESH_SEC:
            out["reason"] = f"报价过期 {out['age_sec']}s（> {int(FRESH_SEC)}s）"
            return out
        if out["mode"] not in (None, 1):
            out["reason"] = f"非实时模式 marketDataType={out['mode']}"
            return out
        out.update(ok=True, reason="")
        return out


_service = MCLQuoteService()


def _http_snapshot(contract: str | None = None) -> dict:
    """8001 客户端模式：读 8000 `/api/market/mcl/rt` 内存快照（单连接归 8000）。失败返回 ok=False。"""
    import json as _json
    import urllib.parse
    import urllib.request
    try:
        q = f"?contract={urllib.parse.quote(str(contract))}" if contract else ""
        req = urllib.request.Request(
            f"http://127.0.0.1:8000/api/market/mcl/rt{q}",
            headers={"User-Agent": "loftrader-mcl-client"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            return _json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "reason": f"8000 MCL 快照不可达: {e}", "connected": False,
                "contract": contract, "last": None, "bid": None, "ask": None,
                "ts": None, "source": SOURCE}


def _http_levels(contract: str, wait_sec: float):
    """8001 客户端模式 get_levels：读 8000 快照，失败抛错让调用方回退新浪（fail-closed 不变）。"""
    if not _mcl_market_open():
        raise RuntimeError("IB MCL 休市（周末/维护窗），走新浪回退")
    j = _http_snapshot(contract)
    if not j.get("ok"):
        raise RuntimeError(j.get("reason") or "8000 MCL 快照不可用")
    return (float(j["last"]), float(j.get("bid") or 0), float(j.get("ask") or 0), str(j["ts"]))


def get_levels(contract: str, wait_sec: float = DEFAULT_WAIT_SEC):
    if _is_trader_process():
        return _http_levels(contract, wait_sec)
    return _service.get_levels(contract, wait_sec)


def get_last(contract: str, wait_sec: float = DEFAULT_WAIT_SEC):
    last, _bid, _ask, ts = get_levels(contract, wait_sec)
    return last, ts


def get_snapshot(contract: str | None = None) -> dict:
    """3s 快照（8000=本进程内存；8001=HTTP 透传 8000）。"""
    if _is_trader_process():
        return _http_snapshot(contract)
    return _service.snapshot(contract)


def status():
    return _service.status()
