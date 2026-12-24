# -*- coding: utf-8 -*-
"""[2026-12-19 东哥拍板] 启动门禁（开机健康检查）后端聚合。

背景
────
东哥开机时间不确定，且 09:30-09:41 数据失真的根因是「T-1 hsv 还没从 ARM 拉回本机，
估值静默退回 T-2 基准」。⇒ 开机后浏览器先打开门禁页（/startup），把「开盘前必须就绪的
数据/客户端」逐项摆出来：全绿才让点「进入主看板」；未就绪默认等待（不误导），
另给「跳过等待」（周末/节假日调试用）。`start_dashboard.bat` 已去掉人工确认客户端的
pre-flight，改由本模块自动探测。

口径（东哥 2026-12-19 定）
────────────────────────
* 必须项（红，不通过默认不让进）：
    - 客户端：IB Gateway / 富途 OpenD / 银河QMT 必须已运行（程序自动后台检测）
    - 数据：T-1 hsv（三原油）、CL 冻结价（估值分母）、今日 woody 因子、今日人民币中间价、
      [AI-2026-12-21] 从ARM同步分钟采样行情（提示项，只看是否已补历史分钟、不展开基金细节）
* 提示项（黄，不拦）：通达信（只用于 162411 套利，不要求每天开）、LOFTrader(8001)。
* 非交易日（周末/节假日）：顶部标「今日非交易日」；今日 woody / 今日中间价不要求（跳过）；
  最近交易日的 hsv / 冻结价照常展示。
* 全部**实时查库 / 探活**，不读 access_sync_status 标记位（那些标记会被 refresh-morning
  清空，不代表真值；真值只看数据行在不在）。
* 每一项恒带 detail（人话，当前实际值）+ hint（没通过时该怎么办）。
"""
from __future__ import annotations

import logging
import os
import socket
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger("ArbTest")

# 探活结果短缓存（门禁页 3s 轮询；端口/进程探测不必每次都打）
PROBE_TTL = 5.0
_probe_cache: Dict[str, Any] = {}
_probe_lock = threading.Lock()

# 本地客户端默认地址（与 futu_reader / ib_mcl_quote 默认值一致）
FUTU_HOST = os.environ.get("FUTU_HOST", "127.0.0.1")
FUTU_PORT = int(os.environ.get("FUTU_PORT", "11111"))
QMT_PIPE_DEFAULT = r"\\.\pipe\LOFTraderBridge_v07g"
TRADER_PORT = 8001

# 原油三基金（兜底；优先从 unified_fund_list.holding_kind='oil' 动态取）
_OIL_CODES_FALLBACK = ("160723", "161129", "501018")


def _cached(key: str, fn, ttl: float = PROBE_TTL):
    now = time.time()
    with _probe_lock:
        hit = _probe_cache.get(key)
        if hit and (now - hit[0]) < ttl:
            return hit[1]
    val = fn()
    with _probe_lock:
        _probe_cache[key] = (now, val)
    return val


