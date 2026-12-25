# -*- coding: utf-8 -*-
"""Nifty（SGX Nifty 期货延迟流）常驻采集器 —— 全系统唯一 Nifty 连接（clientId=92）。

[2026-12-25 东哥定·架构统一]
  旧结构是两条连接干一件事：8000 每 5 分钟短连接(92) 抓一拍 + 8001 懒连接(97) 供 3s 曲线，
  命名还分裂成 GIFT/Nifty 两个叫法。现合并为本条常驻连接：
  · 只要 8000 启动且 IB 网关可达就一直连着收 tick（reqMarketDataType(3) 免费延迟流，约 3s 一条）。
  · **分钟入库（无论任何页面开没开）**：每分钟 1 行写 `gift_nifty_quotes`（表名历史遗留，
    语义=Nifty 延迟快照），并增量推 ARM——ARM 采不到 Nifty（新浪无源），164824 的分钟
    折价/HRV 全靠本表。8000 曲线 / 8001 雷达-印度都用这里的分钟价（gift_price 前向匹配）。
  · **3s 价格不入库**：只留内存快照 get_snapshot()，供 8001 实盘监控盘口表+曲线
    （HTTP /api/market/nifty/rt → 8001 /api/arb_radar/nifty_quote）。
  · 8001 的 97 连接已删除（services/ib_nifty_quote.py 改为读本快照的薄客户端）。

口径（与 holding_service 印度 HRV 同式）：change_pct = (price − prev_close) / prev_close × 100。
安全边界：只读行情，placeOrder/globalCancel 直接抛异常；写库只 INSERT 快照行，不碰交易状态。
"""
from __future__ import annotations

import calendar
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

try:
    from ibapi.client import EClient
    from ibapi.wrapper import EWrapper
    from ibapi.contract import Contract
    IBAPI_AVAILABLE = True
except ImportError:  # 本机 8000 venv 未装 ibapi 时不能拖垮主服务，只降级
    IBAPI_AVAILABLE = False

    class EWrapper:  # type: ignore[no-redef]
        pass

    class EClient:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs):
            pass

    class Contract:  # type: ignore[no-redef]
        pass

try:
    from arbcore.utils.ib_client_id import base_client_id, alt_client_id, CLIENT_ID_IN_USE
    from arbcore.utils import silent_failures
except Exception:  # pragma: no cover
    base_client_id = lambda env, default: default  # noqa: E731
    alt_client_id = None  # type: ignore
    CLIENT_ID_IN_USE = 326
    silent_failures = None  # type: ignore

HOST = "127.0.0.1"
PORTS = [4001, 4002, 7496, 7497]
# [2026-12-25] 92 = 全系统唯一 Nifty 连接（8001 旧 97 已删）。env 名沿用防断配置。
CLIENT_ID = base_client_id("ARB_IB_GIFT_CLIENT_ID", 92)
REQ_ID = 92001
MARKET_DATA_TYPE = 3        # DELAYED 免费延迟流
BJ = timezone(timedelta(hours=8))
IST = timezone(timedelta(hours=5, minutes=30))
SOURCE = "ib_delayed_rt3"   # DB source 值保持不变（去重键，不能改）

T_LAST, T_BID, T_ASK = 68, 66, 67
T_HIGH, T_LOW, T_VOL, T_CLOSE, T_OPEN = 72, 73, 74, 75, 76
# 实时型 tick（万一网关给实时）与延迟型一并认
_T_LAST_ALL = (4, 68)
_T_CLOSE_ALL = (9, 75)
_T_OPEN_ALL = (14, 76)
_T_HIGH_ALL = (7, 72)
_T_LOW_ALL = (8, 73)
_T_BID_ALL = (1, 66)
_T_ASK_ALL = (2, 67)

ARM_PUSH_INTERVAL_SEC = 300      # 每 5 分钟把当天分钟行增量推 ARM（失败不影响本机）
GUARD_TICK_SEC = 2.0
RECONNECT_IDLE_SEC = 30.0        # 网关没开时的安静重试间隔（不在交易时段刷屏）
RECONNECT_SESSION_SEC = 3.0      # 交易时段断线快速重连
STALE_SEC = 90.0                 # 快照超 90s 无 tick 视为过期（延迟流 ~3s 一条）

# 守护线程单例保护：MarketDataService 可能被重建，不能起多条 clientId=92 连接
_DAEMON_LOCK = threading.Lock()
_DAEMON_STARTED = False
_STOP_EVENT: threading.Event | None = None

