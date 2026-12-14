#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nk_futures_sampler.py - 日经225期货(NK)分钟报价采集（ARM 侧运行）

[2026-12-13 东哥拍板] 用途：
- 为「QDII 日本 LOF 盘中实时偏离信号验证」提供**独立的 NK 期货分钟价序列**。
  🔴 对冲基准必须用真会去空的标的（NK 期货 / N225），不能用 woody 估值——
     用 woody sv 当基准会算出 +1%~+3% 的假 alpha，换成 NK 立即归零（docs/200_4 §13.13.3）。
- 源：新浪外盘期货 hf_NK（与主看板「日经225」、sampler_service._fetch_nk_quote 同源）。
  字段实测（2026-12-13）：var hq_str_hf_NK="last,,bid,ask,high,low,time,prev_settle,open,oi,bq,aq,date,name,x";
    [0]=最新价 [2]=买一 [3]=卖一 [4]=最高 [5]=最低 [6]=行情时间 HH:MM:SS
    [7]=昨结算 [8]=开盘 [12]=行情日期 YYYY-MM-DD [13]=名称
  🔴 落库 bid=[2] / ask=[3] / last=[0]，与主看板估值价（ask=f[3]）同源、盘口可回溯。

落库设计（关键）：
- date/time 列 = **北京时间采集时刻**（回测按分钟对齐用）。
- ts_key = 新浪原始「行情日期 + 行情时间」，作 UNIQUE 幂等键：
  🔴 休市/周末新浪报价不更新 → ts_key 不变 → INSERT OR REPLACE 不新增行（宁缺毋假），
     绝不用采集时刻当键（那样休市会每分钟落一行陈旧价，污染回测）。
- 周末直接跳过（新浪周末仍返回最近交易日快照）。

粒度：timer 每 60s 抓一次快照 → 盘中约 1 点/分钟；回测需要 5min 时按分钟降采样对齐。
时段门控（[2026-12-13 东哥定] 非交易时段不取数）：只在大阪 NK 期货交易时段联网抓取，
  非交易时段脚本直接退出、不取数（不是"全天抓+幂等去重"）。JPX 官方时段（JST）：
    · 日盘 8:45–15:45（连续竞价 8:45–15:40 + 收盘集合竞价 15:45）
    · 夜盘 17:00–次日 6:00（连续竞价 17:00–次日 5:55 + 收盘集合竞价 6:00）
  ⇒ 间隙 6:00–8:45、15:45–17:00 跳过；周六凌晨(≤6:00)属周五夜盘延续仍采；周日全天休市。

运行：
  python nk_futures_sampler.py           # 正常采集
  python nk_futures_sampler.py --selftest  # 只抓一次新浪并解析打印，不入库（验证源/解析）
