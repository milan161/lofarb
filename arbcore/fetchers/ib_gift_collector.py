#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GIFT Nifty 行情采集核心 —— IB 免费延迟流（reqMarketDataType=3），替代 NiftyTrader 网页爬虫。

[2026-11-30 东哥拍板] 本机 8000 主看板进程内起守护线程，每 5 分钟采一次写本机 gift_nifty_quotes 表。
  · 独立 clientId=92 连接：🔴 绝不在主看板 clientId=2 的连接上设 type3（会降级 XOP 夜盘免费实时盘口）。
  · 11-30 开盘实测：不设 type3 → IB 返回 354、0 tick（自动回退不成立）；显式 type3 → 持续延迟流有 66/67 bid/ask。
  · 标的：IB SGX NIFTYZ26（NIFTY/FUT/SGX/USD，conId=842383776，到期 2026-12-29，mult=2）。

🔴 安全边界：
  · 只 reqMarketDataType(3)；reqMktData(snapshot=False)；覆盖 placeOrder 抛异常。
  · 只写 gift_nifty_quotes 一张表（source='ib_delayed_rt3'），不碰任何交易状态。

取价口径（11-28/11-30 查实，勿改）：
  · tick 68 DELAYED_LAST = 最新价（写 price）
  · tick 75 DELAYED_CLOSE = 日线前收（写 prev_close）—— 正确前收基准；
    NiftyTrader 的 close=25995.5 不是前收（CSV 11-27 真实收盘 25763），已废弃。
  · change_pct = (price - prev_close) / prev_close * 100，与回测 CSV 涨跌幅同口径。