# [2026-12-06 降噪] 网关未开：首次失败一条 + 恢复一条 + 持续静默
_CONN_DOWN = False
_CONN_LOCK = threading.Lock()


def _log_conn_failed(msg: str) -> None:
    global _CONN_DOWN
    with _CONN_LOCK:
        was_down = _CONN_DOWN
        _CONN_DOWN = True
    if not was_down:
        logger.warning("[nifty-ib] %s（后续同类静默，恢复会通知）", msg)


def _log_conn_recovered() -> None:
    global _CONN_DOWN
    with _CONN_LOCK:
        was_down = _CONN_DOWN
        _CONN_DOWN = False
    if was_down:
        logger.info("[nifty-ib] IB 网关已恢复，Nifty 采集继续")


def resolve_db(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("ARB_MASTER_DB")
    if env:
        return env
    return r"D:\Study\ARB\_shared\arb_master.db"


def is_session_open_bj(now: datetime | None = None) -> bool:
    """NSE IX S1 05:15-15:40 IST / S2 16:05-02:45 IST = 北京 07:45-18:10 / 18:35-05:15。
    周末（北京周六 05:15 → 周一 07:45）休市。仅用于日志降噪/重连节奏，不拦采集——
    [2026-12-25 东哥定] IB 开着就必须连着收，有没有 tick 由市场自己决定。
    """
    now = now or datetime.now(BJ)
    wd = now.weekday()
    hm = now.hour * 60 + now.minute
    if wd == 5 and hm >= 5 * 60 + 15:
        return False
    if wd == 6:
        return False
    if wd == 0 and hm < 7 * 60 + 45:
        return False
    return ((7 * 60 + 45) <= hm <= (18 * 60 + 10)
            or (18 * 60 + 35) <= hm < (24 * 60)
            or hm < (5 * 60 + 15))


def _last_tuesday(year: int, month: int):
    days = [d for d in calendar.Calendar().itermonthdates(year, month) if d.month == month]
    tues = [d for d in days if d.weekday() == 1]
    return tues[-1]


def active_contract_month(now: Optional[datetime] = None):
    """Nifty 近月合约 (YYYYMM, expiry_date)。到期日当天仍算当月，次日换下月。"""
    d = now or datetime.now(BJ)
    y, m = d.year, d.month
    for _ in range(3):
        exp = _last_tuesday(y, m)
        if d.date() <= exp:
            return f"{y:04d}{m:02d}", exp
        m += 1
        if m > 12:
            m = 1
            y += 1
    return f"{y:04d}{m:02d}", _last_tuesday(y, m)


def build_contract(month: str | None = None) -> "Contract":
    c = Contract()
    c.symbol = "NIFTY"
    c.secType = "FUT"
    c.exchange = "SGX"
    c.currency = "USD"
    c.lastTradeDateOrContractMonth = month or active_contract_month()[0]
    c.multiplier = "2"
    return c


class NiftyCollector(EWrapper, EClient):
    """常驻延迟流客户端：只订行情、不下单；tick 累积到分钟桶，由守护线程落库。"""

    def __init__(self):
        EClient.__init__(self, self)
        self.lock = threading.Lock()
        self.price: Optional[float] = None
        self.prev_close: Optional[float] = None
        self.bid: Optional[float] = None
        self.ask: Optional[float] = None
        self.last_ts: Optional[float] = None
        self.mode: Optional[int] = None
        self.contract_month: Optional[str] = None
        self.errors: list = []
        # 分钟桶：minute='YYYY-MM-DD HH:MM'，分钟切换时上一桶封口（sealed）待落库
        self.min_key: Optional[str] = None
        self.min_open: Optional[float] = None
        self.min_high: Optional[float] = None
        self.min_low: Optional[float] = None
        self.min_last: Optional[float] = None
        self.min_prev_close: Optional[float] = None
        self.sealed: Optional[tuple] = None   # (minute_key, open, high, low, last, prev_close)

    # 🔴 硬保护：只读行情，禁止任何下单/撤单/快照单
    def placeOrder(self, *args, **kwargs):
        raise RuntimeError("nifty 采集器只读行情，禁止 placeOrder")

    def globalCancel(self, *args, **kwargs):
        raise RuntimeError("nifty 采集器只读行情，禁止 globalCancel")

    def reqMktData(self, reqId, contract, genericTickList, snapshot, regulatorySnapshot, mktDataOptions):
        if snapshot or regulatorySnapshot:
            raise RuntimeError("禁止 snapshot=True：只收延迟流")
        super().reqMktData(reqId, contract, genericTickList, False, False, mktDataOptions)

    def marketDataType(self, reqId, marketDataType):
        with self.lock:
            self.mode = marketDataType

    def tickPrice(self, reqId, tickType, price, attrib):
        if price is None:
            return
        p = float(price)
        if p <= 0:
            return
        now = time.time()
        with self.lock:
            if tickType in _T_LAST_ALL:
                self.price = p
                self.last_ts = now
                self._minute_add(p, now)
            elif tickType in _T_CLOSE_ALL:
                self.prev_close = p
                if self.min_prev_close is None:
                    self.min_prev_close = p
            elif tickType in _T_OPEN_ALL:
                pass  # 分钟桶的 open 用本分钟首笔 last，不取日开盘
            elif tickType in _T_BID_ALL:
                self.bid = p
            elif tickType in _T_ASK_ALL:
                self.ask = p

    def _minute_add(self, p: float, now: float) -> None:
        """调用方须持锁。分钟切换 ⇒ 旧桶封口（sealed），由守护线程落库。"""
        key = datetime.fromtimestamp(now, BJ).strftime("%Y-%m-%d %H:%M")
        if self.min_key is not None and key != self.min_key:
            self.sealed = (self.min_key, self.min_open, self.min_high,
                           self.min_low, self.min_last, self.min_prev_close)
            self.min_key = key
            self.min_open = self.min_high = self.min_low = self.min_last = p
        elif self.min_key is None:
            self.min_key = key
            self.min_open = self.min_high = self.min_low = self.min_last = p
        else:
            self.min_high = max(self.min_high, p) if self.min_high is not None else p
            self.min_low = min(self.min_low, p) if self.min_low is not None else p
            self.min_last = p

    def error(self, reqId, *args):
        # 兼容 ibapi 两套回调签名（9.73+ 带 errorTime）
        if len(args) >= 2:
            if isinstance(args[0], (int, float)) and args[0] > 1e9:
                code, msg = args[1], (args[2] if len(args) > 2 else "")
            else:
                code, msg = args[0], args[1]
        else:
            return
        if code is None or code in (2104, 2106, 1100, 1101, 1102, 2157, 2158, 2119, 2107):
            return
        with self.lock:
            self.errors.append((code, str(msg)[:120]))


_NIFTY_STATE: Dict[str, Any] = {
    "app": None,
    "client_id": CLIENT_ID,
    "db_path": None,
    "last_push_ts": 0.0,
}
_STATE_LOCK = threading.Lock()


def _take_sealed():
    with _STATE_LOCK:
        app: Optional[NiftyCollector] = _NIFTY_STATE.get("app")
    if app is None:
        return None
    with app.lock:
        sealed = app.sealed
        app.sealed = None
    return sealed


def ensure_table(conn: sqlite3.Connection) -> None:
    # 表名 gift_nifty_quotes 为历史遗留（唯一真相=Nifty 延迟快照），改名需迁 ARM，保持不动
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gift_nifty_quotes ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, quote_ts_bj TEXT, quote_ts_ist TEXT, "
        "price REAL, prev_close REAL, change_value REAL, change_pct REAL, "
        "open REAL, high REAL, low REAL, source TEXT, delayed INTEGER, fetched_at TEXT)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_quote_ts "
        "ON gift_nifty_quotes(quote_ts_bj)"
    )