"""
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

try:
    import requests
except ImportError:
    requests = None

CST = timezone(timedelta(hours=8))
JST = timezone(timedelta(hours=9))  # 大阪期货时段按 JST 判定（JPX 官方）
logger = logging.getLogger("nk_futures_sampler")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [nk_sampler] %(message)s")

DB_PATH = os.environ.get("ARB_MASTER_DB", "/home/ubuntu/arbtest/database/arb_master.db")
SINA_URL = "https://hq.sinajs.cn/list=hf_NK"
HEADERS = {
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


def in_nk_session(now_jst: datetime) -> bool:
    """大阪 NK 期货是否在交易时段（JPX 官方，JST）。

    日盘 8:45–15:45；夜盘 17:00–次日 6:00。夜盘跨日：
      · 当日 17:00–24:00 属夜盘前半夜
      · 次日 00:00–06:00 属夜盘后半夜（此时 weekday 已翻到次日，需按前一日归夜盘）
    周六凌晨 00:00–06:00 是周五夜盘延续 → 采；周六 06:00 后至周日全天休市。
    间隙 06:00–08:45、15:45–17:00 不采。
    """
    wd = now_jst.weekday()  # 0=周一 .. 6=周日
    t = now_jst.hour * 60 + now_jst.minute
    # 后半夜 00:00–06:00：归属"前一日夜盘"
    if t < 6 * 60:
        prev_wd = (wd - 1) % 7  # 前一日工作日 0..4（周日+周一例外）
        return prev_wd in (0, 1, 2, 3, 4)  # 周五夜盘延续到周六凌晨也采
    if wd >= 5:  # 周六 06:00 后、周日全天：休市
        return False
    # 周一~周五 白天
    day = (8 * 60 + 45) <= t <= (15 * 60 + 45)   # 8:45–15:45
    night = t >= 17 * 60                          # 17:00–24:00
    return day or night


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS nk_futures_intraday (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            code        TEXT NOT NULL,          -- 'NK'
            source      TEXT NOT NULL,          -- 'sina:hf_NK'
            ts_key      TEXT NOT NULL,          -- 新浪行情日期+时间(原始)，幂等键
            date        TEXT NOT NULL,          -- 北京时间采集日 YYYY-MM-DD
            time        TEXT NOT NULL,          -- 北京时间采集时刻 HH:MM
            last        REAL,                   -- [0] 最新价
            bid         REAL,                   -- [2] 买一
            ask         REAL,                   -- [3] 卖一(主看板估值用价)
            high        REAL,                   -- [4]
            low         REAL,                   -- [5]
            prev_settle REAL,                   -- [7] 昨结算
            quote_date  TEXT,                   -- [12] 新浪行情日期
            quote_time  TEXT,                   -- [6] 新浪行情时间
            created_at  TEXT NOT NULL,
            UNIQUE(code, source, ts_key)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_nk_fut_date ON nk_futures_intraday(date, time)"
    )
    conn.commit()


def _parse_hf_nk(raw: str) -> dict:
    """解析 hq_str_hf_NK="..." 串为字段字典；异常抛 ValueError。"""
    m = re.search(r'hq_str_hf_NK="([^"]*)"', raw or "")
    if not m:
        raise ValueError(f"无法解析 hf_NK 响应: {(raw or '')[:120]}")
    f = m.group(1).split(",")
    if len(f) < 13:
        raise ValueError(f"hf_NK 字段不足({len(f)}): {(raw or '')[:120]}")

    def num(idx, default=0.0):
        try:
            return float(f[idx]) if f[idx] not in ("", "-") else default
        except (ValueError, IndexError):
            return default

    last, bid, ask = num(0), num(2), num(3)
    if not (10000 < last < 200000):
        raise ValueError(f"hf_NK 报价异常: last={last}, raw={(raw or '')[:120]}")
    qdate = str(f[12]).strip()[:10]
    qtime = str(f[6]).strip()[:8]
    if not qdate:
        raise ValueError("hf_NK 无行情日期，拒绝落库")
    return {
        "last": last, "bid": bid or last, "ask": ask or last,
        "high": num(4), "low": num(5), "prev_settle": num(7),
        "quote_date": qdate, "quote_time": qtime,
        "ts_key": f"{qdate} {qtime}",
    }


def fetch_raw() -> str:
    if requests is None:
        raise RuntimeError("requests 未安装")
    r = requests.get(SINA_URL, headers=HEADERS, timeout=12)
    r.raise_for_status()
    r.encoding = "gbk"
    return r.text


def upsert(conn: sqlite3.Connection, q: dict, now_cst: datetime) -> int:
    if not q["ts_key"]:
        return 0
    cur = conn.execute(
        """INSERT OR REPLACE INTO nk_futures_intraday
           (code, source, ts_key, date, time, last, bid, ask, high, low,
            prev_settle, quote_date, quote_time, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "NK", "sina:hf_NK", q["ts_key"],
            now_cst.strftime("%Y-%m-%d"), now_cst.strftime("%H:%M"),
            q["last"], q["bid"], q["ask"], q["high"], q["low"],
            q["prev_settle"], q["quote_date"], q["quote_time"],
            now_cst.strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    return cur.rowcount


def main() -> int:
    selftest = "--selftest" in sys.argv
    now_jst = datetime.now(JST)

    # 🔴 [2026-12-13 东哥定] 非交易时段直接退出、**不联网取数**：
    #    时段判断必须前置于 fetch_raw()，周末/夜盘间隙/盘后一律不发请求。
    #    selftest 例外（它专门用来验证取价解析，不受门控）。
    if not selftest and not in_nk_session(now_jst):
        logger.info(f"期货非交易时段跳过、不取数 (JST {now_jst:%Y-%m-%d %a %H:%M})")
        return 0

    try:
        raw = fetch_raw()
        q = _parse_hf_nk(raw)
    except Exception as e:
        logger.error(f"新浪 hf_NK 取价/解析失败: {type(e).__name__}: {e}")
        return 2
    logger.info(
        f"hf_NK last={q['last']} bid={q['bid']} ask={q['ask']} "
        f"quote={q['quote_date']} {q['quote_time']} ts_key={q['ts_key']}"
    )
    if selftest:
        return 0

    now_cst = datetime.now(CST)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        ensure_table(conn)
        n = upsert(conn, q, now_cst)
        conn.commit()
        logger.info(f"本轮写入 {n} 行 (date={now_cst:%Y-%m-%d} time={now_cst:%H:%M})")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
