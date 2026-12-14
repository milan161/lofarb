#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hedge_beta_daily —— 「当天按哪个月对冲 + 对冲比 β」的日频留痕表。

背景（东哥 2026-12-13 拍板）
--------------------------
`@CL{本月空单月}` 此前只在页面请求时现算，输入是 `etf_contract_exposure` 的**当前快照**。
快照随换月变化 ⇒ 历史行的月份会跟着变（时间旅行），复盘时对不上当时真正持有的合约月，
也无法和当天记下的对冲手数对账。本模块把「当天用的合约月 + 两条口径的 hrv + β」**落库固化**：

- 历史行永不因换月而改写；
- 换月只影响新行（新行取新快照，`as_of` 字段留痕）；
- β 的窗口/样本数/r² 一并落库，避免"只看到一个斜率不知道可信不可信"。

两条口径（照页面 A 列）
---------------------
- `hrv_hm` = 全部腿按**同一个** `CL{hedge_month}` 取冻点（本月实盘空单月，MCL 只能空 WTI）；
- `hrv_m`  = 逐腿**真实持有月**（Brent 腿用 BZ）。
两者直接复用 `holding_service.get_historical_hrv_1600_rows()`，**绝不另写一套公式**。

β 两个都存（东哥：两个都存）
--------------------------
- `beta_ret` = 净值对期货的**回归弹性**：OLS( r_nav ~ r_CL{month} )，窗口最多 60 个共同交易日，
  样本 < 20 或方差为 0 ⇒ NULL，绝不用 1 个点凑斜率。
- `beta_qty` = **名义对冲比**：1 手该合约能对冲多少份 LOF
     份数 = (合约乘数 × CL价 × usd_cny) ÷ (hsv × pos_pct/100)
  乘数显式落 `qty_multiplier`（MCL=100 桶、CL=1000 桶）——**不写死**，否则换品种差 10 倍。

口径与红线
---------
- CL 价格只走 `futures_freeze_prices`（**红线：`futures_daily.CL` 禁用**），默认取 1600 冻点；
- 缺价即 NULL（宁缺毋假），不向前填；
- 写库只 upsert(date, fund_code)，重复跑结果相同（幂等）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date as _date, timedelta
from typing import Any, Dict, List, Optional

DDL = """
CREATE TABLE IF NOT EXISTS hedge_beta_daily (
    date          TEXT NOT NULL,
    fund_code     TEXT NOT NULL,
    hedge_symbol  TEXT,            -- 本月实盘空单合约，如 CL2702
    hedge_month   TEXT,            -- 2702
    hedge_variety TEXT,            -- WTI / Brent
    legs_json     TEXT,            -- 逐腿真实月快照 [{sym, months:[[m,share]], stale}]
    as_of         TEXT,            -- 本次用的 etf_contract_exposure 快照日
    stale         INTEGER,         -- 1 = 快照过期已回落近月
    hsv           REAL,            -- 当日 hsv（冗余存，便于独立对账）
    base_date     TEXT,            -- hsv 锚点日
    nav           REAL,
    hrv_hm        REAL,
    hrv_hm_err_pct REAL,
    hrv_m         REAL,
    hrv_m_err_pct REAL,
    beta_ret      REAL,            -- 回归弹性（r_nav / r_CL）
    beta_ret_n    INTEGER,
    beta_ret_r2   REAL,
    beta_ret_window INTEGER,
    beta_ret_reason TEXT,
    beta_qty      REAL,            -- 份/手；NULL = 合约乘数未知或 hsv 缺失
    qty_contract  TEXT,            -- MCL / CL
    qty_multiplier INTEGER,        -- 100 / 1000
    qty_basis     TEXT,            -- beta（实测弹性）/ pos（回退，样本不足时）
    writer        TEXT,
    updated_at    TEXT,
    PRIMARY KEY (date, fund_code)
);
"""

# 合约乘数（桶）。MCL=100 桶（微型 WTI），CL=1000 桶。
MULTIPLIER = {"MCL": 100, "CL": 1000}
DEFAULT_CONTRACT = "MCL"
BETA_WINDOW = 60
BETA_MIN_N = 20


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    # 兼容旧库：DDL 里新增的列对已存在的表不会自动生效，逐列补齐（幂等）
    have = {r[1] for r in conn.execute("PRAGMA table_info(hedge_beta_daily)")}
    for col, typ in (("qty_basis", "TEXT"),):
        if col not in have:
            conn.execute(f"ALTER TABLE hedge_beta_daily ADD COLUMN {col} {typ}")


def _loads(x) -> Any:
    try:
        return json.loads(x) if x else None
    except Exception:
        return None