def write_minute_row(db: str, minute_key: str, o: float, h: float, l: float,
                     last: float, prev_close: Optional[float]) -> int:
    """分钟行入库（INSERT OR IGNORE，quote_ts_bj=分钟末 :00）。返回写入行数。"""
    if not last or last <= 0:
        return 0
    prev = prev_close if (prev_close and prev_close > 0) else None
    change_value = round(last - prev, 4) if prev else None
    change_pct = round(change_value / prev * 100, 4) if prev else None
    ts_bj = f"{minute_key}:00"
    ts_ist = (datetime.strptime(minute_key, "%Y-%m-%d %H:%M")
              .replace(tzinfo=BJ).astimezone(IST).strftime("%Y-%m-%dT%H:%M:%S"))
    conn = sqlite3.connect(db, timeout=5)
    try:
        ensure_table(conn)
        cur = conn.execute(
            "INSERT OR IGNORE INTO gift_nifty_quotes "
            "(quote_ts_bj, quote_ts_ist, price, prev_close, change_value, change_pct, "
            " open, high, low, source, delayed, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts_bj, ts_ist, last, prev, change_value, change_pct,
             o, h, l, SOURCE, 1, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def push_nifty_quotes_to_arm(db: str, limit: int = 400) -> dict:
    """本机 → ARM 增量推 Nifty 分钟快照（INSERT，仅当同 ts 不存在）。失败只返回 dict。"""
    import base64
    import json
    import subprocess

    today = datetime.now().strftime('%Y-%m-%d')
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT quote_ts_bj, quote_ts_ist, price, prev_close, change_value, change_pct, "
            "open, high, low, source, delayed, fetched_at FROM gift_nifty_quotes "
            "WHERE source=? AND quote_ts_bj>=? ORDER BY quote_ts_bj DESC LIMIT ?",
            (SOURCE, today, limit)).fetchall()
    except Exception as e:
        return {"status": "error", "message": f"读本机 Nifty 快照失败: {e}"}
    finally:
        conn.close()
    if not rows:
        return {"status": "ok", "pushed": 0}

    payload = base64.b64encode(json.dumps([list(r) for r in rows]).encode('utf-8')).decode('ascii')
    cols = ('quote_ts_bj', 'quote_ts_ist', 'price', 'prev_close', 'change_value',
            'change_pct', 'open', 'high', 'low', 'source', 'delayed', 'fetched_at')
    col_csv = ','.join(cols)
    ph = ','.join('?' * len(cols))
    # ARM 侧沿用「同 ts+source 不存在才 INSERT」去重（该表历史上有多个 source，不能建 ts 唯一索引）
    remote = f"""import sqlite3, json, base64
rows = json.loads(base64.b64decode('{payload}').decode('utf-8'))
c = sqlite3.connect('/home/ubuntu/arbtest/database/arb_master.db')
c.execute('''CREATE TABLE IF NOT EXISTS gift_nifty_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, quote_ts_bj TEXT, quote_ts_ist TEXT,
    price REAL, prev_close REAL, change_value REAL, change_pct REAL,
    open REAL, high REAL, low REAL, source TEXT, delayed INTEGER, fetched_at TEXT)''')
c.execute('CREATE INDEX IF NOT EXISTS idx_gift_quote_ts_source ON gift_nifty_quotes(quote_ts_bj, source)')
sql = "INSERT INTO gift_nifty_quotes ({col_csv}) SELECT {ph} WHERE NOT EXISTS (SELECT 1 FROM gift_nifty_quotes WHERE quote_ts_bj=? AND source=?)"
n = 0
for r in rows:
    cur = c.execute(sql, tuple(r) + (r[0], r[9]))
    n += cur.rowcount
c.commit()
print(json.dumps({{'pushed': n}}))
"""
    try:
        r = subprocess.run(
            ['ssh', '-o', 'ConnectTimeout=15', '-o', 'BatchMode=yes', 'arm', 'python3 -'],
            input=remote.encode('utf-8'), capture_output=True, timeout=30)
        if r.returncode != 0:
            return {"status": "error", "message": (r.stderr or r.stdout or b'').decode('utf-8', 'ignore').strip()[:200]}
        out = (r.stdout or b'').decode('utf-8', 'ignore').strip().splitlines()
        import json as _json
        ret = _json.loads(out[-1]) if out else {"pushed": 0}
        return {"status": "ok", "pushed": ret.get("pushed", 0)}
    except Exception as e:
        return {"status": "error", "message": str(e)[:200]}


