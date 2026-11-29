# -*- coding: utf-8 -*-
# 🔴 [2026-11-28 东哥拍板] 本文件已废弃（DEPRECATED），生产代码零引用。
#   164824 季报持仓已走通用 /api/fund/{code}/holdings + /penetration，不再需要独立 service。
#   保留文件仅作历史留档，勿在新代码中 import。
"""164824 工银印度「印度持仓」页数据源（已废弃，历史留档）。

东哥 2026-11-27 拍板：
  - 菜单照抄「原油穿透」但更简单：**一层映射**（季报 ETF → 展示），无合约腿、无倍数、无报告期 TAB 之外的东西。
  - **只展示占比/价格/影响，不做估值**；估值仍归主看板，HSV/HRV 不在此页计算。
  - 数据源走 DB（fund_report_holdings + usa_etf_daily_prices），**不是 woody JSON**（一套真相源）。

🔴 价格列口径：usa_etf_daily_prices 目前仅 INDA 有价；其余标的价格缺失 → 返回 None，
   前端显 `—`（DB 绝不兜底：禁 0/旧值/相邻日掩盖）。行情源接入属 014 §4 #5，另案。

🔴 HSV/HRV 边界：本页 **不碰** hsv/hrv。HSV=季报收盘价自算（另案采集器）；
   HRV=必须 GIFT Nifty 期货实时代理（另案行情源），都不在本页。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)

FUND_CODE = "164824"


def _get_db_path() -> str:
    # 只读服务：优先环境变量（ARM service 显式设 ARB_MASTER_DB），否则按仓库布局推导，
    # 不 import arbcore（避免本地无 pandas 时 _resolve_db_path 连带失败）。
    env = os.environ.get("ARB_MASTER_DB")
    if env:
        return env
    # 本机标准 clone：ArbDashboard/backend/services → 上溯找 <根>/_shared/arb_master.db
    cur = PROJECT_ROOT  # ArbDashboard 根
    while True:
        cand = os.path.join(cur, "_shared", "arb_master.db")
        if os.path.exists(cand):
            return cand
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    # ARM 部署无 _shared：上溯找 database/arb_master.db
    cur = PROJECT_ROOT
    while True:
        cand = os.path.join(cur, "database", "arb_master.db")
        if os.path.exists(cand):
            return cand
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.join(PROJECT_ROOT, "database", "arb_master.db")


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(_get_db_path(), timeout=15)
    c.row_factory = sqlite3.Row
    return c


def list_periods(fund_code: str = FUND_CODE) -> List[str]:
    with _conn() as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT report_period FROM fund_report_holdings "
            "WHERE fund_code=? ORDER BY report_period DESC", (fund_code,))]


def _latest_price(con: sqlite3.Connection, symbol: str):
    """(最新收盘价, 前一日收盘价, 最新日期)；无价返回 (None, None, None)。"""
    rows = con.execute(
        "SELECT date, price FROM usa_etf_daily_prices WHERE symbol=? AND price>0 "
        "ORDER BY date DESC LIMIT 2", (symbol,)).fetchall()
    if not rows:
        return None, None, None
    latest = float(rows[0]["price"])
    prev = float(rows[1]["price"]) if len(rows) > 1 else None
    return latest, prev, rows[0]["date"]


def calculate_india(fund_code: str = FUND_CODE, period: Optional[str] = None) -> Dict[str, Any]:
    periods = list_periods(fund_code)
    if not periods:
        return {"error": f"未找到 {fund_code} 的季报持仓数据"}
    latest = periods[0]
    period = period or latest

    with _conn() as c:
        holdings = [dict(r) for r in c.execute(
            "SELECT symbol, name, type, region, currency, weight, market_value, report_date "
            "FROM fund_report_holdings WHERE fund_code=? AND report_period=? "
            "ORDER BY weight DESC", (fund_code, period))]
        name_row = c.execute(
            "SELECT fund_name FROM unified_fund_list WHERE fund_code=?", (fund_code,)).fetchone()
        fund_name = name_row[0] if name_row else fund_code

        rows: List[Dict[str, Any]] = []
        for h in holdings:
            w = float(h["weight"] or 0)
            price, prev, pdate = _latest_price(c, h["symbol"])
            chg = (price / prev - 1) * 100 if (price is not None and prev) else None
            rows.append({
                "symbol": h["symbol"],
                "name": h["name"],
                "region": h["region"],
                "currency": h["currency"],
                "type": h["type"],
                "weight_pct": round(w * 100, 2),          # 季报占净值%
                "market_value": h["market_value"],
                "report_date": h["report_date"],
                "price": price,                            # 缺价 → None（前端显 —）
                "price_date": pdate,
                "change_pct": round(chg, 2) if chg is not None else None,
            })

    # 归一化占比（占已披露持仓，非占净值）——与回测 A 线口径一致
    covered = sum(r["weight_pct"] for r in rows)
    for r in rows:
        r["norm_pct"] = round(r["weight_pct"] / covered * 100, 2) if covered else None
        # 影响 = 归一化占比 × 当日涨跌（展示性归因，非估值）；缺价则不计算
        r["impact_pct"] = (round(r["norm_pct"] * r["change_pct"] / 100, 3)
                           if (r["norm_pct"] is not None and r["change_pct"] is not None)
                           else None)

    by_region: Dict[str, float] = {}
    by_currency: Dict[str, float] = {}
    for r in rows:
        by_region[r["region"]] = round(by_region.get(r["region"], 0) + r["weight_pct"], 2)
        by_currency[r["currency"]] = round(by_currency.get(r["currency"], 0) + r["weight_pct"], 2)

    priced = sum(1 for r in rows if r["price"] is not None)
    return {
        "fund_code": fund_code,
        "fund_name": fund_name,
        "period": period,
        "periods": periods,
        "is_latest": period == latest,
        "latest_period": latest,
        "report_date": rows[0]["report_date"] if rows else None,
        "holdings": rows,
        "summary": {
            "etf_coverage_pct": round(covered, 2),
            "holdings_count": len(rows),
            "priced_count": priced,
            "by_region": by_region,
            "by_currency": by_currency,
        },
        "metadata": {
            "calc_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "data_source": "季报权重=fund_report_holdings；价格=usa_etf_daily_prices（缺则—）",
            "no_valuation": "本页只展示占比/价格/影响，不计算 HSV/HRV；估值归主看板",
            "price_note": (f"仅 {priced}/{len(rows)} 只有 DB 价格；其余显 —，行情源接入属另案"
                           if priced < len(rows) else "全部标的有 DB 价格"),
        },
    }


if __name__ == "__main__":
    import json
    import sys
    code = sys.argv[1] if len(sys.argv) > 1 else FUND_CODE
    per = sys.argv[2] if len(sys.argv) > 2 else None
    print(json.dumps(calculate_india(code, per), ensure_ascii=False, indent=2))
