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
    _YAML_TRADE_ETF, _YAML_TRADE_FUTURE, _YAML_VALUATION_PORTFOLIO, yaml_cfg,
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
    _futures_row_stale, _get_futures_official_price, _FUTURES_DISPLAY_NAMES,
)
from services.fund.index_repo import (
    _clean_index_symbol, _is_hk_index_symbol, _is_a_share_index_symbol,
    _classify_index_symbol, _build_index_daily_backup, prefetch_index_changes,
    _fetch_realtime_indices,
)
from arbcore.utils import silent_failures

logger = logging.getLogger('services.fund_service')

class HistoryAndMetaMixin:
    def get_fund_history(self, fund_code: str) -> List[Dict[str, Any]]:
        """
        历史对账数据（验算用）。
        - 净值只取官方净值 h.nav，缺失即返回 NULL（让前端显示 '-'），
          绝不用 fund_daily_factors.nav 兜底（那是虚假的旧净值，违背"不 bfill"原则，
          曾导致 9-11 等 T+1 未公布日错误显示成前一交易日净值）。
        - 不过滤当天行（exchange_rate LEFT JOIN 可能带回当天汇率，用于显示）
        - 不将 None 填充为 0（让前端正确显示 '-'）
        """
        conn = self.db._get_conn()
        try:
            today = datetime.now().strftime('%Y-%m-%d')

            # 1. 基础历史数据 (包含静态估值、汇率、hedge/position 来自 fund_daily_factors；
            #    净值 h.nav 缺失即 NULL，不向 f.nav 兜底)
            query_hist = """
            SELECT h.date, h.price,
                   h.nav as nav,
                   h.static_val, h.holding_static_val, h.premium as static_premium, h.calibration,
                   h.index_close, h.index_pct, h.shares, h.shares_added, h.trade_volume, h.turnover_rate, h.volume,
                   h.valuation_error,
                   r.usd_cny_mid, r.hkd_cny_mid, r.jpy_cny_mid, r.eur_cny_mid,
                   f.hedge, f.position
            FROM unified_fund_history h
            LEFT JOIN exchange_rate r ON h.date = r.date
            LEFT JOIN fund_daily_factors f ON h.date = f.date AND h.fund_code = f.fund_code
            WHERE h.fund_code = ? ORDER BY h.date DESC LIMIT 60
            """
            df = pd.read_sql(query_hist, conn, params=(fund_code,))
            if df.empty: return []

            # 判断基金类型：港币/日元/欧元基金，在返回的 usd_cny_mid 字段里替换对应汇率
            is_hkd_fund = False
            is_jp_fund = False
            is_eur_fund = False
            try:
                fund_info_df = pd.read_sql("SELECT category, idx_name FROM unified_fund_list WHERE fund_code=? LIMIT 1", conn, params=(fund_code,))
                if not fund_info_df.empty:
                    cat = str(fund_info_df.iloc[0]['category'] or '')
                    idx_name = str(fund_info_df.iloc[0]['idx_name'] or '')
                    if '亚洲' in cat or '恒生' in idx_name or '香港' in idx_name or 'H股' in idx_name or '港币' in idx_name:
                        is_hkd_fund = True
                    if '日本' in cat:
                        is_jp_fund = True
                    if fund_code in EUR_FUND_CODES:
                        is_eur_fund = True
            except BaseException as e:
                silent_failures.note('services.fund.history_and_meta.get_fund_history', e)

            if is_hkd_fund and 'hkd_cny_mid' in df.columns:
                df['usd_cny_mid'] = df['hkd_cny_mid']
            if is_jp_fund and 'jpy_cny_mid' in df.columns:
                df['usd_cny_mid'] = df['jpy_cny_mid']
            if is_eur_fund and 'eur_cny_mid' in df.columns:
                df['usd_cny_mid'] = df['eur_cny_mid']

            # [AI-2026-10-07] 估值来源弹窗展示用：附加估值组合(valuation_portfolio) +
            # 跟踪指数(related_index) + 汇率币种(fx_currency)，供前端按"指数+参考ETF"渲染，
            # 取代原先扫描历史行 *_price 键（指数法基金无篮子→持仓空白/错显）。
            vp_list = []
            rel_idx_str = ''
            fx_ccy = 'USD'
            try:
                ri_df = pd.read_sql("SELECT related_index FROM unified_fund_list WHERE fund_code=? LIMIT 1", conn, params=(fund_code,))
                if not ri_df.empty:
                    rel_idx_str = str(ri_df.iloc[0]['related_index'] or '')
                yf = next((f for f in (yaml_cfg.get('funds') or []) if str(f.get('code')) == str(fund_code)), None)
                if yf:
                    vp_list = yf.get('valuation_portfolio') or yf.get('hedging_portfolio') or []
            except Exception as e:
                silent_failures.note('services.fund.history_and_meta.get_fund_history', e)
            if is_eur_fund:
                fx_ccy = 'EUR'
            elif is_jp_fund:
                fx_ccy = 'JPY'
            elif is_hkd_fund:
                fx_ccy = 'HKD'

            # 计算估值误差（绝对差值）: val_error_pct = static_val - nav（非百分比）
            # [AI-2026-07-04] 改为绝对差值，不再用百分比
            if 'valuation_error' in df.columns:
                df['val_error_pct'] = df['valuation_error']
            mask = df['val_error_pct'].isna() if 'val_error_pct' in df.columns else pd.Series([True] * len(df))
            valid_mask = mask & (df['static_val'] > 0) & (df['nav'] > 0)
            if valid_mask.any():
                if 'val_error_pct' not in df.columns:
                    df['val_error_pct'] = 0.0
                df.loc[valid_mask, 'val_error_pct'] = df.loc[valid_mask, 'static_val'] - df.loc[valid_mask, 'nav']

            # 找最新有效净值（用于展示，不填充到行数据里）
            valid_nav_rows = df[df['nav'] > 0]
            if not valid_nav_rows.empty:
                latest_nav = valid_nav_rows.iloc[0]['nav']
                latest_nav_date = valid_nav_rows.iloc[0]['date']
            else:
                latest_nav, latest_nav_date = 0, '-'

            # 计算各项变动百分比
            # 注意: shift(-1) 获取前一交易日（因为倒序）。对 None/0 要特别处理防止除零
            def safe_pct_change(series):
                shifted = series.shift(-1)
                result = pd.Series([None] * len(series), index=series.index)
                valid = (shifted.notna()) & (shifted != 0) & (series.notna())
                result[valid] = (series[valid] / shifted[valid] - 1) * 100
                return result

            if 'usd_cny_mid' in df.columns:
                # 汇率不 bfill：中国假期（如端午）不公布中间价，应显示 '-'
                df['usd_cny_mid_chg'] = safe_pct_change(df['usd_cny_mid'])
            df['price_chg'] = safe_pct_change(df['price'])
            df['nav_chg'] = safe_pct_change(df['nav'])
            df['static_val_chg'] = safe_pct_change(df['static_val'])

            # [AI-2026-08-06] 修复：新增份额须基于【相邻交易日】差值；
            # 中间日缺失(如 VPS 漏采)时显式留空，禁止跨日兜底造出假差值。
            # df 按 date DESC，改为升序后用 shift(1) 取严格前一日，仅当前一日有值且间隔<=4天才算。
            if 'shares' in df.columns:
                _asc = df.sort_values('date')
                _prev = _asc['shares'].shift(1)
                _gap = (pd.to_datetime(_asc['date']) - pd.to_datetime(_asc['date'].shift(1))).dt.days
                _calc = (_asc['shares'] - _prev).where(_prev.notna() & (_gap <= 4))
                _asc['shares_added'] = _calc
                df['shares_added'] = _asc['shares_added']

            # [2026-07-30] 换手率（与 woody 网页对齐，彻底修正此前用成交额错算）
            #   成交量(份) = trade_volume(手) × 100，份额(份) = shares(万) × 10000
            #   换手率% = 成交量(份)/份额(份) × 100 = trade_volume(手) / shares(万)
            #   新增换手% = trade_volume(手) / shares_added(万)（仅当场内新增>0 才有意义，否则 woody 留空）
            if 'trade_volume' in df.columns and 'shares' in df.columns:
                tv = pd.to_numeric(df['trade_volume'], errors='coerce')
                sh = pd.to_numeric(df['shares'], errors='coerce')
                rate = tv / sh
                df['turnover_rate'] = rate.where((tv > 0) & (sh > 0))

            # 清理 NaN/Inf（不填充 0，保留 None 让前端显示 '-'）
            import numpy as np
            df = df.replace([np.inf, -np.inf], np.nan)

            # 过滤：非交易日行（仅有份额数据无实际行情）排除
            # 条件：price/nav/static_val 全为 None → 删除（shares 单独存在无意义）
            df = df.dropna(subset=['price', 'nav', 'static_val'], how='all')

            # [债券ETF] 为现金管理基金回溯计算静态估值 —— [AI-2026-10-11 东哥拍板]
            #   整块移除：债券/货币 ETF 估值已迁 ETFarb（2026-09-18）；LOFarb「现金管理」分类已空
            #   ⇒ `if fund_code in BOND_ETF_CODES` 恒 False，属死代码（含 511360 国债指数跟踪法 /
            #   511880 日均增长法两条回溯分支，共约 98 行）。原实现见 _deprecated/bond_etf_valuation.py。

            # 2. 构建返回数据
            import math
            
            # [511360] 国债指数历史 —— [AI-2026-10-11] 已随 bond_etf_valuation 一并移除（迁 ETFarb）。
            #   保留空 dict 供下游消费者（行为与原一致：511360 本就不在 LOFarb 基金列表 ⇒ 原就不填充）。
            
            # [511520] 获取国债期货历史数据，附加到每行
            futures_map = {}
            if fund_code == '511520':
                try:
                    cursor = conn.cursor()
                    # 拉 T2609 和 TF2609，取均值
                    t_rows = cursor.execute(
                        "SELECT date, close_price, close_pct FROM futures_daily WHERE symbol='T2609' AND date>='2026-01-01' ORDER BY date DESC"
                    ).fetchall()
                    tf_rows = cursor.execute(
                        "SELECT date, close_price, close_pct FROM futures_daily WHERE symbol='TF2609' AND date>='2026-01-01' ORDER BY date DESC"
                    ).fetchall()
                    t_map = {r[0]: (r[1], r[2]) for r in t_rows}
                    tf_map = {r[0]: (r[1], r[2]) for r in tf_rows}
                    all_dates = sorted(set(list(t_map.keys()) + list(tf_map.keys())), reverse=True)
                    for d in all_dates:
                        t_close, t_pct = t_map.get(d, (None, None))
                        tf_close, tf_pct = tf_map.get(d, (None, None))
                        # 取均值
                        if t_close and tf_close:
                            avg_close = round((t_close + tf_close) / 2, 3)
                        elif t_close:
                            avg_close = t_close
                        elif tf_close:
                            avg_close = tf_close
                        else:
                            continue
                        # 涨幅取均值
                        if t_pct is not None and tf_pct is not None:
                            avg_pct = round((t_pct + tf_pct) / 2, 4)
                        elif t_pct is not None:
                            avg_pct = t_pct
                        elif tf_pct is not None:
                            avg_pct = tf_pct
                        else:
                            avg_pct = None
                        futures_map[d] = {
                            'futures_close': avg_close,
                            'futures_pct': avg_pct,
                        }
                except Exception as e:
                    logger.warning(f"[BondETF] 获取国债期货历史数据失败: {e}")

            # [AI-2026-08-21 → 2026-12-07] 历史弹窗最右列数据源，DB 权威、不回填不兜底。
            #   161226 ← AG0 结算价；159985 ← M0 结算价（futures_daily）。
            #   QDII日本 4 只(513000/513520/159866/513880) ← N225 现货指数收盘价（index_history），
            #     ⚠️ 东哥 12-07 用 woody 截图确认：详情页「NKY价格」= N225 收盘价（静态估值用的价），
            #        **不是 NK 期货结算价**（差几千点）；NK 期货只用于实时估值。文档 200_4 §八。
            #     ⚠️ 513800=TOPIX 走 TOPIX 现货，不映射 NKY。
            #   按 fund_code 精确匹配（白银/豆粕同属「商品」、日本 5 只同属「QDII日本」，按 category 会错挂）。
            settle_maps = {}   # { 'ag0_settle'|'m0_settle'|'nky_close' : {date: {'settle':..,'chg':..}} }
            _fut_map = {'161226': ('AG0', 'ag0_settle'), '159985': ('M0', 'm0_settle')}
            _fut_sym, _settle_key = _fut_map.get(fund_code, ('', ''))
            _nky_sym = fund_code in ('513000', '513520', '159866', '513880')
            try:
                if _fut_sym:
                    _frows = conn.execute(
                        "SELECT date, settle_price FROM futures_daily WHERE symbol=? AND settle_price IS NOT NULL AND settle_price>0 ORDER BY date DESC",
                        (_fut_sym,)
                    ).fetchall()
                    _prices = {r[0]: r[1] for r in _frows}
                    _ds = sorted(_prices.keys(), reverse=True)
                    _m = {}
                    for i in range(len(_ds) - 1):
                        _dc, _dp = _ds[i], _ds[i + 1]
                        if _prices[_dp] and _prices[_dp] > 0 and _prices[_dc] and _prices[_dc] > 0:
                            _m[_dc] = {'settle': _prices[_dc], 'chg': round((_prices[_dc] / _prices[_dp] - 1) * 100, 4)}
                    if _ds:
                        _m[_ds[-1]] = {'settle': _prices[_ds[-1]], 'chg': None}
                    settle_maps[_settle_key] = _m
                if _nky_sym:
                    _nrows = conn.execute(
                        "SELECT date, close FROM index_history WHERE symbol='N225' AND close IS NOT NULL AND close>0 ORDER BY date DESC"
                    ).fetchall()
                    _prices = {r[0]: r[1] for r in _nrows}
                    _ds = sorted(_prices.keys(), reverse=True)
                    _m = {}
                    for i in range(len(_ds) - 1):
                        _dc, _dp = _ds[i], _ds[i + 1]
                        if _prices[_dp] and _prices[_dc]:
                            _m[_dc] = {'settle': _prices[_dc], 'chg': round((_prices[_dc] / _prices[_dp] - 1) * 100, 4)}
                    if _ds:
                        _m[_ds[-1]] = {'settle': _prices[_ds[-1]], 'chg': None}
                    settle_maps['nky_close'] = _m
            except Exception as e:
                logger.warning(f"[FundHistory] 获取结算价/NKY收盘价失败 {fund_code}: {e}")

            # [AI-2026-07-21] 获取该基金跟踪的ETF历史价格
            # 单主ETF基金（如162411→XOP）显示净值（netvalue），列名"XOP净值"
            # 多篮子基金（如161116→GLD+^GLD-EU）显示价格（price），列名"GLD价格/^GLD-EU价格"
            yaml_trade_etf = _trade_etf_of(fund_code)  # [2026-11-26] DB 权威，YAML 兜底
            etf_price_map = {}  # {symbol: {date: {price, chg}}}
            is_single_etf = False  # 异常保护，避免 UnboundLocalError
            col_name = 'price'
            try:
                # 1) 从 related_index 获取主 ETF
                fl_row = conn.execute("SELECT related_index FROM unified_fund_list WHERE fund_code=?", (fund_code,)).fetchone()
                trade_etf = fl_row[0] if fl_row and fl_row[0] and fl_row[0] != '-' else ''
                has_basket = conn.execute("SELECT COUNT(*) FROM fund_basket_weights WHERE fund_code=?", (fund_code,)).fetchone()[0] > 0
                # [AI-2026-10-07 东哥抓错] 指数法基金（yaml 未声明 trade_etf 且无篮子）的 related_index 是"指数名"，
                #   绝不能当 ETF 去 usa_etf_daily_prices 取价——会同名美股 ETF 撞车：
                #   如 related_index='DAX'(德国DAX指数~25266) 撞 Global X DAX Germany ETF(美股代码就叫 DAX，~44.71)。
                #   这类基金一律只走下方 real_index_map（index_history 的 index_close/index_pct）。
                _is_index_based = (not yaml_trade_etf) and (not has_basket)
                etf_symbols = [trade_etf] if (trade_etf and not _is_index_based) else []

                # 2) 从 basket 获取所有 ETF 符号（含锚点变体如 ^GLD-EU）
                basket_rows = conn.execute(
                    "SELECT DISTINCT underlying_symbol FROM fund_basket_weights WHERE fund_code=? AND date=(SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?)",
                    (fund_code, fund_code)
                ).fetchall()
                for br in basket_rows:
                    sym = br[0]
                    if sym and sym not in etf_symbols:
                        etf_symbols.append(sym)

                # 判断：单主ETF（有yaml_trade_etf且仅此一个symbol）且【无篮子权重表】→ 显示净值；否则显示价格
                # [AI-2026-07-29] 修复164701误判：164701篮子仅GLD=100%(SLV权重0未入库)，且 related_index/trade_etf 恰为GLD，
                #   导致 etf_symbols=['GLD'] 被当成单ETF→显示"GLD净值"。但164701本质是有篮子表的基金，应按多篮子显示"GLD价格"。
                #   故加 has_basket 约束：凡 fund_basket_weights 有记录者一律视为多篮子→取价格（与 dynamic_valuation 口径一致）。
                is_single_etf = (not has_basket) and bool(yaml_trade_etf) and len(etf_symbols) == 1 and etf_symbols[0] == yaml_trade_etf
                col_name = 'netvalue' if is_single_etf else 'price'

                # 3) 逐个查询
                for sym in etf_symbols:
                    etf_rows = conn.execute(
                        f"SELECT date, {col_name} FROM usa_etf_daily_prices WHERE symbol=? AND {col_name} IS NOT NULL AND {col_name} > 0 ORDER BY date DESC",
                        (sym,)
                    ).fetchall()
                    if etf_rows:
                        prices = {r[0]: r[1] for r in etf_rows if r[1] is not None}
                        dates_sorted = sorted(prices.keys(), reverse=True)
                        etf_chg = {}
                        for i in range(len(dates_sorted) - 1):
                            d_curr, d_prev = dates_sorted[i], dates_sorted[i + 1]
                            if prices[d_prev] and prices[d_prev] > 0 and prices[d_curr] and prices[d_curr] > 0:
                                etf_chg[d_curr] = (prices[d_curr] / prices[d_prev] - 1) * 100
                        etf_price_map[sym] = {
                            d: {'price': prices[d], 'chg': etf_chg.get(d)} for d in prices
                        }
            except Exception as e:
                logger.warning(f"[FundHistory] 获取ETF历史价格失败 {fund_code}: {e}")

            # [2026-07-30] 构建 per-symbol 的 date->weight 映射，供历史行附加 {sym}_weight 列（权重以百分比存储）
            # 部分日期可能缺失篮子权重行（同步间隙），lookup_weight 回退到"该标的最近一个 <= 该日期"的权重
            weight_by_sym = {}
            try:
                wrows = conn.execute(
                    "SELECT date, underlying_symbol, weight FROM fund_basket_weights WHERE fund_code=?",
                    (fund_code,)
                ).fetchall()
                for wd, wsym, wval in wrows:
                    if wval is not None:
                        weight_by_sym.setdefault(wsym, {})[str(wd)[:10]] = float(wval)
            except Exception as e:
                logger.warning(f"[FundHistory] 读取篮子权重失败 {fund_code}: {e}")

            def lookup_weight(row_date: str, sym: str):
                dmap = weight_by_sym.get(sym)
                if not dmap:
                    return None
                if row_date in dmap:
                    return dmap[row_date]
                cand = [d for d in dmap if d <= row_date]
                if cand:
                    return dmap[max(cand)]
                return None

            # [AI] 从 index_history 获取真正的指数数据，覆盖可能被错误写入 SPY 的 index_close
            real_index_map = {}
            if trade_etf:
                try:
                    idx_rows = conn.execute("SELECT date, close FROM index_history WHERE symbol=? ORDER BY date DESC", (trade_etf,)).fetchall()
                    if idx_rows:
                        idx_prices = {r[0]: r[1] for r in idx_rows}
                        idx_dates = sorted(idx_prices.keys(), reverse=True)
                        for i in range(len(idx_dates) - 1):
                            d_curr, d_prev = idx_dates[i], idx_dates[i + 1]
                            if idx_prices[d_prev] and idx_prices[d_prev] > 0:
                                chg = (idx_prices[d_curr] / idx_prices[d_prev] - 1) * 100
                                real_index_map[d_curr] = {'close': idx_prices[d_curr], 'pct': round(chg, 4)}
                        if len(idx_dates) > 0:
                            real_index_map[idx_dates[-1]] = {'close': idx_prices[idx_dates[-1]], 'pct': None}
                except BaseException as e:
                    silent_failures.note('services.fund.history_and_meta.get_fund_history', e)

            # [AI-2026-07-20] 从 usa_etf_daily_prices.netvalue 获取ETF真实NAV（XOP/GLD等）
            # real_index_map 为空说明 index_history 无该 ETF 数据，从 usa_etf_daily_prices 补充
            usa_netvalue_map = {}
            if yaml_trade_etf and not real_index_map:
                try:
                    nv_rows = conn.execute(
                        "SELECT date, netvalue FROM usa_etf_daily_prices WHERE symbol=? AND netvalue IS NOT NULL AND netvalue > 0 ORDER BY date DESC",
                        (yaml_trade_etf,)
                    ).fetchall()
                    if nv_rows:
                        nv_dict = {r[0]: r[1] for r in nv_rows}
                        nv_dates = sorted(nv_dict.keys(), reverse=True)
                        for i in range(len(nv_dates) - 1):
                            d_curr, d_prev = nv_dates[i], nv_dates[i + 1]
                            if nv_dict[d_prev] and nv_dict[d_prev] > 0:
                                chg = (nv_dict[d_curr] / nv_dict[d_prev] - 1) * 100
                                usa_netvalue_map[d_curr] = {'close': nv_dict[d_curr], 'pct': round(chg, 4)}
                        if len(nv_dates) > 0:
                            usa_netvalue_map[nv_dates[-1]] = {'close': nv_dict[nv_dates[-1]], 'pct': None}
                except Exception as e:
                    logger.warning(f"[FundHistory] usa_netvalue_map 构建失败 {yaml_trade_etf}: {e}")

            # [AI-2026-10-11] 511360 国债指数映射 —— 原由已删除的 bond_etf_valuation 块填充；
            #   删块时漏留本行定义 ⇒ NameError（仅 `fund_code == '511360'` 路径可达，
            #   LOFarb 无此基金故未爆；但属未定义名隐患）。保留空 dict = 与"本就不填充"行为一致。
            treasury_map = {}

            data_list = []
            for _, row in df.iterrows():
                item = {}
                for k in df.columns:
                    v = row[k]
                    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                        continue  # 跳过 NaN/Inf，前端自然显示 '-'
                    if v is not None:
                        item[k] = v

                item['nav_date'] = latest_nav_date
                item['latest_nav'] = latest_nav
                # [AI-2026-10-07] 估值来源弹窗用：附估值组合/跟踪指数/汇率币种
                item['valuation_portfolio'] = vp_list
                item['related_index'] = rel_idx_str
                item['fx_currency'] = fx_ccy
                # [2026-11-28 东哥定] 持仓穿透种类：oil/india，供持仓穿透入口表按种类路由详情页
                item['holding_kind'] = _holding_kind_of(fund_code)

                # [AI-2026-06-28] 静态溢价已由入库时用 T-1 净值算好，直接使用 h.premium
                # 不再覆盖计算，避免 AI 瞎改

                # [511360] 附加国债指数数据
                if fund_code == '511360':
                    row_date = str(item.get('date', ''))[:10]
                    idx_data = treasury_map.get(row_date)
                    if idx_data:
                        item['idx_close'] = idx_data['idx_close']
                        item['idx_pct'] = idx_data['idx_pct']

                # [AI] 覆盖真实指数数据
                if real_index_map and trade_etf:
                    row_date = str(item.get('date', ''))[:10]
                    if row_date in real_index_map:
                        item['index_close'] = real_index_map[row_date]['close']
                        item['index_pct'] = real_index_map[row_date]['pct']
                    else:
                        item['index_close'] = None
                        item['index_pct'] = None

                # [AI-2026-07-20] 从 usa_etf_daily_prices.netvalue 补充ETF真实NAV
                if item.get('index_close') is None and usa_netvalue_map:
                    row_date = str(item.get('date', ''))[:10]
                    if row_date in usa_netvalue_map:
                        item['index_close'] = usa_netvalue_map[row_date]['close']
                        item['index_pct'] = usa_netvalue_map[row_date]['pct']

                # [511520] 附加国债期货数据 + 回测预估净值
                if fund_code == '511520':
                    row_date = str(item.get('date', ''))[:10]
                    fut_data = futures_map.get(row_date)
                    if fut_data:
                        item['futures_close'] = fut_data['futures_close']
                        item['futures_pct'] = fut_data['futures_pct']

                    # 回测: 用前一日NAV + 日均票息 + T2609方向修正 → 预估今日NAV
                    # [AI-2026-10-11] BOND_ETF_META 已随 bond_etf_valuation 移除（迁 ETFarb）⇒
                    #   就地取原默认值 0.0082（本分支由 `fund_code == '511520'` 守卫，LOFarb 无此基金）。
                    daily_coupon = 0.0082
                    t_pct = fut_data.get('futures_pct') if fut_data else None
                    if len(data_list) > 0 and t_pct is not None:
                        prev_item = data_list[-1]
                        prev_nav = prev_item.get('nav')
                        if prev_nav and prev_nav > 0:
                            estimated_nav = prev_nav + daily_coupon + prev_nav * t_pct / 100 * 1.0
                            item['estimated_nav'] = round(estimated_nav, 4)
                            item['estimation_error'] = round(estimated_nav - item.get('nav', 0), 4) if item.get('nav') else None
                            item['estimation_error_pct'] = round(abs(estimated_nav - item.get('nav', 0)) / item.get('nav', 1) * 100, 4) if item.get('nav') and item.get('nav', 0) > 0 else None

                # [通用] 附加ETF历史价格（如XOP价格、XOP价格涨跌幅）
                if etf_price_map:
                    row_date = str(item.get('date', ''))[:10]
                    for etf_sym, sym_data in etf_price_map.items():
                        ed = sym_data.get(row_date)
                        if ed:
                            item[f'{etf_sym}_price'] = ed['price']
                            item[f'{etf_sym}_price_chg'] = ed.get('chg')
                            # [2026-07-30] 附加该底层标的当日权重（百分比），供历史页 "标的权重" 列显示（缺失日回退最近权重）
                            w = lookup_weight(row_date, etf_sym)
                            if w is not None:
                                item[f'{etf_sym}_weight'] = round(w, 4)

                # [AI-2026-08-21 → 2026-10-11 泛化] 期货：附加结算价（历史弹窗"结算价"列）
                #   161226 → ag0_settle；159985 → m0_settle（前端两列二选一显示）
                if settle_maps:
                    row_date = str(item.get('date', ''))[:10]
                    for _k, _mp in settle_maps.items():
                        _sv = _mp.get(row_date)
                        if _sv:
                            item[_k] = _sv['settle']
                            item[_k + '_chg'] = _sv['chg']

                item['is_single_etf'] = is_single_etf
                data_list.append(item)

            # [AI-2026-08-21] 历史对账页不展示"今天"这一行：
            # 今天行 nav/price 多数为 NULL（盘中未收盘），且白银今天行 AG0 结算价实为昨结算，显示会误导。
            # 东哥明确：历史记录页不需要今天行（其他基金今天行全空、视觉上本就无此行）。
            # 顶部全局汇率走 get_market_overview，不依赖本接口 today 行，故过滤安全。
            data_list = [x for x in data_list if str(x.get('date', ''))[:10] != today]

            return data_list
        finally:
            conn.close()

    def get_market_overview(self, market_data_service=None) -> Dict[str, Any]:
        conn = self.db._get_conn()
        res = {"rates": {}, "usd_change": 0, "hkd_change": 0, "active_sources": [], "stats": {"fund_count": 0}}
        
        # [V4.6] 修复行情状态未显示的 Bug
        if market_data_service:
            res["active_sources"] = market_data_service.get_active_source_names()
            
        try:
            rates_df = pd.read_sql_query("SELECT * FROM exchange_rate ORDER BY date DESC LIMIT 2", conn)
            if not rates_df.empty:
                row_dict = rates_df.iloc[0].to_dict()
                # [AI-2026-07-07] 将 NaN 转为 None，避免 JSON 序列化崩溃（SQL NULL → pandas NaN → JSON 非法）
                res["rates"] = {k: (None if pd.isna(v) else v) for k, v in row_dict.items()}
                # 计算涨跌幅（百分比）
                if len(rates_df) >= 2:
                    current = rates_df.iloc[0]
                    previous = rates_df.iloc[1]
                    # USD/CNY 涨跌幅
                    if 'usd_cny_mid' in current and pd.notna(current.get('usd_cny_mid')) and pd.notna(previous.get('usd_cny_mid')):
                        prev_val = previous['usd_cny_mid']
                        curr_val = current['usd_cny_mid']
                        if prev_val != 0:
                            res["usd_change"] = ((curr_val - prev_val) / prev_val) * 100
                    # HKD/CNY 涨跌幅
                    if 'hkd_cny_mid' in current and pd.notna(current.get('hkd_cny_mid')) and pd.notna(previous.get('hkd_cny_mid')):
                        prev_val = previous['hkd_cny_mid']
                        curr_val = current['hkd_cny_mid']
                        if prev_val != 0:
                            res["hkd_change"] = ((curr_val - prev_val) / prev_val) * 100
                    # JPY/CNY 涨跌幅
                    if 'jpy_cny_mid' in current and pd.notna(current.get('jpy_cny_mid')) and pd.notna(previous.get('jpy_cny_mid')):
                        prev_val = previous['jpy_cny_mid']
                        curr_val = current['jpy_cny_mid']
                        if prev_val != 0:
                            res["jpy_change"] = ((curr_val - prev_val) / prev_val) * 100
            count_df = pd.read_sql_query("SELECT count(*) as count FROM unified_fund_list", conn)
            res["stats"]["fund_count"] = int(count_df.iloc[0]['count']) if not count_df.empty else 0
        except BaseException as e:
            silent_failures.note('services.fund.history_and_meta.get_market_overview', e)
        finally: conn.close()
        return res

    def get_fund_intraday(self, fund_code: str, date: str = None, days: int = 1) -> List[Dict[str, Any]]:
        """获取基金分时数据（支持多日）
        - date: 基准日期（默认今天），days: 向前回溯**交易日个数**
        - 🔴 [2026-11-29 东哥定] 这里说的 5/10/20 日全部是**交易日**，不是自然日。
          原实现用 `pd.Timedelta(days=days-1)` 算自然日起点，导致"20日"只回溯约 14 个交易日，
          与套利雷达 `_stats` 的「最近 N 个有数据日期」口径不一致。现改为按库里实际有数据的
          日期倒序取 N 个；缺采样日直接不出现在结果里（前端显示空白），不再把空档算进窗口。
        - 返回按时间排序的多日数据，X轴使用连续时间戳
        - 包含 open_premium/close_premium（真实盘口计算）
        """
        days = max(1, min(int(days or 1), 120))
        anchor = date or '9999-12-31'  # 不传日期=取库里最新的 N 个交易日
        conn = self.db._get_conn()
        try:
            dates = [r[0] for r in conn.execute(
                """SELECT DISTINCT date FROM fund_intraday_quotes
                   WHERE fund_code = ? AND date <= ? ORDER BY date DESC LIMIT ?""",
                (fund_code, anchor, days)).fetchall()]
            if not dates:
                return []
            placeholders = ','.join('?' for _ in dates)
            # [2026-11-29] off_val=商品官方估值线（161226/159985 由 ARM 采样落库），普通基金恒 NULL
            query = f"""SELECT date, time, price, rt_val, premium, open_premium, close_premium,
                               lof_bid1, lof_ask1, etf_bid1, etf_ask1, off_val
                        FROM fund_intraday_quotes
                        WHERE fund_code = ? AND date IN ({placeholders})
                        ORDER BY date ASC, time ASC"""
            df = pd.read_sql(query, conn, params=[fund_code, *dates])
            if df.empty:
                return []
            # 转换为时间戳X轴格式：MM-DD HH:MM
            df['display_time'] = df['date'] + ' ' + df['time']
            # [AI-2026-10-07] 清洗非有限浮点：DB 里盘口列(open_premium/lof_bid1/etf_bid1 等)
            #   为 NULL 时 pandas 读出 NaN，直接返回会让 Starlette 的
            #   json.dumps(allow_nan=False) 抛 "Out of range float values are not JSON compliant"
            #   → 该端点对所有基金 500。此处 NULL/NaN → None（前端显示为空档），从前端曲线恢复。
            import math as _math
            records = df[['display_time', 'price', 'rt_val', 'premium', 'open_premium', 'close_premium',
                          'lof_bid1', 'lof_ask1', 'etf_bid1', 'etf_ask1', 'off_val']].to_dict(orient='records')
            return [
                {k: (None if isinstance(v, float) and not _math.isfinite(v) else v) for k, v in row.items()}
                for row in records
            ]
        finally: conn.close()

    def get_fund_basket(self, fund_code: str) -> List[Dict[str, Any]]:
        conn = self.db._get_conn()
        try:
            query = "SELECT underlying_symbol, weight, date FROM fund_basket_weights WHERE fund_code = ? AND date = (SELECT MAX(date) FROM fund_basket_weights WHERE fund_code = ?)"
            return pd.read_sql_query(query, conn, params=(fund_code, fund_code)).to_dict(orient='records')
        finally: conn.close()

    @staticmethod
    def _fund_dividend_compensation(conn, symbols, base_date: str):
        """[2026-12-22 东哥拍板] woody 估值法成分 ETF 除息补偿（162411/XOP 等单 ETF 基金）。

        只在「基准日 < 除息日 <= 今天」时生效：除息日当天（或官方净值滞后导致基准日仍停在
        除息前）实时价已除息、T-1 收盘仍含息，必须在计算层把实时价加回 D：
            盘中涨跌 = (实时成交价 + D) ÷ T-1收盘 − 1
        真实价 usa_etf_daily_prices.price / netvalue 一个字节不改；
        基准日滚到除息日当天或之后自动停止补偿。返回 (active, recent)。
        """
        syms = sorted({str(s or '').lstrip('^') for s in (symbols or []) if s})
        if not syms:
            return [], []
        in_clause = ",".join("?" for _ in syms)
        rows = conn.execute(
            f"SELECT symbol, ex_date, amount, currency, source FROM etf_dividends "
            f"WHERE symbol IN ({in_clause}) AND ex_date >= ? "
            f"ORDER BY ex_date DESC",
            (*syms, (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d"))
        ).fetchall()
        today = datetime.now().strftime("%Y-%m-%d")
        active, recent = [], []
        for sym, ex, amt, ccy, src in rows:
            item = {"symbol": sym, "ex_date": ex, "amount": float(amt),
                    "currency": ccy or "USD", "source": src,
                    "method": "add_to_rt"}
            recent.append(item)
            if base_date and base_date < ex <= today:
                active.append(item)
        return active, recent

    def get_valuation_meta(self, code: str) -> dict:
        """
        估值元数据（深度分析页用）
        从 main.py 路由内联逻辑迁移至 Service 层
        """
        # [AI-2026-07-16] 5秒缓存，避免首次冷启动超时
        cached = _valuation_meta_cache.get(code)
        if cached is not None:
            return cached
        import traceback
        conn = self.db._get_conn()
        try:
            cursor = conn.cursor()
            cursor.execute(
                # [AI-2026-10-11 修] 补 category 列：原 SELECT 仅 3 列，而下方 fund_cfg 取 f_row[3] 当 category，
                #   列不存在 → 三元恒走 else ''，导致 valuation_meta.fund_config.category 永远空串；
                #   前端「估值算法」按品类分支（东哥要求）在「实时估值页」场景拿不到品类。
                "SELECT fund_name, related_index, pos_ratio, category FROM unified_fund_list WHERE fund_code=?",
                (code,)
            )
            f_row = cursor.fetchone()
            if not f_row:
                return {"status": "error", "message": f"Fund {code} not found in database"}

            # [AI-2026-07-20] trade_future 优先从 YAML 读取（NK/MNQ/MES/MGC 等），
            # 名字推断仅作补充（原油→CL / 金→GC / 白银→AG0）。
            # 修复：QDII日本/纳指等原硬编码推断全落到空串，导致纯期货/期货校准功能失效。
            trade_future = _trade_future_of(code)  # [2026-11-26] DB 权威，YAML 兜底
            if not trade_future:
                if "原油" in str(f_row[0]) or "USO" in str(f_row[1]):
                    trade_future = "CL"
                elif "金" in str(f_row[0]) or "GLD" in str(f_row[1]):
                    trade_future = "GC"
                elif "白银" in str(f_row[0]):
                    trade_future = "AG0"

            # [AI-2026-07-20] trade_etf 优先从 YAML 取（SPY/QQQ），避免用 related_index（.INX/.NDX）
            # [AI-2026-07-29] valuation_method 改从主 YAML(lof_config.yaml) 读取（单一真相源），
            # 空串经 resolve_method 按 category 补充；前端 isQDIIJapan 已改为读 category，不再依赖此值
            _yaml_fund_cfg = self.config_service.get_fund_config(code) or {} if self.config_service else {}
            _raw_method = _yaml_fund_cfg.get('valuation_method') or ''
            _method = _raw_method if _raw_method else resolve_method('', f_row[3] if len(f_row) > 3 else '')
            fund_cfg = {
                "code": code,
                "trade_etf": _trade_etf_of(code) or _normalize_empty_symbol(f_row[1]),  # [2026-11-26] DB 权威
                "position": float(f_row[2] or 0.95) * 100,
                "trade_future": trade_future,
                "valuation_method": _method,
                "category": f_row[3] if len(f_row) > 3 else ''
            }

            basket_df = pd.read_sql(
                "SELECT underlying_symbol as symbol, weight FROM fund_basket_weights "
                "WHERE fund_code=? AND date = (SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?)",
                conn, params=(code, code)
            )
            if not basket_df.empty:
                fund_cfg["valuation_portfolio"] = basket_df.to_dict('records')
            else:
                # [AI-2026-07-20] valuation_portfolio 优先从模块级 YAML dict 加载，再尝试 config_service
                try:
                    yaml_portfolio = _YAML_VALUATION_PORTFOLIO.get(code) or (self.config_service.get_fund_config(code).get('valuation_portfolio', None) if self.config_service else None)
                    if yaml_portfolio:
                        fund_cfg["valuation_portfolio"] = yaml_portfolio
                except Exception as e:
                    silent_failures.note('services.fund.history_and_meta.get_valuation_meta', e)

            # 获取底层的 calculator 基准数据
            calculator = self._get_calculator()
            base_data = calculator.get_base_data(code) if calculator else None

            # 动态推演 Hedge 值（如果数据库里为空）
            if base_data and (not base_data.get('hedge') or float(base_data.get('hedge', 0)) <= 0):
                try:
                    trade_etf = fund_cfg.get('trade_etf', '')
                    if trade_etf:
                        base_etf_price = base_data.get(trade_etf) or base_data.get(f"^{trade_etf}")
                        base_nav = base_data.get('nav')
                        base_pos = base_data.get('position')
                        if base_pos is None or float(base_pos) <= 0:
                            base_pos = float(fund_cfg.get('position', 95.0)) / 100.0
                        base_fx = base_data.get('exchange_rate')
                        if base_etf_price and base_nav and base_pos and base_fx:
                            calc_hedge = (float(base_etf_price) * float(base_fx)) / (float(base_nav) * float(base_pos))
                            base_data['hedge'] = calc_hedge
                except Exception as e:
                    logger.error(f"Failed to calculate missing hedge: {e}")

            # [AI-2026-07-23] 根据基金类别选择汇率字段
            meta_cat_df = pd.read_sql("SELECT category FROM unified_fund_list WHERE fund_code=?", conn, params=(code,))
            meta_category = str(meta_cat_df.iloc[0]['category']).strip() if not meta_cat_df.empty else ''
            # [AI-2026-10-07] 节假日中间价未公布：最新一行 mid 列为 NULL（行仍存在），
            #   float(None) 崩溃 → valuation_meta 整体 error → 实时估值计算器页面全空。
            #   修法与 _is_trading_day 节假日口径一致：取最近一个「有官方中间价」的交易日，
            #   用的是最近一次官方公布值（非造假兜底）；行不存在才落原默认值。
            if meta_category == 'QDII日本':
                fx_df = pd.read_sql("SELECT jpy_cny_mid FROM exchange_rate WHERE jpy_cny_mid IS NOT NULL ORDER BY date DESC LIMIT 1", conn)
                latest_fx = float(fx_df.iloc[0]['jpy_cny_mid']) if not fx_df.empty else 4.16
            else:
                fx_df = pd.read_sql("SELECT usd_cny_mid FROM exchange_rate WHERE usd_cny_mid IS NOT NULL ORDER BY date DESC LIMIT 1", conn)
                latest_fx = float(fx_df.iloc[0]['usd_cny_mid']) if not fx_df.empty else 7.0

            # 获取最新实时行情 (用于标的 ETF 价格和期货价格)
            portfolio = fund_cfg.get('valuation_portfolio', [])
            etf_symbols = []
            for item in portfolio:
                sym = item.get('symbol', '').replace('^', '')
                for suffix in ['-EU', '-JP', '-HK']:
                    if sym.endswith(suffix):
                        sym = sym[:-len(suffix)]
                        break
                etf_symbols.append(sym)

            # [V10.8] basket为空时用 trade_etf 备用源获取行情（如162411→XOP）
            if not etf_symbols:
                trade_etf = fund_cfg.get('trade_etf', '')
                if trade_etf and trade_etf != '-':
                    # [V10.9] 跳过指数类符号（HSI/HSTECH/399300等），指数无可用的实时行情
                    from arbcore.config.source_routing import get_symbol_source
                    # [AI-2026-08-05] HSCHK25 等未声明数据源的符号抛 KeyError → 跳过（非兜底）
                    try:
                        _sym_src = get_symbol_source(trade_etf)
                    except KeyError:
                        _sym_src = None
                    if _sym_src in ('SINA', None):
                        pass  # 指数/无数据源符号不加入实时行情查询
                    else:
                        etf_symbols.append(trade_etf)
            # [V10.9] 加入基金自身行情（供 Lazy 保守/内卷模式使用 lof_bid/lof_ask）
            if code not in etf_symbols:
                etf_symbols.append(code)

            # [AI-2026-07-16] 并行获取行情，避免顺序等待导致超时
            realtime_quotes = {}
            def _fetch_quote(sym):
                try:
                    q = self.market_data_service.get_realtime_quote(sym) if self.market_data_service else None
                    if q:
                        return sym, {
                            'price': q.get('price'),
                            # [AI-2026-08-17] realtime_quotes 透传：A股源 bid/ask 为5档list，估值路径统一取买一/卖一标量
                            'bid': _scalar_level(q.get('bid')),
                            'ask': _scalar_level(q.get('ask')),
                            'bid_size': q.get('bid_size', 0),
                            'ask_size': q.get('ask_size', 0),
                            'source': q.get('source', '')
                        }
                    return sym, None
                except Exception as e:
                    logger.error(f"Error getting quote for {sym}: {e}")
                    return sym, None
            with ThreadPoolExecutor(max_workers=min(len(etf_symbols) or 1, 5)) as pool:
                for sym, result in pool.map(_fetch_quote, etf_symbols):
                    realtime_quotes[sym] = result

            future_symbol = fund_cfg.get('trade_future', '')
            future_quote = None
            if future_symbol:
                # [AI-2026-07-02] AG0 沪银期货：优先从东财 SSE + 新浪获取实时数据
                # [AI-2026-10-11] M0 豆粕期货：新浪 nf_M0（东财无 DCE 通道）
                if future_symbol == 'AG0':
                    future_quote = _get_ag0_future_quote()
                elif future_symbol == 'M0':
                    future_quote = _get_m0_future_quote()
                else:
                    try:
                        q = self.market_data_service.get_realtime_quote(future_symbol) if self.market_data_service else None
                        if q:
                            future_quote = {
                                'price': q.get('price'),
                                'bid': q.get('bid'),  # None = 等待数据/非夜盘
                                'ask': q.get('ask'),
                                'source': q.get('source', '')
                            }
                        else:
                            future_quote = None
                    except Exception as e:
                        logger.error(f"Error getting future quote for {future_symbol}: {e}")
                        future_quote = None
                # [AI-2026-10-11 东哥要求] 附加期货「虚拟持仓」展示元数据（只加不改，不影响既有 price/settlement 语义）：
                #   name=中文名、session_open=是否交易时段、official_close=官方收盘价（供前端休市时用收盘口径显示，
                #   与主看板「实时成交价」一致，禁止拿陈旧盘中快照冒充）。仅 AG0/M0（自有可控数据源）注入。
                if future_quote is not None and future_symbol in ('AG0', 'M0'):
                    future_quote['name'] = _FUTURES_DISPLAY_NAMES.get(future_symbol, '')
                    try:
                        future_quote['session_open'] = _futures_session_open(future_symbol)
                        _ftoday = datetime.now().strftime('%Y-%m-%d')
                        # 官方收盘价（休市时前端「实时价」列用）+ 当日结算价（「当日VWAP」列休市口径用）
                        future_quote['official_close'] = _get_futures_official_price(conn, future_symbol, _ftoday, 'close_price')
                        future_quote['official_settle'] = _get_futures_official_price(conn, future_symbol, _ftoday, 'settle_price')
                    except Exception as _ef:
                        logger.debug(f"[{code}] 期货展示元数据注入失败: {_ef}")

            # 获取 T-1 基准估值日数据
            t1_data = {}
            div_active, div_recent = [], []
            try:
                cursor = conn.cursor()
                # [AI-2026-10-15 东哥定调 · 清账] 净值只认官方净值 h.nav，去掉 COALESCE(h.nav, f.nav)；
                #   并摘掉随之失效的 fund_daily_factors LEFT JOIN（该 COALESCE 是它在此查询里的唯一用途，
                #   且 (date,fund_code) 是主键 ⇒ 不参与行过滤、删除不改变结果行）。
                #   与 get_fund_history 同口径（其注释原文：「净值只取官方净值 h.nav，缺失即返回 NULL…
                #   绝不用 fund_daily_factors.nav 兜底（那是虚假的旧净值…曾导致 9-11 等 T+1 未公布日
                #   错误显示成前一交易日净值）」）。注：t1_data['nav'] 当前无人消费，本改动行为惰性。
                cursor.execute("""
                    SELECT h.date, h.nav, h.static_val,
                           r.usd_cny_mid, h.calibration, h.price
                    FROM unified_fund_history h
                    LEFT JOIN exchange_rate r ON h.date = r.date
                    WHERE h.fund_code = ?
                    ORDER BY h.date DESC LIMIT 1
                """, (code,))
                row = cursor.fetchone()
                if row:
                    t1_data = {
                        "date": row[0],
                        "nav": float(row[1]) if row[1] is not None else 0.0,
                        "static_val": float(row[2]) if row[2] is not None else 0.0,
                        "exchange_rate": float(row[3]) if row[3] is not None else 0.0,
                        "calibration": float(row[4]) if row[4] is not None else 0.0,
                        "price": float(row[5]) if row[5] is not None else 0.0
                    }

                    # 如果没有独立校准值，查找全局期货校准值补充
                    if t1_data["calibration"] == 0.0 and future_symbol:
                        base_fsym = future_symbol
                        if 'MGC' in future_symbol or 'GC' in future_symbol:
                            base_fsym = 'GC'
                        elif 'MCL' in future_symbol or 'CL' in future_symbol:
                            base_fsym = 'CL'
                        elif 'MNQ' in future_symbol or 'NQ' in future_symbol:
                            base_fsym = 'NQ'
                        elif 'MES' in future_symbol or 'ES' in future_symbol:
                            base_fsym = 'ES'

                        cursor.execute("""
                            SELECT calibration FROM futures_daily
                            WHERE symbol = ? AND calibration IS NOT NULL
                            ORDER BY date DESC LIMIT 1
                        """, (base_fsym,))
                        crow = cursor.fetchone()
                        if crow:
                            t1_data["calibration"] = float(crow[0])
                            if base_data:
                                base_data['calibration'] = float(crow[0])

                    # 获取该 T-1 日期对应的 ETF 收盘价
                    etf_prices = []
                    for item in portfolio:
                        symbol = item.get('symbol', '')
                        if not symbol:
                            continue
                        alt_symbol = symbol if symbol.startswith('^') else f"^{symbol}"
                        cursor.execute("""
                            SELECT COALESCE(NULLIF(netvalue, 0), price) as price
                            FROM usa_etf_daily_prices
                            WHERE symbol IN (?, ?) AND date = ?
                        """, (symbol, alt_symbol, row[0]))
                        p_row = cursor.fetchone()
                        p_val = float(p_row[0]) if p_row and p_row[0] is not None else 0.0
                        # [AI-2026-07-16] 精确日期未取到，往前找最近一日
                        if p_val <= 0:
                            cursor.execute("""
                                SELECT COALESCE(NULLIF(netvalue, 0), price) as price
                                FROM usa_etf_daily_prices
                                WHERE symbol IN (?, ?) AND date <= ? AND price > 0
                                ORDER BY date DESC LIMIT 1
                            """, (symbol, alt_symbol, row[0]))
                            fb_row = cursor.fetchone()
                            if fb_row:
                                p_val = float(fb_row[0])

                        display_symbol = symbol
                        for suffix in ['-EU', '-JP', '-HK']:
                            if display_symbol.endswith(suffix) and not display_symbol.startswith('^'):
                                display_symbol = f"^{display_symbol}"
                                break

                        base_price = 0
                        if base_data:
                            base_price = float(base_data.get(display_symbol, base_data.get(symbol, 0)))

                        pct_change = 0
                        if base_price > 0:
                            pct_change = (p_val / base_price - 1) * 100

                        etf_prices.append({
                            "symbol": display_symbol,
                            "price": p_val,
                            "pct_change": pct_change
                        })
                    t1_data["etfs_info"] = etf_prices
                    # [2026-12-22] 除息补偿：仅当基准日 < 除息日 <= 今天（如 12-21 的 XOP）
                    div_active, div_recent = self._fund_dividend_compensation(
                        cursor, [it.get('symbol') for it in portfolio], t1_data.get('date'))

                    # 如果 T-1 的静态估值为 0，则利用 T-2 的基准数据和 T-1 的 ETF 收盘价进行动态推演
                    if t1_data["static_val"] <= 0 and base_data and calculator:
                        try:
                            t1_etfs = {info["symbol"].lstrip('^'): info["price"] for info in etf_prices}
                            for info in etf_prices:
                                t1_etfs[info["symbol"]] = info["price"]

                            t1_fx = t1_data["exchange_rate"] if t1_data["exchange_rate"] > 0 else base_data.get("exchange_rate", 7.0)

                            calc_res = calculator.calculate(fund_cfg, t1_fx, t1_etfs)
                            if calc_res and calc_res.get('rt_val'):
                                t1_data["static_val"] = float(calc_res['rt_val'])
                        except Exception as e:
                            logger.error(f"Failed to dynamically calculate T-1 static_val: {e}")
            except Exception as e:
                logger.warning(f"获取 T-1 估值日数据失败: {e}")

            # 格式化 base_data 以免 JSON 序列化失败
            formatted_base_data = {}
            if base_data:
                import numpy as np
                for k, v in base_data.items():
                    # [AI-2026-08-17] 防御: base_data 偶发含 numpy array / pandas Series
                    # (如 164824 某些字段)，pd.isna(array) 会返回布尔数组，直接 if 判断即抛
                    # "truth value of an array is ambiguous"。先降维为标量或 list 再格式化，
                    # 避免整个 valuation_meta 崩溃导致该基金盘口全显示"等待行情"。
                    # [AI-2026-08-17] 普通 list/tuple（如 _basket 篮子权威注入）直接保留，
                    # 不进 pd.isna 判真值（这正是 164824 报错根因：`pd.isna(list)` 返回数组）；
                    # list 本身 JSON 可序列化，原样传给前端即可。
                    if isinstance(v, (list, tuple)):
                        formatted_base_data[k] = list(v)
                        continue
                    if isinstance(v, (np.ndarray, pd.Series)):
                        try:
                            if getattr(v, 'size', 0) == 1:
                                v = v.item()
                            else:
                                formatted_base_data[k] = [
                                    None if pd.isna(x) else (float(x) if isinstance(x, (np.integer, np.floating, float, int)) else str(x))
                                    for x in v
                                ]
                                continue
                        except Exception:
                            v = str(v)
                    if pd.isna(v):
                        formatted_base_data[k] = None
                    elif isinstance(v, (np.integer, int)):
                        formatted_base_data[k] = int(v)
                    elif isinstance(v, (np.floating, float)):
                        formatted_base_data[k] = float(v)
                    else:
                        formatted_base_data[k] = str(v)

            # [AI-2026-07-23] QDII日本基金：添加 NK 结算价（用于纯期货估值）
            # 注意：bd.calibration 是对冲值（~137081），不是 NK 结算价！
            if meta_category == 'QDII日本':
                try:
                    nk_settle_row = conn.execute(
                        "SELECT settle_price FROM futures_daily WHERE symbol='NK' AND settle_price > 0 ORDER BY date DESC LIMIT 1"
                    ).fetchone()
                    if nk_settle_row:
                        formatted_base_data['nk_settle_price'] = float(nk_settle_row[0])
                except Exception as e:
                    silent_failures.note('services.fund.history_and_meta.get_valuation_meta', e)

            # [债券ETF] —— [AI-2026-10-11] 已随 bond_etf_valuation 一并移除（迁 ETFarb）。
            #   ⚠️ 本行必须保留：下方 result 字典用 `**bond_extra` 展开它。
            #      （删块时曾漏掉本行 ⇒ NameError: bond_extra，导致基金详情整页 500，2026-10-11 已修）
            bond_extra = {}
            
            # [AI-2026-10-07] 持仓中文名（纯展示；抓取失败为 {}，前端只显示代码）
            _hold_syms = [(it.get('symbol') or '') for it in (fund_cfg.get('valuation_portfolio') or fund_cfg.get('hedging_portfolio') or [])]
            _fetch_holding_names(_hold_syms)
            _holding_names = {s: _HOLDING_NAME_CACHE[s] for s in _hold_syms if s in _HOLDING_NAME_CACHE}

            result = {
                "status": "ok",
                # [AI-2026-11-14 东哥需求] 补 fund_name：Smart 下单页标题要显示「嘉实标普石油」，
                #   与主看板「名称」列一致。原来接口不返回名字，前端只能 fallback 用代码，
                #   标题就变成 "159518 (159518)" 两遍。
                #   f_row[0] 即 3462 处 SELECT 出的 fund_name，此前查出但未使用。
                "fund_name": str(f_row[0] or '').strip(),
                "fund_config": fund_cfg,
                "base_data": formatted_base_data,
                "t1_data": t1_data,
                "latest_exchange_rate": latest_fx,
                "realtime_quotes": realtime_quotes,
                "future_quote": future_quote,
                "holding_names": _holding_names,
                "dividend_compensation": div_active,
                "recent_dividends": div_recent,
                **bond_extra
            }
            _valuation_meta_cache.set(code, result)
            return result
        except Exception as e:
            logger.error(f"Error getting valuation meta for {code}: {e}")
            logger.error(traceback.format_exc())
            return {"status": "error", "message": str(e)}
        finally:
            conn.close()

    def get_my_watchlist(self) -> List[str]:
        """
        [V6.0] 获取"我的自选"基金列表
        优先从fund_watchlist表读取，如果为空则返回所有基金（兼容旧版本）

        注意：用户的自选基金主要存在于浏览器 localStorage，由前端通过 URL 参数传入后端。
        本函数供后台 snapshot 服务使用（backup 路径），fund_watchlist 表为空属于正常情况。
        """
        conn = self.db._get_conn()
        try:
            # 查询自选基金表
            cursor = conn.execute("SELECT fund_code FROM fund_watchlist ORDER BY fund_code")
            watchlist = [row[0] for row in cursor.fetchall()]
            
            # 如果自选表为空，返回所有基金（兼容旧版本，全部采样）
            # [V10.3] 降级为 DEBUG：fund_watchlist 表空是正常状态（用户自选在 localStorage），
            #          不应每3秒打 INFO 日志刷屏
            if not watchlist:
                logger.debug("[Snapshot] fund_watchlist 表为空，采样服务兼容模式：处理所有基金")
                all_funds_cursor = conn.execute("SELECT fund_code FROM unified_fund_list ORDER BY fund_code")
                watchlist = [row[0] for row in all_funds_cursor.fetchall()]
                return watchlist
            
            logger.debug(f"[Snapshot] 采样服务使用数据库自选列表: {len(watchlist)} 只基金")
            return watchlist
        # [AI-2026-07-25] 容错：fund_watchlist 表不存在（旧库/全新环境未建表）或查询异常时，
        #                  降级返回全部基金，杜绝其他用户运行时的 no such table 报错。
        except Exception as e:
            logger.warning(f"[Snapshot] fund_watchlist 查询失败({e})，降级采样所有基金")
            try:
                cur = conn.execute("SELECT fund_code FROM unified_fund_list ORDER BY fund_code")
                return [row[0] for row in cur.fetchall()]
            except Exception:
                return []
        finally:
            conn.close()