def get_snapshot() -> Dict[str, Any]:
    """3s 内存快照（8001 实盘监控盘口表/曲线用；不读库、不写库）。"""
    out: Dict[str, Any] = {
        "ok": False, "price": None, "prev_close": None, "change_pct": None,
        "ts": None, "age_sec": None, "source": SOURCE, "mode": None,
        "contract": None, "connected": False, "reason": "",
    }
    with _STATE_LOCK:
        app: Optional[NiftyCollector] = _NIFTY_STATE.get("app")
    if app is None or not app.isConnected():
        out["reason"] = "IB 未连接（网关未开或 8000 未连 Nifty）"
        return out
    with app.lock:
        price, prev = app.price, app.prev_close
        last_ts, mode = app.last_ts, app.mode
        month = app.contract_month
    out.update(price=price, prev_close=prev, mode=mode,
               contract=f"NIFTY {month}" if month else None, connected=True)
    if last_ts:
        age = max(0.0, time.time() - last_ts)
        out["age_sec"] = round(age, 1)
        out["ts"] = datetime.fromtimestamp(last_ts, BJ).strftime("%Y-%m-%d %H:%M:%S")
        out["stale"] = age > STALE_SEC
    if not (price and prev and prev > 0):
        out["reason"] = "尚未收到 DELAYED_LAST / DELAYED_CLOSE"
        return out
    if out.get("stale"):
        out["reason"] = f"报价过期 {out['age_sec']}s（> {int(STALE_SEC)}s）"
        return out
    out.update(ok=True, change_pct=round((price - prev) / prev * 100.0, 4), reason="")
    return out


