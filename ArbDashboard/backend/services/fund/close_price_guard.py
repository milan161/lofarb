import os
import sys
import json
import time
import threading
import functools
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import pandas as pd
from typing import List, Dict, Any, Optional, Set
import logging
import requests
import yaml

from arbcore.calculators.valuation_data_engine import resolve_method
from arbcore.calculators.unified_valuation import basket_valuation
from arbcore.analysis.common import EUR_FUND_CODES
from services.realtime_freeze import apply_post_close_price_convergence
from arbcore.utils.sina_throttle import throttle_sina_request as _throttle_sina_request

from services.fund.http_clients import (
    _SinaForceIPv4Adapter, _sina_session, _HOLDING_NAME_LOCK, _HOLDING_NAME_CACHE,
    _sanitize_json_floats, _scalar_level, _tencent_symbol_code, _fetch_holding_names,
    _EX_LABEL, _ZNB_EX, _rt_blank_reason, _fund_requires_futu, _normalize_empty_symbol,
)
from services.fund.yaml_registry import (
    _CONFIG_YAML_PATH, _FUNDS_WITH_SPOT_RATE, _FUNDS_SUB_CATEGORY,
    _YAML_TRADE_ETF, _YAML_TRADE_FUTURE, _YAML_VALUATION_PORTFOLIO,
    _DB_TRADE_ETF, _DB_TRADE_FUTURE, _TRADE_COLS_READY,
    _ensure_trade_columns, _ensure_holding_kind_column,
    _holding_kind_of, _trade_etf_of, _trade_future_of,
)
from services.fund.cache_store import (
    _FUTURES_CACHE_TTL, _futures_cache, BOND_ETF_CODES, DashboardCache,
    _dashboard_cache, _valuation_meta_cache, _daily_snapshot, _ensure_daily_snapshot,
)
from services.fund.fx_quotes import (
    _get_realtime_spot_fx, _get_realtime_jpy_spot_fx, _get_realtime_eur_spot_fx, _get_db_latest_spot,
)
from services.fund.futures_quotes import (
    _is_trading_day, _sina_field, _nk_quote_date, _quote_newer_than_base,
    SSEFuturesReader, _sse_reader, _get_ag0_future_quote, _get_m0_future_quote,
    _extract_sina_vwap, _futures_session_open, _in_day_session_window,
    _futures_row_stale, _get_futures_official_price,
)
from services.fund.index_repo import (
    _clean_index_symbol, _is_hk_index_symbol, _is_a_share_index_symbol,
    _classify_index_symbol, _build_index_daily_backup, prefetch_index_changes,
    _fetch_realtime_indices,
)
from arbcore.utils import silent_failures

logger = logging.getLogger('services.fund_service')