def _ols(xs: List[float], ys: List[float]):
    """返回 (slope, r2)；样本不足或方差为 0 返回 (None, None)。"""
    n = len(xs)
    if n < BETA_MIN_N:
        return None, None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None, None
    slope = sxy / sxx
    r2 = (sxy * sxy) / (sxx * syy)
    return slope, r2


def _cl_series(conn: sqlite3.Connection, month: str, point: str = "1600") -> Dict[str, float]:
    sym = "CL" + month
    return {
        d: float(p) for d, p in conn.execute(
            "SELECT trade_date, price FROM futures_freeze_prices "
            "WHERE symbol=? AND point=? AND price IS NOT NULL AND price>0", (sym, point))
    }


def rebuild(db_path: str, fund_code: str,
            start: Optional[str] = None, recent_days: Optional[int] = None,
            write: bool = True) -> Dict[str, Any]:
    """重算并（可选）落库某只基金的 hedge_beta_daily。

    start/recent_days 语义与 get_recalc_history 一致：都不传 = 全量；
    recent_days = 只算库内最新 hsv 日往前 N 天（日更用，幂等）。
    """
    # 延迟导入：本模块可能被脚本/调度子进程单独调用，避免 import 期就把后端整条链拉起来。
    # 调度进程 sys.path[0]=backend/scheduler，两种 import 形态都要能走通。
    try:
        from ArbDashboard.backend.services.holding_service import HoldingService
    except ImportError:
        from services.holding_service import HoldingService  # type: ignore[no-redef]

    class _Shim:
        def __init__(self, p):
            self.db_path = p

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        ensure_table(conn)
        conn.commit()
        qstart = start or "2026-01-01"
        if recent_days:
            row = conn.execute(
                "SELECT MAX(date) FROM unified_fund_history "
                "WHERE fund_code=? AND holding_static_val IS NOT NULL", (fund_code,)).fetchone()
            if row and row[0]:
                qstart = (_date.fromisoformat(row[0]) - timedelta(days=recent_days)).isoformat()
        # base 需要前置一段：与 get_local_static_valuation_rows 同口径（多取 45 天当 base）
        _qs = (_date.fromisoformat(qstart) - timedelta(days=45)).isoformat()
        raw = conn.execute(
            "SELECT date, nav, holding_static_val FROM unified_fund_history "
            "WHERE fund_code=? AND date>=? AND (nav IS NOT NULL OR holding_static_val IS NOT NULL) "
            "ORDER BY date", (fund_code, _qs)).fetchall()
        if not raw:
            return {"fund_code": fund_code, "written": 0, "rows": [], "note": "无 hsv/nav 行"}

        rows = [{"date": d, "official_nav": nav, "holding_static_val": hsv}
                for d, nav, hsv in raw]
        svc = HoldingService(_Shim(db_path))
        # exposure 快照日（换月追溯用）：取当前在册快照的 as_of，历史行只留痕不追溯
        try:
            _a = conn.execute(
                "SELECT MAX(as_of) FROM etf_contract_exposure WHERE fund_code=? AND in_book=1",
                (fund_code,)).fetchone()
            asof = _a[0] if _a else None
        except sqlite3.OperationalError:
            asof = None
        # 复用生产公式：填 hrv_hm / hrv_hm_month / hrv_m / hrv_m_months / hrv_base_date ...
        svc.get_historical_hrv_1600_rows(fund_code, rows)

        out = [r for r in rows if r["date"] >= qstart
               and r.get("holding_static_val") is not None]
        if not out:
            return {"fund_code": fund_code, "written": 0, "rows": [], "note": "区间内无可用行"}

        # 逐日：月份可能变（换月），所以按行取自己的月份算 β
        # nav 序列供回归（全区间，含 qstart 之前的 45 天，尽量满足窗口）
        nav_map = {d: nav for d, nav, _ in raw if nav}
        nav_dates = sorted(nav_map)

        written = 0
        detail: List[Dict[str, Any]] = []
        for r in out:
            d = r["date"]
            hm = r.get("hrv_hm_month")
            cl = _cl_series(conn, hm) if hm else {}
            # ---- beta_ret：窗口内「同一天既有 nav 又有 CL」的相邻日收益 ----
            pairs = [x for x in nav_dates if x <= d and x in cl]
            pairs = pairs[-(BETA_WINDOW + 1):]
            xs, ys, reason = [], [], None
            for i in range(1, len(pairs)):
                p0, p1 = pairs[i - 1], pairs[i]
                if cl[p0] > 0 and nav_map[p0]:
                    xs.append(cl[p1] / cl[p0] - 1.0)
                    ys.append(nav_map[p1] / nav_map[p0] - 1.0)
            beta_ret, r2 = _ols(xs, ys)
            if beta_ret is None:
                reason = f"样本不足(n={len(xs)}<{BETA_MIN_N})" if len(xs) else f"CL{hm}无可用价"

            # ---- beta_qty：份/手 ----
            # 🔴 基数必须是**实测弹性 β**，不是 pos：对冲要满足
            #   份数 × hsv × β × ΔCL%  =  1 手 × 乘数 × P × ΔCL%
            # 用 pos 当弹性会高估（160723 实测 β=0.746 而 pos=0.90 ⇒ 份数少算 20%）。
            # β 不可得（样本不足）时才退回 pos，并在 qty_basis 里显式标明，绝不静默混用。
            beta_qty = None
            qty_basis = None
            mult = MULTIPLIER.get(DEFAULT_CONTRACT)
            px = cl.get(d)
            fx = conn.execute(
                "SELECT usd_cny_mid FROM exchange_rate WHERE date=?", (d,)).fetchone()
            fx = float(fx[0]) if fx and fx[0] else None
            pos = conn.execute(
                "SELECT position FROM fund_daily_factors WHERE fund_code=? AND date=?",
                (fund_code, d)).fetchone()
            pos = float(pos[0]) if pos and pos[0] else None
            if pos is not None and pos > 1:
                pos = pos / 100.0
            elasticity, qty_basis = None, None
            if beta_ret is not None and beta_ret > 0:
                elasticity, qty_basis = beta_ret, "beta"
            elif pos:
                elasticity, qty_basis = pos, "pos"
            if px and fx and r.get("holding_static_val") and elasticity:
                beta_qty = (mult * px * fx) / (r["holding_static_val"] * elasticity)

            detail.append({**r, "beta_ret": beta_ret, "beta_ret_r2": r2,
                           "beta_ret_n": len(xs), "beta_ret_reason": reason,
                           "beta_qty": beta_qty, "qty_basis": qty_basis, "hedge_symbol": ("CL" + hm) if hm else None})

            if write:
                # 快照信息（同一行日期用的 exposure as_of）由 legs_json 侧面留痕
                # 逐腿真实月快照直接复用 hrv 计算时产出的 hrv_m_months（形如 ["USO:2702", ...]），
                # 不另调 _load_leg_month_plan（它需要篮子权重，这里拿不到也不该猜）。
                legs = None
                if r.get("hrv_m_months"):
                    legs = json.dumps({"legs": r["hrv_m_months"],
                                       "stale": bool(r.get("hrv_m_stale"))},
                                      ensure_ascii=False)
                conn.execute(
                    "INSERT INTO hedge_beta_daily (date,fund_code,hedge_symbol,hedge_month,hedge_variety,"
                    "legs_json,as_of,stale,hsv,base_date,nav,hrv_hm,hrv_hm_err_pct,hrv_m,hrv_m_err_pct,"
                    "beta_ret,beta_ret_n,beta_ret_r2,beta_ret_window,beta_ret_reason,beta_qty,"
                    "qty_contract,qty_multiplier,qty_basis,writer,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime')) "
                    "ON CONFLICT(date,fund_code) DO UPDATE SET "
                    "hedge_symbol=excluded.hedge_symbol, hedge_month=excluded.hedge_month,"
                    "hedge_variety=excluded.hedge_variety, legs_json=excluded.legs_json,"
                    "as_of=excluded.as_of, stale=excluded.stale, hsv=excluded.hsv,"
                    "base_date=excluded.base_date, nav=excluded.nav, hrv_hm=excluded.hrv_hm,"
                    "hrv_hm_err_pct=excluded.hrv_hm_err_pct, hrv_m=excluded.hrv_m,"
                    "hrv_m_err_pct=excluded.hrv_m_err_pct, beta_ret=excluded.beta_ret,"
                    "beta_ret_n=excluded.beta_ret_n, beta_ret_r2=excluded.beta_ret_r2,"
                    "beta_ret_window=excluded.beta_ret_window, beta_ret_reason=excluded.beta_ret_reason,"
                    "beta_qty=excluded.beta_qty, qty_contract=excluded.qty_contract,"
                    "qty_multiplier=excluded.qty_multiplier, qty_basis=excluded.qty_basis, writer=excluded.writer,"
                    "updated_at=excluded.updated_at",
                    (d, fund_code,
                     ("CL" + hm) if hm else None, hm,
                     "WTI", legs,
                     asof,
                     1 if r.get("hrv_m_stale") else 0,
                     r.get("holding_static_val"), r.get("hrv_base_date"), r.get("official_nav"),
                     r.get("hrv_hm"), r.get("hrv_hm_err_pct"),
                     r.get("hrv_m"), r.get("hrv_m_err_pct"),
                     beta_ret, len(xs), r2, BETA_WINDOW, reason, beta_qty,
                     DEFAULT_CONTRACT, mult, qty_basis, "hedge_beta"))
                written += 1
        if write:
            conn.commit()
        return {"fund_code": fund_code, "written": written, "rows": detail}
    finally:
        conn.close()