def _subscribe(app: NiftyCollector, month: str) -> None:
    app.reqMarketDataType(MARKET_DATA_TYPE)
    time.sleep(0.2)
    app.reqMktData(REQ_ID, build_contract(month), "", False, False, [])
    app.contract_month = month


def _connect_once() -> Optional[NiftyCollector]:
    """连 IB 网关并订阅延迟流；326 自动换号（最多 4 次）。"""
    if not IBAPI_AVAILABLE:
        return None
    with _STATE_LOCK:
        cid = _NIFTY_STATE.get("client_id") or CLIENT_ID
    tried = {cid}
    for _ in range(4):
        for port in PORTS:
            app = NiftyCollector()
            try:
                app.connect(HOST, port, clientId=cid)
            except Exception as e:
                logger.debug("[nifty-ib] 端口 %s 连接异常: %s", port, e)
                continue
            threading.Thread(target=app.run, daemon=True, name="nifty-ib-run").start()
            time.sleep(1.0)
            with app.lock:
                errs = list(app.errors)
            if any(code == CLIENT_ID_IN_USE for code, _ in errs):
                logger.warning("[nifty-ib] clientId=%s 被占用(326)，换号重试", cid)
                try:
                    app.disconnect()
                except Exception:
                    if silent_failures:
                        silent_failures.note('arbcore.fetchers.ib_nifty_collector.connect.326', None)
                if alt_client_id is None:
                    return None
                new_cid = alt_client_id(tried)
                tried.add(new_cid)
                cid = new_cid
                with _STATE_LOCK:
                    _NIFTY_STATE["client_id"] = cid
                break
            if not app.isConnected():
                try:
                    app.disconnect()
                except Exception:
                    pass
                continue
            try:
                from arbcore.utils.ib_conn_registry import register as _ib_reg
                _ib_reg(app, "nifty_92")
            except Exception:
                pass
            _log_conn_recovered()
            return app
        else:
            return None
    return None


def _flush_sealed(db: str) -> None:
    sealed = _take_sealed()
    if not sealed:
        return
    minute_key, o, h, l, last, prev = sealed
    try:
        n = write_minute_row(db, minute_key, o, h, l, last, prev)
        if n > 0:
            logger.info("[nifty-ib] 分钟行 %s:00 price=%s 写库", minute_key, last)
    except Exception as e:
        if silent_failures:
            silent_failures.note('arbcore.fetchers.ib_nifty_collector.flush', e)
        logger.warning("[nifty-ib] 分钟行落库失败: %s", e)