def _tcp_alive(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _pipe_alive(pipe_name: Optional[str] = None, wait_ms: int = 150) -> bool:
    """Windows 命名管道是否存在（= 银河QMT 客户端 + 桥接策略 v0.7.4 在跑）。

    用 WaitNamedPipeW：只探「有没有实例在等连接」，不真正读写管道，不干扰 QMT 策略端。
    """
    name = pipe_name or os.environ.get("QMT_BRIDGE_PIPE") or QMT_PIPE_DEFAULT
    if os.name != "nt":
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.WaitNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        k32.WaitNamedPipeW.restype = ctypes.c_int
        return bool(k32.WaitNamedPipeW(name, int(wait_ms)))
    except Exception as e:  # noqa: BLE001 — 探测失败按「未运行」处理（fail-closed）
        logger.debug("[startup] QMT 管道探测异常: %s", e)
        return False


def _proc_running(names) -> bool:
    """进程名（小写，含 .exe）是否有任一在跑。"""
    want = {str(n).lower() for n in names}
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            nm = (p.info.get("name") or "").lower()
            if nm in want:
                return True
    except Exception as e:  # noqa: BLE001
        logger.debug("[startup] 进程探测异常: %s", e)
    return False


def _tdx_running() -> bool:
    """通达信客户端（tdxw.exe）是否在跑 —— 只用于提示项，不拦进入。"""
    return _proc_running(("tdxw.exe",))


def _is_cn_trading_day(d) -> bool:
    try:
        from arbcore.utils.market_calendar import is_trading_day
        return bool(is_trading_day("A_SHARE", d))
    except Exception:
        return d.weekday() < 5


def _default_probes() -> Dict[str, bool]:
    """真实探活：IB / 富途 / 银河QMT / 通达信 / LOFTrader(8001)。"""
    def _ib():
        try:
            from services import degrade_notice
            return bool(degrade_notice.ib_gateway_alive(ttl=PROBE_TTL))
        except Exception:
            return False

    return {
        "ib": _cached("probe:ib", _ib),
        "futu": _cached("probe:futu", lambda: _tcp_alive(FUTU_HOST, FUTU_PORT)),
        "galaxy": _cached("probe:galaxy", _pipe_alive),
        "tdx": _cached("probe:tdx", _tdx_running),
        "trader": _cached("probe:trader", lambda: _tcp_alive("127.0.0.1", TRADER_PORT)),
    }


def _query(db_path: str, sql: str, params=()):
    con = sqlite3.connect(db_path, timeout=5)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _item(key: str, group: str, label: str, level: str, ok: Optional[bool],
          detail: str, hint: str = "", skipped: bool = False,
          blocking: bool = False) -> Dict[str, Any]:
    return {
        "key": key, "group": group, "label": label, "level": level,
        "ok": ok, "detail": detail, "hint": hint,
        "skipped": bool(skipped), "blocking": bool(blocking),
    }


def _oil_fund_codes(db_path: str) -> List[str]:
    try:
        rows = _query(
            db_path,
            "SELECT fund_code FROM unified_fund_list WHERE holding_kind='oil' "
            "AND fund_code IS NOT NULL AND fund_code != '' ORDER BY fund_code")
        codes = [r[0] for r in rows if r and r[0]]
        if codes:
            return codes
    except Exception:
        pass
    return list(_OIL_CODES_FALLBACK)


def _check_oil_hsv(db_path: str, expected: Optional[str], trading_day: bool) -> Dict[str, Any]:
    """T-1 持仓静态估值 hsv：三原油每只 holding_static_val 最新日 == 应有日期。"""
    codes = _oil_fund_codes(db_path)
    label = "T-1 持仓静态估值 hsv（三原油）"
    hint = ("ARM 应在 08:30 前算好 T-1 hsv；本机开机时 local_health_check 会自动从 ARM 拉齐。"
            "若仍缺：点「立即从 ARM 拉取」，或等本机后台自愈（5 分钟节流）。")
    if not expected:
        return _item("oil_hsv", "数据", label, "required", False,
                     "06:00 前不判断（美东刚收盘、ARM 尚未算 T-1 hsv）",
                     "等待 06:00 后自动判断；开盘前会再查。", blocking=bool(trading_day))
    try:
        q = ",".join("?" * len(codes))
        rows = _query(
            db_path,
            f"SELECT fund_code, MAX(date) FROM unified_fund_history "
            f"WHERE fund_code IN ({q}) AND holding_static_val IS NOT NULL "
            f"GROUP BY fund_code", tuple(codes))
        latest = {r[0]: r[1] for r in rows}
        missing = [c for c in codes if not latest.get(c) or latest[c] < expected]
        detail = " · ".join(
            f"{c}={'✓' if (latest.get(c) or '') >= expected else (latest.get(c) or '无')}"
            for c in codes) + f"（应有 {expected}）"
        ok = not missing
        return _item("oil_hsv", "数据", label, "required", ok, detail,
                     "" if ok else hint, blocking=bool(trading_day and not ok))
    except Exception as e:  # noqa: BLE001
        return _item("oil_hsv", "数据", label, "required", False, f"查库失败: {e}",
                     hint, blocking=bool(trading_day))


def _check_cl_freeze(db_path: str, expected: Optional[str], trading_day: bool) -> Dict[str, Any]:
    """CL 期货冻结价（估值分母）：应有日期 + 近月合约三必需点齐全。"""
    label = "CL 期货冻结价（估值分母）"
    hint = ("ARM cl-freeze.timer 按 NY 02:30/11:30/14:30/16:00 采；本机由 local_health_check "
            "从 ARM 拉齐。若仍缺：点「立即从 ARM 拉取」。")
    if not expected:
        return _item("cl_freeze", "数据", label, "required", False,
                     "06:00 前不判断（美东 16:00 冻点尚未采完）",
                     "等待 06:00 后自动判断。", blocking=bool(trading_day))
    try:
        try:
            from services.holding_service import get_active_cl_contracts, FREEZE_POINTS
            near = get_active_cl_contracts()[0]
            need_pts = list(FREEZE_POINTS)
        except Exception:
            near, need_pts = None, ["1130", "1430", "1600"]
        mx = _query(db_path, "SELECT MAX(trade_date) FROM futures_freeze_prices")
        latest = mx[0][0] if mx and mx[0] else None
        missing_pts: List[str] = []
        if near:
            rows = _query(
                db_path,
                "SELECT DISTINCT point FROM futures_freeze_prices "
                "WHERE symbol=? AND trade_date=? AND price IS NOT NULL",
                (f"CL{near}", expected))
            have = {r[0] for r in rows}
            missing_pts = [p for p in need_pts if p not in have]
        ok = (latest is not None and latest >= expected) and not missing_pts
        detail = f"最新={latest or '无'}；CL{near or '?'} 缺 {missing_pts}" if missing_pts else \
                 f"最新={latest or '无'}；CL{near or '?'} 三点齐"
        return _item("cl_freeze", "数据", label, "required", ok, detail,
                     "" if ok else hint, blocking=bool(trading_day and not ok))
    except Exception as e:  # noqa: BLE001
        return _item("cl_freeze", "数据", label, "required", False, f"查库失败: {e}",
                     hint, blocking=bool(trading_day))


def _check_woody_today(db_path: str, today: str, trading_day: bool) -> Dict[str, Any]:
    label = "今日 Woody 因子"
    hint = ("VPS 09:20 左右产出；程序 09:18 起每 60 秒自动重试 --refresh-morning，"
            "拿到当天真实数据才标记完成。也可点「立即重跑清晨刷新」。")
    if not trading_day:
        return _item("woody_today", "数据", label, "required", None,
                     "非交易日，不要求", "", skipped=True)
    try:
        rows = _query(db_path,
                      "SELECT COUNT(*), COUNT(DISTINCT fund_code) FROM fund_daily_factors "
                      "WHERE date=?", (today,))
        n, n_funds = (rows[0][0] or 0), (rows[0][1] or 0) if rows else (0, 0)
        ok = n > 0
        detail = f"今日 {n} 行 / 覆盖 {n_funds} 只" if ok else "今日尚无数据（预计 09:20 左右产出）"
        return _item("woody_today", "数据", label, "required", ok, detail,
                     "" if ok else hint, blocking=bool(not ok))
    except Exception as e:  # noqa: BLE001
        return _item("woody_today", "数据", label, "required", False, f"查库失败: {e}",
                     hint, blocking=True)


def _check_fx_today(db_path: str, today: str, trading_day: bool) -> Dict[str, Any]:
    label = "今日人民币中间价"
    hint = ("官方 09:15 公布、VPS 09:20 采集；程序 09:18 起每 60 秒自动重试。"
            "宁缺毋假：绝不回退上一交易日中间价。也可点「立即重跑清晨刷新」。")
    if not trading_day:
        return _item("fx_today", "数据", label, "required", None,
                     "非交易日，不要求", "", skipped=True)
    try:
        rows = _query(db_path,
                      "SELECT usd_cny_mid FROM exchange_rate WHERE date=?", (today,))
        v = rows[0][0] if rows else None
        ok = v is not None and float(v) > 0
        detail = f"usd_cny_mid={v}" if ok else "今日尚无中间价（预计 09:15 公布 / 09:20 入库）"
        return _item("fx_today", "数据", label, "required", ok, detail,
                     "" if ok else hint, blocking=bool(not ok))
    except Exception as e:  # noqa: BLE001
        return _item("fx_today", "数据", label, "required", False, f"查库失败: {e}",
                     hint, blocking=True)



# [AI-2026-12-21 东哥定] 启动门禁「数据」组新增：从 ARM 同步分钟采样行情（只看是否同步）。
def _check_arm_intraday_synced(db_path: str, expected: Optional[str]) -> Dict[str, Any]:
    label = "从ARM同步分钟采样行情"
    hint = ("本次启动 [1.2/3] 会自动从 ARM 逐只补最近 120 交易日分钟历史；"
            "若本机仍落后，请重启 8000 走启动门禁，或手动运行 deploy/sync_arm_intraday_startup.py。")
    try:
        rows = _query(db_path, "SELECT MAX(date), COUNT(DISTINCT fund_code) FROM fund_intraday_quotes")
        latest = (rows[0][0] if rows else None)
        n_funds = (rows[0][1] or 0) if rows else 0
        ok = bool(latest and expected and str(latest) >= str(expected))
        detail = (f"已同步 · 最新分钟日={latest}（覆盖 {n_funds} 只）" if ok
                  else f"未同步到应有日 {expected or '?'} · 本机最新={latest or '无'}")
        return _item("arm_intraday_synced", "数据", label, "advisory", ok, detail,
                     "" if ok else hint, blocking=False)
    except Exception as e:  # noqa: BLE001
        return _item("arm_intraday_synced", "数据", label, "advisory", False,
                     f"查库失败: {e}", hint, blocking=False)

# [2026-12-24 东哥定] 启动门禁重点显示：HRV vs 官方NAV 日误差自动校验。
#   🔴 口径 = 8000 持仓穿透表同一把尺：HRV@CL2702（hrv_hm_err_pct，实盘对冲月 B 口径）
#      与 HRV@CL+BZ真实月（hrv_m_err_pct）。
#   不要用 oil_hrv_daily.hrv_err_pct / hrv_bz_err_pct：那是旧「近月 CL」口径（CL2701 已过期），
#   12-22 会显示 −2.53% 的假偏差（真实 HRV@CL2702 只有 +0.26%）。
#   规则：最近两个连续有 NAV 的交易日（间隔 ≤4 天），任一列 |误差| 都 > 0.5% ⇒ 告警。
_HRV_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_HRV_LOCK = threading.Lock()
HRV_CACHE_TTL = 600.0
HRV_THRESHOLD = 0.5
HRV_CONSECUTIVE = 2
HRV_MAX_GAP = 4
HRV_METRICS = (("hrv_hm_err_pct", "HRV@CL2702"), ("hrv_m_err_pct", "HRV@CL+BZ真实月"))
_HRV_NAMES = {"501018": "南方原油", "160723": "嘉实原油", "161129": "易方达原油"}


def _hrv_breach(rows, key, threshold, consecutive, max_gap):
    from datetime import date as _date
    pts = [(str(r["date"]), float(r[key])) for r in rows
           if r.get(key) is not None and r.get("date")]
    out, prev_d = [], None
    for d, v in pts:
        if abs(v) <= threshold:
            break
        if prev_d is not None:
            try:
                gap = (_date.fromisoformat(prev_d) - _date.fromisoformat(d)).days
            except Exception:
                break
            if gap > max_gap:
                break
        out.append((d, v))
        prev_d = d
    return out[:consecutive] if len(out) >= consecutive else []


def collect_hrv_nav(container=None, db_path: Optional[str] = None,
                    threshold: float = HRV_THRESHOLD,
                    consecutive: int = HRV_CONSECUTIVE, force: bool = False) -> Dict[str, Any]:
    """HRV vs 官方NAV 日误差校验（与 8000 持仓穿透表同源：holding_service 现算，10 分钟缓存）。

    8001 /api/arb_radar/hrv_nav_check 代理本结果；启动门禁也调用本函数。
    """
    if not force:
        with _HRV_LOCK:
            if _HRV_CACHE["data"] and (time.time() - _HRV_CACHE["ts"]) < HRV_CACHE_TTL:
                return _HRV_CACHE["data"]
    with _HRV_LOCK:
        if not force and _HRV_CACHE["data"] and (time.time() - _HRV_CACHE["ts"]) < HRV_CACHE_TTL:
            return _HRV_CACHE["data"]
        codes = _oil_fund_codes(db_path) if db_path else list(_OIL_CODES_FALLBACK)
        start = (datetime.now().date() - timedelta(days=20)).isoformat()
        hs = getattr(container, "holding_service", None) if container is not None else None
        funds: List[Dict[str, Any]] = []
        any_alert, single_any = False, False
        for code in codes:
            rows: List[Dict[str, Any]] = []
            src = ""
            if hs is not None:
                try:
                    data = hs.get_local_static_valuation_rows(code, start) or {}
                    rows = [{"date": r.get("date"),
                             "hrv_hm_err_pct": r.get("hrv_hm_err_pct"),
                             "hrv_m_err_pct": r.get("hrv_m_err_pct")}
                            for r in (data.get("rows") or [])
                            if r.get("official_nav") is not None]
                    src = "holding_service"
                except Exception as e:  # noqa: BLE001
                    logger.debug("[hrv_nav_check] %s 现算失败: %s", code, e)
            if not rows and db_path:
                try:
                    raw = _query(db_path,
                                 "SELECT date, hrv_hm_err_pct FROM oil_hrv_daily "
                                 "WHERE fund_code=? AND hrv_hm_err_pct IS NOT NULL "
                                 "ORDER BY date DESC LIMIT 12", (code,))
                    rows = [{"date": r[0], "hrv_hm_err_pct": r[1], "hrv_m_err_pct": None}
                            for r in raw]
                    src = src or "oil_hrv_daily"
                except Exception:
                    rows = []
            rows.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
            name = _HRV_NAMES.get(code, code)
            breached = []
            for key, label in HRV_METRICS:
                st = _hrv_breach(rows, key, threshold, consecutive, HRV_MAX_GAP)
                if st:
                    breached.append({"metric": label,
                                     "days": [{"date": d, "err_pct": round(v, 4)} for d, v in st]})
            latest = rows[0] if rows else None
            prev = rows[1] if len(rows) > 1 else None
            single = False
            if latest and not breached:
                for key, _ in HRV_METRICS:
                    if latest.get(key) is not None and abs(float(latest[key])) > threshold:
                        single = True
            if breached:
                any_alert = True
                parts = []
                for b in breached:
                    ds = "、".join(f"{x['date'][5:]} {x['err_pct']:+.2f}%" for x in b["days"])
                    parts.append(f"{b['metric']} 连续{len(b['days'])}天超±{threshold}%：{ds}")
                detail = f"{code} {name}：" + "；".join(parts)
            elif latest:
                fmt = lambda x: "—" if x is None else f"{float(x):+.2f}%"
                detail = (f"{code} 最新 {str(latest['date'])[5:]} "
                          f"HRV@CL2702 {fmt(latest.get('hrv_hm_err_pct'))} / "
                          f"CL+BZ真实月 {fmt(latest.get('hrv_m_err_pct'))}")
                if prev:
                    detail += (f"；前一日 {str(prev['date'])[5:]} "
                               f"{fmt(prev.get('hrv_hm_err_pct'))} / {fmt(prev.get('hrv_m_err_pct'))}")
                if single:
                    detail += "（单日超限，未连续2天）"
                    single_any = True
            else:
                detail = f"{code} 暂无有 NAV 的误差行（{src or '无数据'}）"
            funds.append({
                "code": code, "name": name, "alert": bool(breached),
                "breached": breached, "single_day_breach": single, "source": src,
                "detail": detail,
                "latest": {
                    "date": latest.get("date") if latest else None,
                    "hrv_hm_err_pct": latest.get("hrv_hm_err_pct") if latest else None,
                    "hrv_m_err_pct": latest.get("hrv_m_err_pct") if latest else None,
                } if latest else None,
            })
        alerts = [f for f in funds if f["alert"]]
        message = (("HRV vs 官方NAV 日误差预警：" + "；".join(f["detail"] for f in alerts))
                   if alerts else f"三只原油 HRV 近两日误差未连续超 ±{threshold}%（正常）")
        out = {
            "alert": bool(alerts), "single_day_breach": single_any,
            "threshold": threshold, "consecutive": consecutive,
            "funds": funds, "message": message,
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _HRV_CACHE["ts"] = time.time()
        _HRV_CACHE["data"] = out
        return out


def _check_hrv_nav_error(db_path: str, trading_day: bool,
                         container=None) -> Dict[str, Any]:
    label = "HRV vs 官方NAV 日误差（连续2天>±0.5%）"
    hint = ("HRV 连续 2 天偏离官方 NAV 超 ±0.5%：先核对估值口径与篮子（8000 持仓穿透 "
            "HSV/HRV 误差表），开新仓前把折价安全垫留足或暂缓；不要直接改公式。")
    try:
        res = collect_hrv_nav(container=container, db_path=db_path)
        details = "；".join(f["detail"] for f in res.get("funds") or [])
        if res.get("alert"):
            return _item("hrv_nav_err", "数据", label, "advisory", False,
                         details, hint, blocking=False)
        if res.get("single_day_breach"):
            return _item("hrv_nav_err", "数据", label, "advisory", None,
                         details, "单日超限未达连续2天，留意明日是否继续偏离", blocking=False)
        return _item("hrv_nav_err", "数据", label, "advisory", True,
                     details or "暂无有 NAV 的误差行", "", blocking=False)
    except Exception as e:  # noqa: BLE001
        return _item("hrv_nav_err", "数据", label, "advisory", None,
                     f"查库失败: {e}", hint, blocking=False)


def collect(container=None, now: Optional[datetime] = None,
            db_path: Optional[str] = None,
            probes: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
    """汇总启动门禁清单。probes 可注入（测试用）；缺省走真实探活。"""
    from services.holding_service import expected_oil_static_date

    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    trading_day = _is_cn_trading_day(now.date())
    expected = expected_oil_static_date(now)

    if db_path is None:
        if container is not None and getattr(container, "root_db_path", None):
            db_path = container.root_db_path
        else:
            db_path = os.environ.get("ARB_MASTER_DB") or os.path.normpath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "..", "..", "..", "..", "..", "_shared", "arb_master.db"))

    p = _default_probes() if probes is None else dict(probes)
    p = {"ib": False, "futu": False, "galaxy": False, "tdx": False, "trader": False, **p}

    # [2026-12-20] 门禁文案带上实际命中的端口：Gateway 实盘 4001 / TWS 实盘 7496 / 模拟 4002/7497
    _ib_port = None
    if p["ib"]:
        try:
            from services import degrade_notice as _dn
            _ib_port = _dn.ib_gateway_port(ttl=PROBE_TTL)
        except Exception:
            pass

    items: List[Dict[str, Any]] = []

    # ── 客户端（IB / 富途 / 银河QMT 必须；通达信仅提示）──
    items.append(_item(
        "client_ib", "客户端", "IB Gateway / TWS（美股期货行情 + 下单）", "required",
        bool(p["ib"]),
        f"端口 {_ib_port} 已监听（Gateway 4001 / TWS 7496）" if p["ib"]
        else "4001/7496/4002/7497 均无监听（IB 客户端未运行）",
        "" if p["ib"] else "请先启动 IB Gateway 实盘(4001) 或 TWS 实盘(7496) 并登录；门禁每 3 秒自动重测。",
        blocking=bool(trading_day and not p["ib"])))
    items.append(_item(
        "client_futu", "客户端", "富途 OpenD（海外 ETF 盘口）", "required",
        bool(p["futu"]),
        f"{FUTU_HOST}:{FUTU_PORT} 已监听" if p["futu"] else f"{FUTU_HOST}:{FUTU_PORT} 无监听（客户端未运行）",
        "" if p["futu"] else "请先启动富途 OpenD（本机 127.0.0.1:11111），门禁每 3 秒自动重测。",
        blocking=bool(trading_day and not p["futu"])))
    items.append(_item(
        "client_galaxy", "客户端", "银河QMT（下单通道）", "required",
        bool(p["galaxy"]),
        "命名管道已就绪" if p["galaxy"] else "命名管道不通（QMT 客户端或桥接策略未运行）",
        "" if p["galaxy"] else "请先启动银河QMT客户端并运行桥接策略 v0.7.4（管道 LOFTraderBridge_v07g）。",
        blocking=bool(trading_day and not p["galaxy"])))
    items.append(_item(
        "client_tdx", "客户端", "通达信（仅 162411 套利下单用）", "advisory",
        bool(p["tdx"]),
        "tdxw.exe 已运行" if p["tdx"] else "未运行（不是每天必须；今天不做 162411 可忽略）",
        "" if p["tdx"] else "通达信只用于 162411 套利，自己决定是否启动；不影响其他基金与数据。"))

    # ── 数据（实时查库真值）──
    items.append(_check_oil_hsv(db_path, expected, trading_day))
    items.append(_check_cl_freeze(db_path, expected, trading_day))
    items.append(_check_woody_today(db_path, today, trading_day))
    items.append(_check_fx_today(db_path, today, trading_day))
    items.append(_check_arm_intraday_synced(db_path, expected))
    items.append(_check_hrv_nav_error(db_path, trading_day, container))

    # ── 其他（提示，不拦）──
    items.append(_item(
        "trader_8001", "其他", "LOFTrader 8001（套利雷达 / 下单）", "advisory",
        bool(p["trader"]),
        "127.0.0.1:8001 已监听" if p["trader"] else "未启动（若要用套利雷达/下单，请再运行 LOFTrader\\start.bat）",
        "" if p["trader"] else "只看看板可忽略；做套利/下单前再启动 5174。"))

    blocking = [it for it in items if it["blocking"]]
    can_enter = len(blocking) == 0
    day_note = "今日交易日" if trading_day else "今日非交易日（周末/节假日）"

    return {
        "now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "today": today,
        "trading_day": trading_day,
        "day_note": day_note,
        "expected_hsv_date": expected,
        "can_enter": can_enter,
        "blocked_count": len(blocking),
        "blocked_keys": [it["key"] for it in blocking],
        "items": items,
    }