"""
from __future__ import annotations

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


HOST = "127.0.0.1"
PORTS = [4001, 4002, 7496, 7497]
# 默认 92（避开 test 91/inspect 88/8000 行情侧 2/8001 下单侧 1）；env 可覆盖；
# [2026-12-16] 326=被占用时 connect_collector 自动换高段号重试（见 arbcore/utils/ib_client_id.py）
CLIENT_ID = base_client_id("ARB_IB_GIFT_CLIENT_ID", 92)
REQ_ID = 92001
MARKET_DATA_TYPE = 3        # DELAYED 免费延迟流
BJ = timezone(timedelta(hours=8))
IST = timezone(timedelta(hours=5, minutes=30))
SOURCE = "ib_delayed_rt3"

T_LAST, T_BID, T_ASK = 68, 66, 67
T_HIGH, T_LOW, T_VOL, T_CLOSE, T_OPEN = 72, 73, 74, 75, 76

COLLECT_INTERVAL_SEC = 300  # 5 分钟，与旧 NiftyTrader cron 同频（延迟流本就 10~20 分钟延迟）

# 守护线程单例保护：MarketDataService 可能被重建，不能起多条 clientId=92 连接
_DAEMON_LOCK = threading.Lock()
_DAEMON_STARTED = False

# [2026-12-06 降噪] IB 网关未开告警抑制：首次失败打一条 + 恢复打一条 + 持续静默。
# 与 holding_service._ib_mcl_levels 同款状态翻转口径，避免开盘时段每 5 分钟刷 WARN。
_CONN_DOWN = False
_CONN_LOCK = threading.Lock()


def _log_conn_failed(msg: str) -> None:
    global _CONN_DOWN
    with _CONN_LOCK:
        was_down = _CONN_DOWN
        _CONN_DOWN = True
    if not was_down:
        logger.warning("[gift-ib] %s（后续同类静默，恢复会通知）", msg)


def _log_conn_recovered() -> None:
    global _CONN_DOWN
    with _CONN_LOCK:
        was_down = _CONN_DOWN
        _CONN_DOWN = False
    if was_down:
        logger.info("[gift-ib] IB 网关已恢复，GIFT 采集继续")


def resolve_db(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("ARB_MASTER_DB")
    if env:
        return env
    return r"D:\Study\ARB\_shared\arb_master.db"


def is_session_open_bj(now: datetime | None = None) -> bool:
    """NSE IX S1 05:15-15:40 IST / S2 16:05-02:45 IST = 北京 07:45-18:10 / 18:35-05:15。

    [2026-12-06 周末空转修复] 原实现只看小时窗口、不看星期：北京周日 16:12
    落在 07:45-18:10 内被误判开盘 → 每 5 分钟连一次本机 IB 网关，连不上就刷
    WARN（8001 日志面板里 16:12/16:17/16:22 三连）。NSE IX 周末休市窗口按
    北京时间 = 周六 05:15（周五 S2 结束）→ 周一 07:45（周一 S1 开始），
    期间直接跳过采集：不连 IB、不刷日志。
    """
    now = now or datetime.now(BJ)
    wd = now.weekday()          # 0=周一 ... 5=周六 6=周日
    hm = now.hour * 60 + now.minute
    if wd == 5 and hm >= 5 * 60 + 15:    # 周六 05:15 起 = 周五夜盘已收
        return False
    if wd == 6:                           # 周日全天休市
        return False
    if wd == 0 and hm < 7 * 60 + 45:      # 周一 07:45 前尚未开盘
        return False
    return ((7 * 60 + 45) <= hm <= (18 * 60 + 10)
            or (18 * 60 + 35) <= hm < (24 * 60)
            or hm < (5 * 60 + 15))


def build_contract() -> "Contract":
    c = Contract()
    c.symbol = "NIFTY"
    c.secType = "FUT"
    c.exchange = "SGX"
    c.currency = "USD"
    c.lastTradeDateOrContractMonth = "202612"   # 近月 Z26；换月另案，见 scripts/india_feeds/gift_roll.py
    c.multiplier = "2"
    return c


class GIFTCollector(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.quote = {
            "price": None, "prev_close": None, "open": None, "high": None,
            "low": None, "volume": None, "bid": None, "ask": None,
            "last_ts": None, "mode": None,
        }
        self.errors = []
        self.snapshot_done = threading.Event()

    # 硬保护：禁止下单与 snapshot
    def placeOrder(self, *args, **kwargs):
        raise RuntimeError("禁止下单：采集器只读行情")

    def reqMktData(self, reqId, contract, genericTickList, snapshot, regulatorySnapshot, mktDataOptions):
        if snapshot or regulatorySnapshot:
            raise RuntimeError("禁止 snapshot=True：只收延迟流")
        super().reqMktData(reqId, contract, genericTickList, False, False, mktDataOptions)

    def marketDataType(self, reqId, marketDataType):
        self.quote["mode"] = marketDataType

    def tickPrice(self, reqId, tickType, price, attrib):
        if price is None or float(price) < 0:
            return
        if tickType == T_LAST:
            self.quote["price"] = float(price)
            self.quote["last_ts"] = datetime.now(BJ)
        elif tickType == T_CLOSE:
            self.quote["prev_close"] = float(price)
        elif tickType == T_OPEN:
            self.quote["open"] = float(price)
        elif tickType == T_HIGH:
            self.quote["high"] = float(price)
        elif tickType == T_LOW:
            self.quote["low"] = float(price)
        elif tickType == T_BID:
            self.quote["bid"] = float(price)
        elif tickType == T_ASK:
            self.quote["ask"] = float(price)
        self.snapshot_done.set()

    def tickSize(self, reqId, tickType, size):
        if tickType == T_VOL:
            self.quote["volume"] = size

    def error(self, reqId, *args):
        # [2026-12-07] 兼容 ibapi 两套回调签名（9.73+ 带 errorTime，老式不带）。原签名写死 4 参，
        # ibapi 9.81 传 5 参时抛 TypeError，GIFT 采集的真实错误被异常盖掉。
        # 判别方式与 arbcore/fetchers/ib_reader.py 一致：第 2 参若是毫秒时间戳（>1e9）即为新式。
        if len(args) >= 2:
            if isinstance(args[0], (int, float)) and args[0] > 1e9:
                errorCode, errorString = args[1], (args[2] if len(args) > 2 else "")
            else:
                errorCode, errorString = args[0], args[1]
        else:
            return
        if errorCode in (2104, 2106, 1100, 1101, 1102, 2157, 2158, 2119, 2107):
            return
        self.errors.append((errorCode, errorString))


def ensure_table(conn: sqlite3.Connection) -> None:
    # 与旧 NiftyTrader 探针共用表；source 字段区分来源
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


def write_quote(db: str, q: dict) -> int:
    price, prev = q["price"], q["prev_close"]
    if not price or not prev:
        raise RuntimeError(f"无有效 price/prev_close: {q}")
    change_value = round(price - prev, 4)
    change_pct = round(change_value / prev * 100, 4)
    ts_bj = (q["last_ts"] or datetime.now(BJ)).strftime("%Y-%m-%d %H:%M:%S")
    ts_ist = (q["last_ts"] or datetime.now(BJ)).astimezone(IST).strftime("%Y-%m-%dT%H:%M:%S")
    conn = sqlite3.connect(db)
    try:
        ensure_table(conn)
        cur = conn.execute(
            "INSERT OR IGNORE INTO gift_nifty_quotes "
            "(quote_ts_bj, quote_ts_ist, price, prev_close, change_value, change_pct, "
            " open, high, low, source, delayed, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts_bj, ts_ist, price, prev, change_value, change_pct,
             q["open"], q["high"], q["low"], SOURCE, 1,
             datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# [2026-11-30 东哥定] GIFT 行情只有本机 IB 网关有（clientId=92 type3），ARM 上无 IB 连接。
# 为了让 164824 在 ARM 有真正分钟线（5/10/20 日可回看），本机每采一次就把当天的
# ib_delayed_rt3 快照增量推到 ARM 同一张表（按 quote_ts_bj+source 去重，绝不 DELETE）。
# ARM sampler 只读这张表里的最新 GIFT 快照算 HRV，绝不走 INDA ETF 代理。
ARM_GIFT_DB = '/home/ubuntu/arbtest/database/arb_master.db'
_ARM_GIFT_COLS = ('quote_ts_bj', 'quote_ts_ist', 'price', 'prev_close', 'change_value',
                  'change_pct', 'open', 'high', 'low', 'source', 'delayed', 'fetched_at')


def push_gift_quotes_to_arm(db: str, limit: int = 200) -> dict:
    """本机 → ARM 增量推 GIFT 延迟快照（INSERT，仅当同 ts+source 不存在）。失败只返回 dict。"""
    import base64
    import json
    import subprocess

    today = datetime.now().strftime('%Y-%m-%d')
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT " + ','.join(_ARM_GIFT_COLS) + " FROM gift_nifty_quotes "
            "WHERE source=? AND quote_ts_bj>=? ORDER BY quote_ts_bj DESC LIMIT ?",
            (SOURCE, today, limit)).fetchall()
    except Exception as e:
        return {"status": "error", "message": f"读本机 GIFT 快照失败: {e}"}
    finally:
        conn.close()
    if not rows:
        return {"status": "ok", "pushed": 0}

    payload = base64.b64encode(json.dumps([list(r) for r in rows]).encode('utf-8')).decode('ascii')
    cols = ','.join(_ARM_GIFT_COLS)
    placeholders = ','.join('?' * len(_ARM_GIFT_COLS))
    remote = """import sqlite3, json, base64