def _guard_loop(stop_event: threading.Event) -> None:
    db = _NIFTY_STATE.get("db_path") or resolve_db()
    logger.info("[nifty-ib] 常驻守护启动：clientId=%s type3 延迟流 Nifty（分钟入库 + 3s 快照）",
                _NIFTY_STATE.get("client_id") or CLIENT_ID)
    while not stop_event.is_set():
        with _STATE_LOCK:
            app: Optional[NiftyCollector] = _NIFTY_STATE.get("app")
        if app is None or not app.isConnected():
            if app is not None:
                try:
                    app.disconnect()
                except Exception:
                    pass
            app = _connect_once()
            with _STATE_LOCK:
                _NIFTY_STATE["app"] = app
            if app is None:
                _log_conn_failed("连不上本机 IB 网关（4001/4002/7496/7497），Nifty 采集待命")
                gap = RECONNECT_SESSION_SEC if is_session_open_bj() else RECONNECT_IDLE_SEC
                stop_event.wait(gap)
                continue
            month, _exp = active_contract_month()
            try:
                _subscribe(app, month)
                logger.info("[nifty-ib] ✅ 已订阅 NIFTY %s（延迟流）", month)
            except Exception as e:
                logger.warning("[nifty-ib] 订阅失败: %s", e)
                try:
                    app.disconnect()
                except Exception:
                    pass
                with _STATE_LOCK:
                    _NIFTY_STATE["app"] = None
                stop_event.wait(RECONNECT_SESSION_SEC)
                continue
        else:
            # 换月检查
            month, _exp = active_contract_month()
            if app.contract_month and app.contract_month != month:
                try:
                    app.cancelMktData(REQ_ID)
                    time.sleep(0.2)
                    _subscribe(app, month)
                    logger.info("[nifty-ib] 换月订阅 %s → %s", app.contract_month, month)
                except Exception as e:
                    logger.warning("[nifty-ib] 换月订阅失败: %s", e)
        # 分钟行落库（有封口桶就写）
        try:
            _flush_sealed(db)
        except Exception:
            pass
        # 周期性推 ARM（异步短线程单飞，避免 30s SSH 超时阻塞落库/重连）
        now = time.monotonic()
        if (now - _NIFTY_STATE.get("last_push_ts", 0.0) >= ARM_PUSH_INTERVAL_SEC
                and not _NIFTY_STATE.get("arm_push_inflight")):
            _NIFTY_STATE["last_push_ts"] = now
            _NIFTY_STATE["arm_push_inflight"] = True
            def _bg_push_nifty(_db=db):
                try:
                    push_nifty_quotes_to_arm(_db)
                except Exception as _pe:
                    if silent_failures:
                        silent_failures.note('arbcore.fetchers.ib_nifty_collector.push', _pe)
                finally:
                    _NIFTY_STATE["arm_push_inflight"] = False
            threading.Thread(target=_bg_push_nifty, daemon=True, name="nifty-arm-push").start()
        stop_event.wait(GUARD_TICK_SEC)
    # 退出：封口桶尽力落库 + 断开（registry 兜底）
    try:
        _flush_sealed(_NIFTY_STATE.get("db_path") or resolve_db())
    except Exception:
        pass
    with _STATE_LOCK:
        app = _NIFTY_STATE.get("app")
        _NIFTY_STATE["app"] = None
    if app is not None:
        try:
            app.disconnect()
        except Exception:
            pass


def start_nifty_collector(db_path: str | None = None) -> bool:
    """8000 启动时调用；幂等。返回 True=已启动/在跑；False=环境不支持。"""
    global _DAEMON_STARTED, _STOP_EVENT
    if not IBAPI_AVAILABLE:
        logger.info("[nifty-ib] ibapi 未安装，跳过 Nifty 采集（印度 HRV 将无报价）")
        return False
    with _DAEMON_LOCK:
        if _DAEMON_STARTED:
            return True
        _NIFTY_STATE["db_path"] = db_path or resolve_db(db_path)
        _STOP_EVENT = threading.Event()
        _th = threading.Thread(target=_guard_loop, args=(_STOP_EVENT,),
                               daemon=True, name="nifty-ib-collector")
        _NIFTY_STATE["daemon_thread"] = _th
        _th.start()
        _DAEMON_STARTED = True
    return True


def stop_nifty_collector(timeout: float = 3.0) -> None:
    global _DAEMON_STARTED
    if _STOP_EVENT is not None:
        _STOP_EVENT.set()
    with _DAEMON_LOCK:
        _th = _NIFTY_STATE.get("daemon_thread")
        _DAEMON_STARTED = False
    if _th is not None and _th.is_alive() and _th is not threading.current_thread():
        _th.join(timeout=timeout)


def collect_once(db: str | None = None, wait_sec: float = 5.0,
                 session_only: bool = True, dry_run: bool = False) -> dict:
    """兼容旧接口：取当前内存快照并把已封口分钟桶落库。返回 dict(ok, rows, quote, ...)。"""
    result: Dict[str, Any] = {"ok": False, "rows": 0, "quote": None, "error": None, "skipped": None}
    if not IBAPI_AVAILABLE:
        result["error"] = "ibapi 未安装"
        return result
    if session_only and not is_session_open_bj():
        result["ok"] = True
        result["skipped"] = "closed"
        return result
    snap = get_snapshot()
    result["quote"] = {"price": snap.get("price"), "prev_close": snap.get("prev_close"),
                       "mode": snap.get("mode"), "last_ts": None}
    if not snap.get("ok"):
        result["error"] = snap.get("reason") or "无有效报价"
        result["conn_error"] = not snap.get("connected")
        return result
    if dry_run:
        result["ok"] = True
        result["skipped"] = "dry-run"
        return result
    _flush_sealed(resolve_db(db))
    result["ok"] = True
    return result
