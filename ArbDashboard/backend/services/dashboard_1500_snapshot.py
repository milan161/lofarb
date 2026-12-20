# -*- coding: utf-8 -*-
"""看板 15:00 实时估值快照（2026-12-15 东哥拍板）

🔴 需求口径（东哥原话）：
    「我要的是 15:00 的实时估值，未必一定要‘采样’15:00 得到的数据；
      只需要冻结看板 15:00 显示的实时估值，前后时间有点误差 30 秒都可以接受。」

   即：拍的是**看板本身在 15:00 那一刻显示的 rt_val**（get_unified_dashboard_data
   算完、盘后收敛之前的值），不再从 fund_intraday_quotes 分钟采样表拼凑。
   为什么必须用看板值：分钟采样表只覆盖 target_codes 约 20 只、时刻是分钟级
   （13:11/13:35/14:55…），导致只有个别基金带「冻」——与东哥要的「全看板统一
   冻结 15:00 显示值」不符。

行为：
- 触发：15:00:00~15:00:30（±30s 容差内）任意一次看板重算 / 兜底定时任务主动触发。
- 幂等：按 date 唯一；同一天先到者写入，后到者跳过（先到即"看板 15:00 显示值"）。
- 落库：dashboard_1500_snapshot(date, captured_at, source, rows_json)
  rows_json = {fund_code: {rt_val, rt_premium, realtime_price, ...}}
- 盘后：apply_post_close_valuation 只读本表；快照里有的基金 → rt_val=快照值 + 标「冻」，
  没有的基金 → 不动、不标（fail-closed，绝不臆造）。
- 失败只 warning，绝不影响看板主流程；宁可无快照，也不落假值。
"""
import json
import logging
import sqlite3
import threading
from datetime import datetime, time as _dtime

logger = logging.getLogger('services.fund_service')

TABLE = 'dashboard_1500_snapshot'
# 东哥口径：15:00 前后 ±30s 都算「15:00 的看板估值」
WINDOW_START = _dtime(14, 59, 30)
WINDOW_END = _dtime(15, 0, 30, 999999)  # 含 15:00:30.xxx；31 秒起不算

# 进程内拍快照锁（即使双触发并发，也只有一个能写入；DB 唯一索引兜底跨进程）
_CAPTURE_LOCK = threading.Lock()


def _ensure_table(db) -> bool:
    """幂等建表；不动公共 db_manager 建表（与其它服务自建列同款做法）。"""
    if db is None:
        return False
    try:
        conn = db._get_conn()
        try:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {TABLE} ("
                "date TEXT PRIMARY KEY, captured_at TEXT, source TEXT, rows_json TEXT)"
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"[1500快照] 建表失败（本轮不拍）: {e}")
        return False


def in_capture_window(now: datetime) -> bool:
    t = now.time()
    return WINDOW_START <= t <= WINDOW_END


def has_snapshot(db, date_str: str) -> bool:
    if db is None:
        return False
    try:
        conn = db._get_conn()
        try:
            return conn.execute(
                f"SELECT 1 FROM {TABLE} WHERE date=?", (date_str,)).fetchone() is not None
        finally:
            conn.close()
    except Exception:
        # 表还没建/库读不了 → 视为无快照，让拍快照流程去建表
        return False


def capture_from_dashboard(result, db, now: datetime = None, source: str = 'request') -> bool:
    """把看板当前 result 的 rt_val 拍成当日 15:00 快照。

    参数 result 必须是**盘后收敛之前**的全量看板行（get_unified_dashboard_data
    在 apply_post_close_* 之前调用本函数）——那时 rt_val 就是看板 15:00 显示值。
    """
    now = now or datetime.now()
    if not in_capture_window(now):
        return False
    if not result or db is None:
        return False
    date_str = now.strftime('%Y-%m-%d')
    with _CAPTURE_LOCK:
        if not _ensure_table(db):
            return False
        if has_snapshot(db, date_str):
            logger.info(f"[1500快照] {date_str} 已有快照，跳过本次 {source} 触发")
            return False
        rows = {}
        for item in result:
            code = str(item.get('fund_code') or '')
            rt = item.get('rt_val')
            if not code or rt is None:
                continue
            try:
                rt = float(rt)
            except (TypeError, ValueError):
                continue
            if rt <= 0:
                continue  # 无实时估值的基金不进快照（盘后也不标「冻」）
            rows[code] = {
                'rt_val': round(rt, 6),
                'rt_premium': item.get('rt_premium'),
                # 看板 15:00 的对冲腿盘口，仅供 tooltip/排障；不参与估值
                'etf_bid1': item.get('etf_bid1'),
                'etf_ask1': item.get('etf_ask1'),
            }
        if not rows:
            logger.warning(f"[1500快照] {source} 触发但看板无有效 rt_val，本轮不落快照")
            return False
        try:
            conn = db._get_conn()
            try:
                # INSERT OR IGNORE：跨进程并发时唯一键兜底，先到者留证
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO {TABLE}(date, captured_at, source, rows_json) "
                    "VALUES (?,?,?,?)",
                    (date_str, now.strftime('%Y-%m-%d %H:%M:%S'), source,
                     json.dumps(rows, ensure_ascii=False, default=str)))
                conn.commit()
                if cur.rowcount <= 0:
                    logger.info(f"[1500快照] {date_str} 已被其它进程写入，本次跳过")
                    return False
            finally:
                conn.close()
        except Exception as e:
            logger.warning(f"[1500快照] 写入失败（不影响看板）: {e}")
            return False
        logger.info(f"[1500快照] {date_str} 已拍 {len(rows)} 只基金看板 rt_val（source={source}）")
        return True


def read_snapshot(db, date_str: str):
    """读当日快照 → (captured_at, rows_dict)；无快照返回 (None, {})。"""
    if db is None:
        return None, {}
    try:
        conn = db._get_conn()
        try:
            row = conn.execute(
                f"SELECT captured_at, rows_json FROM {TABLE} WHERE date=?",
                (date_str,)).fetchone()
        finally:
            conn.close()
    except Exception:
        return None, {}
    if not row:
        return None, {}
    try:
        rows = json.loads(row[1] or '{}')
    except Exception as e:
        logger.warning(f"[1500快照] {date_str} rows_json 解析失败: {e}")
        return row[0], {}
    return row[0], rows


def read_latest_snapshot(db, before_date: str = None):
    """[2026-12-20 东哥定] 读最近一条快照 → (date_str, captured_at, rows_dict)。

    用于周末/节假日：主看板要显示「实时估值+冻」而不是「休」，冻结值取最近
    一个交易日 15:00 真实拍下的看板估值（真实历史数据，非臆造兜底）。
    before_date 给定时只取 < 该日期的快照（避免误取"今天"尚未完成的快照）。
    无快照返回 (None, None, {})。
    """
    if db is None:
        return None, None, {}
    try:
        conn = db._get_conn()
        try:
            sql = f"SELECT date, captured_at, rows_json FROM {TABLE}"
            params = ()
            if before_date:
                sql += " WHERE date < ?"
                params = (before_date,)
            sql += " ORDER BY date DESC LIMIT 1"
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
    except Exception:
        return None, None, {}
    if not row:
        return None, None, {}
    try:
        rows = json.loads(row[2] or '{}')
    except Exception as e:
        logger.warning(f"[1500快照] {row[0]} rows_json 解析失败: {e}")
        return row[0], row[1], {}
    return row[0], row[1], rows