rows = json.loads(base64.b64decode('__PAYLOAD__').decode('utf-8'))
c = sqlite3.connect('__ARMDB__')
c.execute("CREATE TABLE IF NOT EXISTS gift_nifty_quotes (id INTEGER PRIMARY KEY AUTOINCREMENT, quote_ts_bj TEXT, quote_ts_ist TEXT, price REAL, prev_close REAL, change_value REAL, change_pct REAL, open REAL, high REAL, low REAL, source TEXT, delayed INTEGER, fetched_at TEXT)")
c.execute("CREATE INDEX IF NOT EXISTS idx_gift_quote_ts_source ON gift_nifty_quotes(quote_ts_bj, source)")
sql = "INSERT INTO gift_nifty_quotes (__COLS__) SELECT __PH__ WHERE NOT EXISTS (SELECT 1 FROM gift_nifty_quotes WHERE quote_ts_bj=? AND source=?)"
n = 0
for r in rows:
    cur = c.execute(sql, tuple(r) + (r[0], r[9]))
    n += cur.rowcount
c.commit()
print(json.dumps({'pushed': n}))
""".replace('__PAYLOAD__', payload).replace('__ARMDB__', ARM_GIFT_DB).replace('__COLS__', cols).replace('__PH__', placeholders)
    try:
        proc = subprocess.run(
            ['ssh', '-o', 'ConnectTimeout=15', '-o', 'BatchMode=yes', 'arm', 'python3 -'],
            input=remote, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            return {"status": "error", "message": (proc.stderr or proc.stdout or '').strip()[:200]}
        out = (proc.stdout or '').strip().splitlines()
        r = json.loads(out[-1]) if out else {"pushed": 0}
        return {"status": "ok", "pushed": r.get("pushed", 0)}
    except Exception as e:
        return {"status": "error", "message": str(e)[:200]}


# [2026-12-16] 326 换号后记住生效号：短连接每 5 分钟重建，若默认号仍被僵尸占用，
#   不必每次都从默认号撞一遍 326 再换（省一次失败连接 + 日志噪音）。
_ACTIVE_CLIENT_ID = None


def connect_collector():
    # [2026-12-16] clientId 可配 + 326 自动换号：旧进程残留占住默认号时，
    #   不在同号上死等，换高段号再试（最多换 3 次，避免无限换号）。
    global _ACTIVE_CLIENT_ID
    cid = _ACTIVE_CLIENT_ID or CLIENT_ID
    tried = {cid}
    for swap in range(4):
        for port in PORTS:
            c = GIFTCollector()
            try:
                c.connect(HOST, port, clientId=cid)
            except Exception as e:
                logger.debug("[gift-ib] 端口 %s 连接异常: %s", port, e)
                continue
            threading.Thread(target=c.run, daemon=True, name="gift-ib-run").start()
            time.sleep(1.5)
            # 326=clientId 被占用 ⇒ 断干净、换号，跳出端口循环重来
            if any(code == CLIENT_ID_IN_USE for code, _ in getattr(c, "errors", [])):
                logger.warning("[gift-ib] clientId=%s 被占用(326)，换号重试(%s/3)", cid, swap + 1)
                try:
                    c.disconnect()
                except Exception as e:
                    silent_failures.note('arbcore.fetchers.ib_gift_collector.connect_collector.326', e)
                new_cid = alt_client_id(tried)
                tried.add(new_cid)
                cid = new_cid
                _ACTIVE_CLIENT_ID = cid   # 记住换后的号，下次采集直接用
                break
            if not c.isConnected():
                logger.debug("[gift-ib] 端口 %s 未连上", port)
                try:
                    c.disconnect()
                except Exception as e:
                    silent_failures.note('arbcore.fetchers.ib_gift_collector.connect_collector', e)
                continue
            # [2026-12-25] 登记统一退出清理：Ctrl+C 时 daemon 线程 finally 不一定跑，
            #   进程退出/atexit/SIGINT 由 registry 兜底 disconnect，防 IB 残留连接。
            try:
                from arbcore.utils.ib_conn_registry import register as _ib_reg
                _ib_reg(c, "gift_ib")
            except Exception:
                pass
            return c
        else:
            # 所有端口都试过且未遇 326 ⇒ 网关没开/其它故障，不再换号
            return None
    return None


def fetch_once(app: GIFTCollector, wait_sec: float = 5.0) -> dict:
    app.snapshot_done.clear()
    app.quote = {k: None for k in app.quote}
    app.reqMarketDataType(MARKET_DATA_TYPE)   # 🔴 独立连接上设，绝不碰主看板那条
    time.sleep(0.3)
    app.reqMktData(REQ_ID, build_contract(), "", False, False, [])
    app.snapshot_done.wait(timeout=wait_sec)
    time.sleep(0.5)     # 多收几个 tick（OHLC 可能在 LAST 之后到）
    app.cancelMktData(REQ_ID)
    return dict(app.quote)


def collect_once(db: str | None = None, wait_sec: float = 5.0,
                 session_only: bool = True, dry_run: bool = False) -> dict:
    """采一次写表。返回 dict(ok, rows, skipped/error, quote)。

    🔴 每次采集新建/断开连接（clientId=92），不维持长连接——避免僵尸 socket 占住 clientId。
    """
    result: dict = {"ok": False, "rows": 0, "quote": None, "error": None, "skipped": None}
    if not IBAPI_AVAILABLE:
        result["error"] = "ibapi 未安装（用 src/ArbDashboard/.venv 的 python）"
        return result
    if session_only and not is_session_open_bj():
        result["ok"] = True
        result["skipped"] = "closed"
        return result

    app = connect_collector()
    if app is None:
        result["error"] = "连不上本机 IB 网关（4001/4002/7496/7497）"
        result["conn_error"] = True          # 已由状态翻转抑制打过，守护线程不再重复打
        _log_conn_failed(result["error"])
        return result
    _log_conn_recovered()                    # 连上即视为恢复（首次/恢复各打一条）
    try:
        q = fetch_once(app, wait_sec=wait_sec)
        result["quote"] = q
        if not q.get("price") or not q.get("prev_close"):
            result["error"] = f"无有效报价 errors={app.errors}"
            return result
        if dry_run:
            result["ok"] = True
            result["skipped"] = "dry-run"
            return result
        n = write_quote(resolve_db(db), q)
        result["ok"] = True
        result["rows"] = n
        if n > 0:
            # 分钟线链路：本机 GIFT → ARM（只读增量，失败不影响本机采集）
            result["arm_push"] = push_gift_quotes_to_arm(resolve_db(db))
        return result
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        logger.warning("[gift-ib] 采集异常: %s", result["error"])
        return result
    finally:
        try:
            app.disconnect()
        except Exception as e:
            silent_failures.note('arbcore.fetchers.ib_gift_collector.collect_once', e)


def _daemon_loop(db: str | None, interval_sec: int, stop_event: threading.Event) -> None:
    logger.info("[gift-ib] 守护线程启动：独立 clientId=%s、type3、每 %ss 一次、source=%s",
                CLIENT_ID, interval_sec, SOURCE)
    while not stop_event.is_set():
        started = time.monotonic()
        try:
            r = collect_once(db=db)
            if r["skipped"] == "closed":
                pass  # 非交易时段静默跳过，不刷日志
            elif r["ok"]:
                logger.info("[gift-ib] LAST=%s 前收=%s 涨跌=%+.4f%% 写库 %s 行 mode=%s",
                            (r["quote"] or {}).get("price"),
                            (r["quote"] or {}).get("prev_close"),
                            round(((r["quote"] or {}).get("price", 0) or 0)
                                  / ((r["quote"] or {}).get("prev_close", 1) or 1) * 100 - 100, 4),
                            r["rows"], (r["quote"] or {}).get("mode"))
            elif not r.get("conn_error"):
                # 连接失败已由 _log_conn_failed 状态翻转打过（首次一条），这里只报其他失败
                logger.warning("[gift-ib] 采集失败: %s", r["error"])
        except Exception:
            logger.exception("[gift-ib] 守护线程未捕获异常（已继续）")
        remain = interval_sec - (time.monotonic() - started)
        if remain > 0:
            stop_event.wait(remain)   # 可被 stop 立即唤醒，避免 sleep 阻塞退出


_STOP_EVENT: threading.Event | None = None


def start_gift_collector(db_path: str | None = None, interval_sec: int = COLLECT_INTERVAL_SEC) -> bool:
    """由本机 8000 主看板启动时调用；幂等，重复调用不会起第二条 clientId=92 连接。

    返回 True=已启动/已在运行；False=环境不支持（如 ARM DASHBOARD_MODE 无 IB 网关）。
    """
    global _DAEMON_STARTED, _STOP_EVENT
    if not IBAPI_AVAILABLE:
        logger.info("[gift-ib] ibapi 未安装，跳过 GIFT 采集守护（印度 HRV 将无报价）")
        return False
    with _DAEMON_LOCK:
        if _DAEMON_STARTED:
            return True
        _STOP_EVENT = threading.Event()
        threading.Thread(target=_daemon_loop, args=(db_path, interval_sec, _STOP_EVENT),
                         daemon=True, name="gift-ib-collector").start()
        _DAEMON_STARTED = True
    return True


def stop_gift_collector() -> None:
    if _STOP_EVENT is not None:
        _STOP_EVENT.set()