class ClosePriceGuardMixin:
    def _ensure_today_close_price(self) -> None:
        """[AI-2026-08-20] 盘后兜底：时间 ≥15:00 且今天 price 仍为 NULL 时，
        调 daily_updater 立刻写今天收盘价。
        解决主看板盘后显示"昨天收盘"的问题。

        [AI-2026-08-26] 防子进程风暴：dashboard 分分类串行计算时，每个分类都会调用本方法，
        只要今天仍有 price IS NULL 的行就会 spawn 一个 _step4_fetch_prices 子进程，
        多个分类并发 = 多个子进程同时抢 SQLite 写锁（WAL 排队），全部变慢/超时后下一轮又起新的，
        曾实测 8 进程并发拖垮 1 核机器（2026-08-26 22:33）。加非阻塞锁：已有兜底在跑则跳过本轮。
        """
        if datetime.now().hour < 15:
            return
        # [AI-2026-10-11 东哥拍板] **非交易日（周末/法定假期）直接返回**。
        # 缺陷：原判据只有 `hour < 15` 一道闸 —— 周末/假期当天 `unified_fund_history` 里
        #   `date=today AND price IS NULL` 恒成立（休市无行情，永远补不进来），
        #   而本方法由 `get_unified_dashboard_data()` 每次生成看板数据时调用
        #   ⇒ 周末/假期**每次看板刷新（约 45s）都 spawn 一个 _step4_fetch_prices 子进程**，
        #   空转 + 狂刷日志（实测 2026-10-11 周日 20:20~20:24 连刷 7 条「✅ [盘后兜底]」）。
        # 判据与 daily_updater / main.py 盘后兜底循环同口径：A股交易日历，不可用时退回周末判断。
        try:
            from arbcore.utils.market_calendar import is_trading_day as _is_td_fs
            _fs_today_td = _is_td_fs('A_SHARE', datetime.now().date())
        except Exception:
            _fs_today_td = datetime.now().weekday() < 5
        if not _fs_today_td:
            return
        # [AI-2026-10-11 方案A·东哥拍板] 进程内「当日已补齐」记忆：拉齐后**当天不再查 DB**。
        #   本方法由每次看板刷新调用，原实现每刷新一次就查一次 DB（交易日盘后亦然）。
        today = datetime.now().strftime('%Y-%m-%d')
        if getattr(self, '_ensure_close_done_date', None) == today:
            return
        # [AI-2026-08-26] 非阻塞锁：已有兜底子进程在跑（含 120s 窗口）则本轮跳过
        if not self._ensure_close_lock.acquire(blocking=False):
            logger.debug("[盘后兜底] 已有兜底子进程在跑，跳过本轮")
            return
        try:
            # [AI-2026-10-11 方案A] 判据由「count == 0（严格无 NULL）」改为**覆盖率**——
            #   旧判据下只要当天有任意 1 只基金拿不到价（债券/封闭 LOF 等真·无日K线），
            #   count 恒 > 0 ⇒ 每次看板刷新都 spawn 子进程空转（实测 10-11 周日 count 恒 = 120）。
            #   新判据与 main.py `_count_today_close_prices` **完全同口径**：
            #     covered  = unified_fund_list 中今日 price 非空的只数；
            #     expected = unified_fund_list 只数 − 其中「真·无日K线」名单(no_kline_funds.json)只数。
            conn = self.db._get_conn()
            try:
                _list_codes = {str(r[0]) for r in conn.execute(
                    "SELECT fund_code FROM unified_fund_list").fetchall() if r[0]}
                _covered = conn.execute(
                    "SELECT COUNT(*) FROM unified_fund_history WHERE date=? AND price IS NOT NULL"
                    " AND fund_code IN (SELECT fund_code FROM unified_fund_list)",
                    (today,)).fetchone()[0]
            finally:
                try:
                    conn.close()
                except BaseException as e:
                    silent_failures.note('services.fund.close_price_guard._ensure_today_close_price', e)
            _denied = 0
            try:
                import json as _json
                _dl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        '..', '..', '..', 'arbcore', 'config', 'no_kline_funds.json')
                if os.path.exists(_dl_path):
                    with open(_dl_path, 'r', encoding='utf-8') as _f:
                        _denied = len(set(_json.load(_f).keys()) & _list_codes)
            except Exception:
                _denied = 0   # 名单读不了按 0 算（宁多试一次，不误判为"已齐"）
            _expected = max(len(_list_codes) - _denied, 0)
            if _expected <= 0 or _covered >= _expected:
                self._ensure_close_done_date = today   # 已齐 → 当天不再查
                return
            count = _expected - _covered               # 仅用于日志展示"尚缺几只"
            # [AI-2026-08-20] 调 daily_updater 写今天收盘价（幂等，已写则跳过）
            import subprocess, os
            scripts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scheduler')
            script_path = os.path.join(scripts_dir, 'daily_updater.py')
            python_exe = sys.executable
            # 用 -c 调用，只跑 _step4_fetch_prices
            code = f"""
import sys
sys.path.insert(0, r'{scripts_dir}')
from daily_updater import DailyUpdater
DailyUpdater()._step4_fetch_prices()
"""
            subprocess.run([python_exe, '-c', code], capture_output=True, timeout=120)
            logger.info(f"✅ [盘后兜底] 今日收盘价写入完成（写入前缺 {count} 只；覆盖 {_covered}/{_expected}）")
        except Exception as e:
            logger.warning(f"⚠️ [盘后兜底] 写入今天收盘价失败: {e}")
        finally:
            self._ensure_close_lock.release()

