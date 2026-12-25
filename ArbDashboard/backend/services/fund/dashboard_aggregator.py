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
from services.realtime_freeze import (
    apply_post_close_price_convergence,
    apply_post_close_valuation,
    apply_post_close_premium_from_official_close,
)
# [2026-12-15 东哥拍板] 15:00 看板快照：拍的是看板本身显示的 rt_val，非分钟采样表
from services.dashboard_1500_snapshot import capture_from_dashboard
from arbcore.utils.sina_throttle import throttle_sina_request as _throttle_sina_request

from services.fund.http_clients import (
    _SinaForceIPv4Adapter, _sina_session, _HOLDING_NAME_LOCK, _HOLDING_NAME_CACHE,
    _sanitize_json_floats, _scalar_level, _tencent_symbol_code, _fetch_holding_names,
    _EX_LABEL, _ZNB_EX, _rt_blank_reason, _fund_requires_futu, _normalize_empty_symbol,
    holiday_closed_exchanges,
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
    get_live_spot_fx, prime_spot_fx_from_snap,
)
from services.fund.futures_quotes import (
    _is_trading_day, _sina_field, _nk_quote_date, _quote_newer_than_base, set_nk_quote_snap,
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

# ── [2026-12-17 东哥拍板] 首轮 import 锁竞争修复（冷启动慢 9~18s 真凶）──
# 线程栈铁证 logs/watchdog_stall_20261217_091048.txt：两个估值线程同时首次 import
# eu_futures_store / sina_cache，抢 Python 全局 import 锁(_bootstrap:120 acquire)，
# 连坐 501018=9242ms、首屏填充 18s。这几个模块都是纯底层、无循环依赖、import 无网络IO，
# 在模块加载期(单线程)预热一次 ⇒ 估值循环内的 from...import 直接命中 sys.modules 缓存，
# 不再有首轮锁竞争。循环内原 import 语句保留（幂等命中缓存），符合「重构优先于删除」。
from arbcore.fetchers import eu_futures_store as _warm_eu_futures_store  # noqa: F401
from arbcore.utils import sina_cache as _warm_sina_cache                # noqa: F401
from arbcore.utils import market_calendar as _warm_market_calendar      # noqa: F401

logger = logging.getLogger('services.fund_service')

# [2026-12-17 东哥拍板] 程序1(Optarb, 127.0.0.1:5000 /api/futures) 实时接口自 2026-11-22
#   起主动暂停（见 docs/100_7），本机 5000 端口无监听。161226/159985 的「优先级2」每轮
#   仍 requests.get 撞 ConnectTimeout(1s)，静默计数刷屏、各拖慢 ~1s。这里用开关整体跳过
#   该死请求，直接走优先级1(东财SSE)/优先级3(新浪)兜底。将来若恢复程序1，改成 True 即可。
#   不放行且未删除代码：保留原逻辑供随时回退，符合「重构优先于删除」纪律。
OPTARB_FUTURES_ENDPOINT_ENABLED = False

# [2026-12-08 东哥拍板] 看板缓存 key 合并：全站唯一全量缓存，watchlist/category 仅本地过滤。
_DASH_ALL_CACHE_KEY = '__all__'


def _filter_dashboard_rows(rows: List[Dict[str, Any]], watchlist=None, category=None) -> List[Dict[str, Any]]:
    """从全量看板结果按 watchlist/category 本地过滤；不触发任何重算。"""
    if not rows:
        return rows or []
    if watchlist:
        allowed = set(watchlist)
        return [r for r in rows if r.get('fund_code') in allowed]
    if category:
        return [r for r in rows if r.get('category') == category]
    return rows

class DashboardAggregatorMixin:
    def get_realtime_valuation_detail(self, code: str) -> Optional[Dict[str, Any]]:
        """获取单只基金实时估值明细（供 H5 详情页展示计算依据）。

        [AI-2026-08-03] 目前完整支持「篮子基金」（黄金原油/QDII欧美/白银/混合跨境）路径；
        其他类别返回基础信息 + 当前可得行情，rt_val 细节逐步补齐。
        返回字段：
          fund_code, fund_name, category, nav, nav_date,
          price, realtime_price, rt_val, rt_premium,
          position, fx_base, fx_current, hedge, base_date,
          components[symbol/weight/base_price/current_price/bid/ask/bid_size/ask_size/source],
          lof_quote{bid/ask/bid_size/ask_size/price/source}
        """
        code = str(code or '').strip()
        if not code:
            return None
        conn = self.db._get_conn()
        quantity = None  # [AI-2026-08-05] 聚合层对冲数量,默认 None;篮子分支经 analyze_realtime 赋值,供 H5 详情页
        try:
            # 1. 基金基本信息
            fund_df = pd.read_sql(
                "SELECT fund_code, fund_name, category, pos_ratio, related_index FROM unified_fund_list WHERE fund_code=?",
                conn, params=(code,)
            )
            if fund_df.empty:
                return None
            fund = fund_df.iloc[0].to_dict()
            category = str(fund.get('category') or '').strip()
            name = str(fund.get('fund_name') or '').strip()

            # 2. 最新净值(T-1)与历史收盘价（分别取最近有值记录，避免当天 price 已更新但 nav 未公布时 nav 为空）
            nav_df = pd.read_sql(
                "SELECT date, nav FROM unified_fund_history WHERE fund_code=? AND nav IS NOT NULL AND nav > 0 ORDER BY date DESC LIMIT 1",
                conn, params=(code,)
            )
            nav = float(nav_df.iloc[0]['nav']) if not nav_df.empty else None
            nav_date = nav_df.iloc[0]['date'] if not nav_df.empty else None
            # [AI-2026-08-20] 优先取今天收盘价，盘后显示当天官方数据而非昨日收盘
            today_str = datetime.now().strftime('%Y-%m-%d')
            today_price_df = pd.read_sql(
                "SELECT price FROM unified_fund_history WHERE fund_code=? AND date=? AND price IS NOT NULL AND price > 0",
                conn, params=(code, today_str)
            )
            today_price = float(today_price_df.iloc[0]['price']) if not today_price_df.empty else None

            # 3. LOF 实时盘口（A股）
            lof_quote = None
            if self.market_data_service:
                try:
                    lof_quote = self.market_data_service.get_realtime_quote(code)
                except Exception as e:
                    logger.debug(f"[{code}] 获取LOF实时盘口失败: {e}")
            realtime_price = None
            if lof_quote and lof_quote.get('price', 0) > 0:
                realtime_price = float(lof_quote['price'])

            # 优先级：实时价 > 今天收盘价 > 最近收盘价
            if realtime_price:
                price = realtime_price
            elif today_price:
                price = today_price
            else:
                price_df = pd.read_sql(
                    "SELECT price FROM unified_fund_history WHERE fund_code=? AND price IS NOT NULL AND price > 0 ORDER BY date DESC LIMIT 1",
                    conn, params=(code,)
                )
                price = float(price_df.iloc[0]['price']) if not price_df.empty else None
            close_price = price  # 保持close_price变量用于后续逻辑

            # 4. 当前实时估值
            rt_val = None
            rt_premium = None

            # 5. 篮子基金：直接本地计算明细（避免并发 detail 请求反复重算主面板全量）
            components = []
            position = None
            fx_base = None
            fx_current = None
            hedge = None
            base_date = None
            basket_categories = {'黄金原油', 'QDII欧美', '白银', '混合跨境'}  # [AI-2026-08-17] QDII日本不走此篮子分支：详情页应复用主看板 NK 期货路径(get_unified_dashboard_data L1628)，而非 NKY ETF 篮子(usa_etf_daily_prices 无 NKY 数据)
            if category in basket_categories:
                yaml_trade_etf = _trade_etf_of(code)  # [2026-11-26] DB 权威，YAML 兜底
                resolved_trade_etf = yaml_trade_etf or _normalize_empty_symbol(fund.get('related_index', ''))
                fund_cfg = {
                    "code": code,
                    "trade_etf": resolved_trade_etf,
                    "holdings": {"equity_ratio": float(fund.get('pos_ratio') or 0.95) * 100},
                    "category": category,
                }
                # portfolio
                try:
                    basket_df = pd.read_sql(
                        "SELECT underlying_symbol as symbol, weight FROM fund_basket_weights "
                        "WHERE fund_code=? AND date = (SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?)",
                        conn, params=(code, code)
                    )
                    if not basket_df.empty:
                        fund_cfg["valuation_portfolio"] = basket_df.to_dict('records')
                    else:
                        yaml_portfolio = _YAML_VALUATION_PORTFOLIO.get(code) or fund.get('valuation_portfolio') or fund.get('hedging_portfolio')
                        if yaml_portfolio:
                            fund_cfg["valuation_portfolio"] = yaml_portfolio
                except Exception as e:
                    logger.debug(f"[{code}] 读取 basket weights 失败: {e}")

                if fund_cfg.get('valuation_portfolio'):
                    # 当前汇率
                    current_fx = None
                    try:
                        _ensure_daily_snapshot(conn)
                        if code in EUR_FUND_CODES:
                            current_fx = _daily_snapshot.get('eur_cny_mid')
                        elif category == 'QDII日本':
                            current_fx = _daily_snapshot.get('jpy_cny_mid')
                        else:
                            current_fx = _daily_snapshot.get('usd_cny_mid')
                        if code in _FUNDS_WITH_SPOT_RATE:
                            spot_col = 'eur_cny_spot' if code in EUR_FUND_CODES else 'usd_cny_spot'
                            spot_fx = get_live_spot_fx(spot_col) or 0
                            if spot_fx > 0:
                                current_fx = spot_fx
                    except Exception as e:
                        logger.debug(f"[{code}] 取快照汇率失败: {e}")

                    # 当前 ETF 完整盘口
                    current_quotes = {}
                    if self.market_data_service and current_fx and current_fx > 0:
                        portfolio = fund_cfg['valuation_portfolio']
                        required_bases = set()
                        for item in portfolio:
                            raw_sym = item.get('symbol', '')
                            sym_base = raw_sym.replace('^', '')
                            for suffix in ['-EU', '-JP', '-HK']:
                                if sym_base.endswith(suffix):
                                    sym_base = sym_base[:-len(suffix)]
                                    break
                            required_bases.add(sym_base)
                        for sym_base in required_bases:
                            try:
                                q = self.market_data_service.get_realtime_quote(sym_base)
                                # [2026-12-09 东哥定·残档 fail-closed] 残档标的（报价污染）
                                #   必须**放进来**，交给 calculate_detail 的残档闸整只基金拒算。
                                #   若在这里就按"没价"丢掉，calculate_detail 根本看不见它，
                                #   assemble_dynamic_components 会把缺失的实时价退化成 T-1 基准价，
                                #   算出一个"冻结但看着合理"的假折溢价率——比没有数字危险得多。
                                #   另外 q.get('bid') 现在是 None（不是 0），必须先 or 0 再比较，
                                #   否则 `None > 0` 在 Python3 会抛 TypeError。
                                if q and (q.get('stale')
                                          or (q.get('bid') or 0) > 0
                                          or (q.get('price') or 0) > 0):
                                    current_quotes[sym_base] = q
                            except Exception as e:
                                logger.debug(f"[{code}] 取 {sym_base} 行情失败: {e}")

                    calculator = self._get_calculator()
                    # [AI-2026-08-04] 允许 current_quotes 为空（盘后美股无行情），
                    # 此时仍从基准数据返回仓位/汇率基准/hedge/components 等展示字段，
                    # 不伪造实时价；rt_val/rt_premium 仅在有实时行情时才用 detail 重算。
                    if calculator and current_fx and current_fx > 0:
                        try:
                            fund_cfg['current_price'] = price or 0
                            detail = calculator.calculate_detail(fund_cfg, current_fx, current_quotes)
                            if detail:
                                if current_quotes:
                                    rt_val = detail['rt_val']
                                    rt_premium = detail.get('premium')
                                components = detail.get('components', [])
                                position = detail.get('position')
                                fx_base = detail.get('fx_base')
                                fx_current = detail.get('fx_current')
                                hedge = detail.get('hedge')
                                base_date = detail.get('base_date')
                                # [AI-2026-08-03] 显示用 hedge 直取 fund_daily_factors（woody 推导的近恒定 H）：
                                # 仅详情页展示，不参与估值（估值仍走矩阵公式，避免陈旧 H 污染魔法公式）。
                                # 仅单 ETF（portfolio 单组件）补；多篮子无单一 H，保持 None 显示 '--'。
                                if hedge is None and len(fund_cfg.get('valuation_portfolio') or []) == 1:
                                    try:
                                        _hw = pd.read_sql(
                                            "SELECT hedge FROM fund_daily_factors "
                                            "WHERE fund_code=? AND hedge IS NOT NULL AND hedge>0 "
                                            "ORDER BY date DESC LIMIT 1",
                                            conn, params=(code,))
                                        if not _hw.empty:
                                            hedge = float(_hw.iloc[0]['hedge'])
                                    except Exception as _e:
                                        logger.debug(f"[{code}] 回填显示 hedge 失败: {_e}")
                        except Exception as e:
                            logger.warning(f"[{code}] calculate_detail 失败: {e}")
            # [AI-2026-08-05] 生产接入：聚合层算权威对冲数量(每10万份)，替代 H5 前端手算，
            # 保证前后端单一算法源(消除 preview.html 559-595 分叉)。仅篮子/单ETF类有值，其余 None。
            try:
                from arbcore.analysis import analyze_realtime as _ar_rt
                _ar_etfs = {s: (q.get('price') or q.get('bid') or 0) for s, q in (current_quotes or {}).items()}
                _ar_res = _ar_rt(code, lof_qty=100000, current_price=(price or 0),
                                 current_fx=(current_fx or 0), current_etfs=_ar_etfs)
                quantity = _ar_res.get('quantity') if _ar_res else None
            except Exception as _qe:
                logger.debug(f"[{code}] 聚合层对冲数量计算失败: {_qe}")
                quantity = None
            else:
                # 非篮子基金：复用主面板已算好的 rt_val / rt_premium
                try:
                    dashboard_data = self.get_unified_dashboard_data(watchlist=[code])
                    if dashboard_data:
                        row = dashboard_data[0]
                        rt_val = row.get('rt_val')
                        rt_premium = row.get('rt_premium')
                        if row.get('realtime_price'):
                            realtime_price = float(row['realtime_price'])
                            price = realtime_price
                except Exception as e:
                    logger.debug(f"[{code}] 取主面板实时估值失败: {e}")

            # [AI-2026-08-17] NaN/Inf 安全清洗：防 FastAPI 序列化崩溃(164906 KWEB netvalue 缺失 → base_price=NaN → HTTP 500)
            return _sanitize_json_floats({
                'fund_code': code,
                'fund_name': name,
                'category': category,
                'nav': nav,
                'nav_date': nav_date,
                'price': price,
                'realtime_price': realtime_price,
                'close_price': close_price,
                'rt_val': rt_val,
                'rt_premium': rt_premium,
                'position': position,
                'fx_base': fx_base,
                'fx_current': fx_current,
                'hedge': hedge,
                'base_date': base_date,
                'components': components,
                'quantity': quantity,  # [AI-2026-08-05] 聚合层权威对冲数量(每10万份),H5 替代前端手算
                'lof_quote': {
                    'bid': lof_quote.get('bid') if lof_quote else None,
                    'ask': lof_quote.get('ask') if lof_quote else None,
                    'bid_size': lof_quote.get('bid_size') if lof_quote else None,
                    'ask_size': lof_quote.get('ask_size') if lof_quote else None,
                    'price': lof_quote.get('price') if lof_quote else None,
                    'source': lof_quote.get('source') if lof_quote else None,
                } if lof_quote else None,
            })
        except Exception as e:
            logger.error(f"[{code}] get_realtime_valuation_detail 异常: {e}")
            return None
        finally:
            conn.close()

    def get_rt_premium_snapshot(self, code: str) -> Dict[str, Any]:
        """[2026-12-06 东哥拍板] 8000 详情页「实时折价曲线」单帧快照（前端 15s 轮询拼曲线）。

        口径 = 100_4 §3.1 表2 砸单两行：
          open_premium  = LOF卖一 / Safe − 1   （砸单开仓：吃卖一立刻买）
          close_premium = LOF买一 / Peg − 1    （砸单平仓：打买一立刻卖）
        Safe = 主看板 rt_val 同源估值（对冲腿 ETF 全部取买一 = 对我不利价）；
        Peg  = 同一公式对冲腿全部取卖一。
        复用 DynamicValuationCalculator（篮子/魔法内部自动路由），取价/汇率口径与
        get_unified_dashboard_data 逐项镜像 —— 两边改动必须同步，否则曲线与主看板漂移。
        期货驱动基金（白银/QDII日本 NK 等）无 ETF 双档盘口 ⇒ safe/peg=None（宁缺毋假）。
        """
        out = {
            'time': datetime.now().strftime('%H:%M:%S'),
            'fund_code': code,
            'lof_price': None, 'lof_bid1': None, 'lof_ask1': None,
            'safe': None, 'peg': None,
            'open_premium': None, 'close_premium': None,
            # [2026-12-07 东哥拍板] 商品基金专用：参考溢价/官方溢价（主看板同源），供详情页折价曲线画三线。
            'ref_premium': None, 'off_premium': None,
        }
        if not self.market_data_service:
            return out

        # ── 1. LOF 盘口（与主看板同源：realtime manager，A股5档list→标量） ──
        try:
            q = self.market_data_service.get_realtime_quote(code)
        except Exception:
            q = None
        if q:
            try:
                if q.get('price') and float(q['price']) > 0:
                    out['lof_price'] = float(q['price'])
                _b = _scalar_level(q.get('bid'))
                _a = _scalar_level(q.get('ask'))
                if _b and float(_b) > 0:
                    out['lof_bid1'] = float(_b)
                if _a and float(_a) > 0:
                    out['lof_ask1'] = float(_a)
            except (TypeError, ValueError) as e:
                silent_failures.note('services.fund.dashboard_aggregator.get_rt_premium_snapshot', e)

        conn = self.db._get_conn()
        try:
            # 非交易日无实时行情（get_realtime_quote 亦被日历挡），直接空帧
            if not _is_trading_day(conn):
                return out
            _ensure_daily_snapshot(conn)
            fund_df = pd.read_sql(
                "SELECT * FROM unified_fund_list WHERE fund_code=?", conn, params=(code,))
            if fund_df.empty:
                return out
            fund = fund_df.iloc[0]
            category = str(fund.get('category') or '')

            # [2026-12-07 东哥拍板] 商品基金（161226 白银 / 159985 豆粕）折价曲线改画
            #   「参考溢价 / 官方溢价」两条线（主看板同源），不再用 Safe/Peg 砸单口径——
            #   商品跟踪国内期货(AG0/M0)、无美股 ETF 双档盘口，Safe/Peg 恒为 None。
            #   按 fund_code 精确匹配，避免误伤其它 category=商品 的基金。
            #   直接复用 get_unified_dashboard_data(watchlist=[code]) 的结果行，杜绝口径漂移。
            if code in ('161226', '159985'):
                try:
                    _dash_rows = self.get_unified_dashboard_data(watchlist=[code])
                    if _dash_rows:
                        _r = _dash_rows[0]
                        out['lof_price'] = out['lof_price'] or _r.get('realtime_price') or _r.get('price')
                        out['ref_premium'] = _r.get('rt_premium')       # 参考溢价（LOF卖一/参考估值−1）
                        out['off_premium'] = _r.get('static_premium')   # 官方溢价（官方收盘/官方估值−1）
                except Exception as e:
                    silent_failures.note('services.fund.dashboard_aggregator.get_rt_premium_snapshot.commodity', e)
                return out

            # [2026-12-07 东哥拍板] QDII日本 5 只：详情页曲线与商品统一走 15s 现算。
            #   日本期货(NK/TOPIX)流动性好、不区分开/平仓 ⇒ 只画**一条实时溢价**（= 主看板 rt_premium，
            #   分子 LOF卖一、分母 NK/TOPIX 期货成交价实时估值），装进 ref_premium 数据位（前端日本只读它）。
            #   复用主看板同源结果，杜绝口径漂移；盘后无实时估值时 rt_premium=None ⇒ 前端自动回退历史曲线。
            if code in ('513000', '513520', '159866', '513880', '513800'):
                try:
                    _dash_rows = self.get_unified_dashboard_data(watchlist=[code])
                    if _dash_rows:
                        _r = _dash_rows[0]
                        out['lof_price'] = out['lof_price'] or _r.get('realtime_price') or _r.get('price')
                        out['ref_premium'] = _r.get('rt_premium')       # 实时溢价（唯一线，期货成交价口径）
                except Exception as e:
                    silent_failures.note('services.fund.dashboard_aggregator.get_rt_premium_snapshot.japan', e)
                return out

            # 其它期货驱动基金（白银/商品类但未精确匹配）无 ETF 双档，Safe/Peg 留空
            if category in ('白银', '商品'):
                return out

            # ── 2. 汇率口径（与主看板逐项一致：在岸价基金禁中间价兜底） ──
            current_fx = _daily_snapshot.get('usd_cny_mid')
            if code in EUR_FUND_CODES:
                current_fx = _daily_snapshot.get('eur_cny_mid')
            if code in _FUNDS_WITH_SPOT_RATE:
                _spot_col = 'eur_cny_spot' if code in EUR_FUND_CODES else 'usd_cny_spot'
                _spot = get_live_spot_fx(_spot_col) or 0
                current_fx = _spot if _spot > 0 else 0
            if not current_fx or current_fx <= 0:
                return out

            # ── 3. 对冲腿组件：篮子优先，无篮子退 trade_etf（与主看板路由一致） ──
            basket_df = pd.read_sql(
                "SELECT underlying_symbol as symbol, weight FROM fund_basket_weights "
                "WHERE fund_code=? AND date=(SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?)",
                conn, params=(code, code))
            if not basket_df.empty:
                portfolio = basket_df.to_dict('records')
            else:
                trade_etf = _trade_etf_of(code)
                if not trade_etf:
                    return out
                portfolio = [{'symbol': trade_etf, 'weight': 1.0}]

            etfs_bid: Dict[str, float] = {}
            etfs_ask: Dict[str, float] = {}
            from arbcore.utils.market_calendar import symbol_to_exchange, is_trading_day as _cal_td
            _now = datetime.now()
            for item in portfolio:
                raw = str(item.get('symbol') or '')
                base = raw.replace('^', '')
                for suf in ('-EU', '-JP', '-HK'):
                    if base.endswith(suf):
                        base = base[:-len(suf)]
                        break
                ex = symbol_to_exchange(raw)
                if ex and not _cal_td(ex, _now.date()):
                    continue
                try:
                    cq = self.market_data_service.get_realtime_quote(base)
                except Exception:
                    cq = None
                if not cq:
                    continue
                _b = _scalar_level(cq.get('bid'))
                _a = _scalar_level(cq.get('ask'))
                _p = cq.get('price')
                try:
                    _bf = float(_b) if _b and float(_b) > 0 else 0.0
                    _af = float(_a) if _a and float(_a) > 0 else 0.0
                    _pf = float(_p) if _p and float(_p) > 0 else 0.0
                except (TypeError, ValueError):
                    continue
                # Safe：买一（缺失退成交价，与主看板一致）；Peg：卖一（缺失退买一/成交价）
                if _bf > 0:
                    etfs_bid[base] = _bf
                elif _pf > 0:
                    etfs_bid[base] = _pf
                if _af > 0:
                    etfs_ask[base] = _af
                elif _bf > 0:
                    etfs_ask[base] = _bf
                elif _pf > 0:
                    etfs_ask[base] = _pf
            if not etfs_bid or not etfs_ask:
                return out

            safe_v = peg_v = None
            calculator = self._get_calculator()
            if not basket_df.empty:
                fund_cfg = {"code": code, "valuation_portfolio": portfolio}
                res_b = calculator.calculate(fund_cfg, current_fx, etfs_bid)
                res_a = calculator.calculate(fund_cfg, current_fx, etfs_ask)
                safe_v = res_b.get('rt_val') if res_b else None
                peg_v = res_a.get('rt_val') if res_a else None
            else:
                # 魔法公式（单 trade_etf，与主看板 trade_etf 备用路径同式）
                bd = calculator.get_base_data(code)
                if bd:
                    nav = float(bd.get('nav', 0) or 0)
                    hedge = float(bd.get('hedge', 0) or 0)
                    pos = bd.get('position')
                    if pos is None or pd.isna(pos):
                        pos = float(fund.get('pos_ratio') or 0.95)
                    if nav > 0 and hedge > 0:
                        b0 = list(etfs_bid.values())[0]
                        a0 = list(etfs_ask.values())[0]
                        safe_v = nav * (1.0 - float(pos)) + (b0 * current_fx) / hedge
                        peg_v = nav * (1.0 - float(pos)) + (a0 * current_fx) / hedge

            if safe_v and float(safe_v) > 0:
                out['safe'] = round(float(safe_v), 4)
                if out['lof_ask1']:
                    out['open_premium'] = round((out['lof_ask1'] / out['safe'] - 1) * 100, 3)
            if peg_v and float(peg_v) > 0:
                out['peg'] = round(float(peg_v), 4)
                if out['lof_bid1']:
                    out['close_premium'] = round((out['lof_bid1'] / out['peg'] - 1) * 100, 3)
            return out
        finally:
            try:
                conn.close()
            except Exception as e:
                silent_failures.note('services.fund.dashboard_aggregator.get_rt_premium_snapshot', e)

    def get_history_curve(self, code: str) -> Dict[str, Any]:
        """
        [2026-12-07 东哥拍板] 商品基金（白银 161226 / 豆粕 159985）历史折价曲线回放。
        盘后/未开盘时实时曲线无数据，改用 fund_intraday_quotes 最近交易日的分钟快照回放，
        三条线口径与实时曲线完全一致：LOF价格 + 参考溢价(price/rt_val−1) + 官方溢价(price/off_val−1)。
        ⚠️ rt_val/off_val 已验证与主看板同源（参考估值=nav×今收/昨结、官方估值=nav×今结/昨结，
           12-04 实测 1.1541 / 1.2175 精确吻合），直接取用、不重算，杜绝口径漂移。
        [2026-12-07 晚 东哥拍板] QDII日本 5 只（513000/513520/159866/513880/513800）盘后回退：
          🔴 优先 ARM 分钟点（12-08 起才采）：fund_intraday_quotes 有分钟行 → mode='japan_minute'，
             画日内「LOF价 + 实时溢价(price/rt_val−1)」一条溢价线（同商品实时口径）；
             无分钟行（如 12-07 及以前）→ 回退日线 mode='japan'，unified_fund_history
             近 30 个有效交易日「LOF收盘价 + 同日溢价(price/nav−1)」。
        其它基金返回 ok=False（本回放只对商品 + 日本生效，其它分类一律不碰）。
        """
        out: Dict[str, Any] = {'ok': False, 'date': None, 'points': [], 'mode': None}
        _JAPAN = ('513000', '513520', '159866', '513880', '513800')
        conn = self.db._get_conn()
        try:
            # ── QDII日本：优先 ARM 分钟快照，无分钟则回退近30日日线 ──
            if code in _JAPAN:
                # (a) 优先：ARM 分钟点（12-08 起采；_sample_japan 落 rt_val>0、etf_bid/ask 盘口）
                _mrow = conn.execute(
                    "SELECT MAX(date) FROM fund_intraday_quotes "
                    "WHERE fund_code=? AND price>0 AND rt_val>0", (code,)).fetchone()
                _mdate = _mrow[0] if _mrow else None
                if _mdate:
                    _mrows = conn.execute(
                        "SELECT time, price, rt_val FROM fund_intraday_quotes "
                        "WHERE fund_code=? AND date=? AND price>0 AND rt_val>0 ORDER BY time ASC",
                        (code, _mdate)).fetchall()
                    _mpts = []
                    for r in _mrows:
                        try:
                            _mpts.append({
                                't': str(r[0])[:5],
                                'price': round(float(r[1]), 4),
                                'prem': round((float(r[1]) / float(r[2]) - 1) * 100, 3),
                            })
                        except (TypeError, ValueError, ZeroDivisionError):
                            continue
                    if _mpts:
                        out.update({'ok': True, 'mode': 'japan_minute', 'date': _mdate, 'points': _mpts})
                        return out
                # (b) 回退：近30日日线（同日溢价，盘后复盘）
                out['mode'] = 'japan'
                _rows = conn.execute(
                    "SELECT date, price, nav FROM unified_fund_history "
                    "WHERE fund_code=? AND price>0 AND nav>0 ORDER BY date DESC LIMIT 30",
                    (code,)).fetchall()
                _pts = []
                for r in reversed(_rows):  # 时间正序，曲线自左向右
                    _d, _p, _nav = r[0], r[1], r[2]
                    try:
                        _pts.append({
                            't': str(_d)[5:],  # MM-DD
                            'price': round(float(_p), 4),
                            'prem': round((float(_p) / float(_nav) - 1) * 100, 3),
                        })
                    except (TypeError, ValueError, ZeroDivisionError):
                        continue
                out['ok'] = bool(_pts)
                out['date'] = f"{_pts[0]['t']}~{_pts[-1]['t']}" if _pts else None
                out['points'] = _pts
                return out

            # ── 商品：分钟快照分支（原逻辑不动）──
            if code not in ('161226', '159985'):
                return out
            out['mode'] = 'commodity'
            _row = conn.execute(
                "SELECT MAX(date) FROM fund_intraday_quotes "
                "WHERE fund_code=? AND price>0 AND rt_val>0 AND off_val>0", (code,)).fetchone()
            if not _row or not _row[0]:
                return out
            _date = _row[0]
            _rows = conn.execute(
                "SELECT time, price, rt_val, off_val FROM fund_intraday_quotes "
                "WHERE fund_code=? AND date=? AND price>0 AND rt_val>0 AND off_val>0 ORDER BY time ASC",
                (code, _date)).fetchall()
            _pts = []
            for r in _rows:
                _t, _p, _rt, _off = r[0], r[1], r[2], r[3]
                try:
                    _pts.append({
                        't': str(_t)[:5],
                        'price': round(float(_p), 4),
                        'ref': round((float(_p) / float(_rt) - 1) * 100, 3),
                        'off': round((float(_p) / float(_off) - 1) * 100, 3),
                    })
                except (TypeError, ValueError, ZeroDivisionError):
                    continue
            out['ok'] = bool(_pts)
            out['date'] = _date
            out['points'] = _pts
            return out
        finally:
            try:
                conn.close()
            except Exception as e:
                silent_failures.note('services.fund.dashboard_aggregator.get_history_curve', e)

    # ── [2026-12-08 东哥拍板] 详情页两条曲线改读 ARM 分钟点（统一端点）──
    # 曲线专用节流：每只基金 60s 内最多按需同步一次当天 ARM 分钟，等效「用户点同步ARM按钮」，
    # 不碰后台定时红线（后台仍交易时段零 ARM 交互）；仅在打开曲线时由前端触发。
    _curve_sync_ts = {}
    _CURVE_SYNC_TTL = 60.0
    # [2026-12-18 东哥定] Nifty 50 现货指数（Yahoo ^NSEI，ARM 采集）当日增量同步，同 60s 节流。
    _nifty_sync_ts = 0.0
    # [2026-12-10 东哥定] N 日视图：按单基金补最近 N 个交易日缺失分钟点，5 分钟节流一次
    #（历史日不常变；与当天 60s 同步分开，避免多日切档反复 ssh）。
    _curve_history_sync_ts = {}
    _CURVE_HISTORY_SYNC_TTL = 300.0
    # [2026-12-10 修] 4 只日经225 ETF 自 12-08 起 ARM 已采分钟点（JAPAN_NK_CODES），
    #   12-08 曲线重构时白名单沿用旧 13 只漏加日本 ⇒ 513000 被误拦成「ARM未采集」。现补入。
    #   513800=TOPIX 不采（ARM 0 行），仍留在白名单外，显示「ARM未采集」属实。
    # [2026-12-12 东哥定] 补 7 只纳指/标普/生物科技基金，否则详情页曲线误判「ARM未采集」、本机无数据：
    #   513500/159612→SPY、513100/159513→QQQ（12-12 加采样）、161125→SPY、161130→QQQ、159502→XBI。
    #   161127(XBI跟踪LOF) 本就在内。XBI 是美股标的走富途订阅、不进本基金清单。
    _CURVE_ARM_FUNDS = ('162411', '164701', '161116', '160719', '513350', '159518', '161127',
                        '160723', '161129', '501018', '161226', '159985', '164824',
                        '513000', '513520', '159866', '513880',
                        '513500', '159612', '513100', '159513', '161125', '161130', '159502')
    _CURVE_JAPAN = ('513000', '513520', '159866', '513880', '513800')
    _CURVE_COMMODITY = ('161226', '159985')
    _CURVE_OIL = ('160723', '161129', '501018')  # [2026-12-10] 三原油期货线(CL卖一)第三轴用

    def get_minute_curve(self, fund_code: str, days: int = 1, curve: str = 'holding') -> Dict[str, Any]:
        """8000 基金详情弹窗 + 持仓穿透砸单曲线共用的 ARM 分钟点数据源。

        🔴 [2026-12-08 东哥拍板] curve 参数分口径：
          - curve='woody'（图1 基金详情弹窗）：对四只穿透基金（三原油+164824）读 sampler 额外落的
            woody_val/woody_open_premium/woody_close_premium（USO/INDA 口径）；其余基金 rt_val 本就是
            woody，读原列不变。
          - curve='holding'（图2 持仓穿透，默认）：四只穿透基金读原 HRV 列（CL 三档 / GIFT），
            与期持仓卡同源；其余基金同 woody（无差别）。
          —— 两图口径就此分开：图1=woody、图2=季报持仓。此前两图都读 HRV 是 AI 误改，已订正。

        返回 {ok, arm_missing, date, points:[{t, price, v1, v2}]}：
          - v1/v2 按基金类型 + curve 在后端组装（口径逻辑只此一处，前端只画）：
              * 商品 161226/159985：v1=参考溢价(price/rt_val−1)、v2=官方溢价(price/off_val−1)
              * 日本 5 只：[12-13 东哥定] v1=open_premium、v2=close_premium（砸单开/平双档，季报持仓口径，与原油/印度同款；原 v2=None 单线作废）
              * 黄金/QDII欧美：v1=open_premium、v2=close_premium（ETF safe/peg 双档）
              * 三原油+164824：图1 读 woody_* 列、图2 读原 open/close_premium（HRV：CL 三档/GIFT）
          - arm_missing=True：基金不在 ARM 采集白名单 → 前端显示「ARM未采集」空白，不造假。
          - 盘中当天数据陈旧时按需同步一次 ARM 分钟到本机（60s 节流，线程池外由同步 def 端点调用）。
        - days>1（N 日连续拼接，2026-12-10 东哥定）：按最近 N 个有数据交易日升序拼接成一条连续曲线，
          每点带 date 字段（前端横轴拼 MM-DD HH:MM）；多日先按单基金补缺失历史（5 分钟节流）。
          N 上限 120（按钮 1/5/10/20/全部，「全部」= 库里所有可用日），ARM 有多少天画多少天，缺采样日留空不占窗口。
        """
        # 图1 woody 口径只对这四只分流（它们的原列是 HRV）；其余基金两图同列。
        _woody_split = curve == 'woody' and fund_code in ('160723', '161129', '501018', '164824')
        out: Dict[str, Any] = {'ok': False, 'arm_missing': False, 'date': None, 'points': []}
        if fund_code not in self._CURVE_ARM_FUNDS:
            out['arm_missing'] = True
            return out

        # 盘中按需同步：本机当天分钟行 <10 或末条落后 >3 分钟才拉，60s 节流。
        # 复用手动同步函数（ssh 拉当天 ARM 分钟整批覆盖本地），与「同步ARM」按钮同源。
        try:
            now_mono = time.monotonic()
            if now_mono - self._curve_sync_ts.get(fund_code, 0) >= self._CURVE_SYNC_TTL:
                from services.intraday.arm_sync_service import (
                    sync_arm_intraday_to_local, _is_a_share_session,
                )
                today = datetime.now().strftime('%Y-%m-%d')
                conn0 = self.db._get_conn()
                try:
                    _row = conn0.execute(
                        "SELECT COUNT(*), MAX(time) FROM fund_intraday_quotes "
                        "WHERE fund_code=? AND date=?", (fund_code, today)).fetchone()
                finally:
                    conn0.close()
                _cnt, _last = (_row[0] if _row else 0), (_row[1] if _row else None)
                _need = _cnt < 10
                if _last and not _need:
                    try:
                        _hh, _mm = str(_last).split(':')[:2]
                        _lag = (datetime.now().hour * 60 + datetime.now().minute) - (int(_hh) * 60 + int(_mm))
                        _need = _lag > 3
                    except (ValueError, IndexError):
                        _need = False
                if _need:
                    self._curve_sync_ts[fund_code] = now_mono
                    try:
                        sync_arm_intraday_to_local([fund_code], date=today)
                    except Exception as _se:
                        silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve.sync', _se)
            # [2026-12-18 东哥定] 164824：顺带增量拉当日 Nifty 50 现货指数（ARM 采 → 本机，60s 节流）。
            #   前端与 GIFT 期货画同一右轴对照；失败/表不存在一律静默，不阻断曲线。
            if fund_code == '164824' and now_mono - self._nifty_sync_ts >= self._CURVE_SYNC_TTL:
                self._nifty_sync_ts = now_mono
                try:
                    from services.intraday.arm_sync_service import sync_nifty_index_today
                    sync_nifty_index_today(datetime.now().strftime('%Y-%m-%d'))
                except Exception as _ne:
                    silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve.nifty_sync', _ne)
        except Exception as _e:
            silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve.sync_guard', _e)

        days = max(1, min(int(days or 1), 120))   # [2026-12-10] 放开：ARM 有多少天画多少天（按钮「全部」传 120）
        _is_jp = fund_code in self._CURVE_JAPAN
        _is_cm = fund_code in self._CURVE_COMMODITY

        # 多日视图：按单基金补最近 N 个交易日缺失分钟点（5 分钟节流）。
        # 单日不变（当天点仍靠上面 60s 按需同步）；补数只补历史日，INSERT OR IGNORE 幂等。
        if days > 1:
            now_mono = time.monotonic()
            if now_mono - self._curve_history_sync_ts.get(fund_code, 0) >= self._CURVE_HISTORY_SYNC_TTL:
                self._curve_history_sync_ts[fund_code] = now_mono
                try:
                    from services.intraday.arm_sync_service import sync_fund_recent_days
                    sync_fund_recent_days(fund_code, days)
                except Exception as _he:
                    silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve.history_sync', _he)

        def _assemble_day(conn, _d):
            """单日点组装（口径逻辑只此一处，单日/多日共用）。返回当日的点列表。"""
            _rows = conn.execute(
                "SELECT time, price, rt_val, off_val, open_premium, close_premium, premium, "
                "lof_bid1, lof_ask1, woody_val, woody_open_premium, woody_close_premium, "
                "etf_bid1, etf_ask1 "
                "FROM fund_intraday_quotes "
                "WHERE fund_code=? AND date=? ORDER BY time ASC",
                (fund_code, _d)).fetchall()
            # [2026-12-09 东哥拍板] 164824 持仓穿透曲线加 Nifty 价格线（第三轴绝对价）：
            #   GIFT 快照落本机 gift_nifty_quotes（IB clientId=92 每5分钟一条），按分钟「前向匹配」
            #   （取 <= 该分钟的最近一条快照）贴到每个曲线点，前端加第三根 yAxis 画 26000 量级绝对价。
            #   表不存在 / 无当日数据 → 静默留空，不造假点，不影响 v1/v2 主口径。
            _gift_minutes, _gift_prices = [], []
            if fund_code == '164824':
                try:
                    for _gr in conn.execute(
                        "SELECT quote_ts_bj, price FROM gift_nifty_quotes "
                        "WHERE substr(quote_ts_bj,1,10)=? AND price IS NOT NULL AND price>0 "
                        "ORDER BY quote_ts_bj ASC", (_d,)).fetchall():
                        _hm = str(_gr[0])[11:16]
                        if len(_hm) == 5 and _hm[2] == ':':
                            _gift_minutes.append(int(_hm[:2]) * 60 + int(_hm[3:5]))
                            _gift_prices.append(float(_gr[1]))
                except Exception as _ge:
                    silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve.gift', _ge)
            # [2026-12-25 东哥定] 三原油期货线优先本地 mcl_quotes（IB 分钟，买过的行情不能浪费）：
            #   同分钟 IB 行（source=ib_live_rt1，REPLACE 已覆盖新浪补缺）> etf_ask1（ARM 新浪）。
            #   取当日行数最多的合约（与 sampler selected 近月一致），ask 优先、缺则 last，前向匹配。
            _mcl_minutes, _mcl_prices = [], []
            if fund_code in self._CURVE_OIL:
                try:
                    _mrows = conn.execute(
                        "SELECT contract, quote_ts_bj, last, ask, source FROM mcl_quotes "
                        "WHERE substr(quote_ts_bj,1,10)=? AND (ask>0 OR last>0) "
                        "ORDER BY quote_ts_bj ASC", (_d,)).fetchall()
                    if _mrows:
                        from collections import Counter
                        _dom = Counter(r[0] for r in _mrows).most_common(1)[0][0]
                        for _mr in _mrows:
                            if _mr[0] != _dom:
                                continue
                            _hm = str(_mr[1])[11:16]
                            if len(_hm) == 5 and _hm[2] == ':':
                                _px = float(_mr[3]) if _mr[3] and float(_mr[3]) > 0 else (
                                    float(_mr[2]) if _mr[2] and float(_mr[2]) > 0 else None)
                                if _px and _px > 0:
                                    _mcl_minutes.append(int(_hm[:2]) * 60 + int(_hm[3:5]))
                                    _mcl_prices.append(_px)
                except Exception as _me:
                    silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve.mcl', _me)
            # [2026-12-18 东哥定] Nifty 50 现货指数（Yahoo ^NSEI，ARM 采集后同步）：与 GIFT 期货同轴对照。
            #   期货≠指数（基差/时段/延迟），画同一条右轴看形态即可；表未建/无当日数据 → 留空不造假。
            _nifty_minutes, _nifty_prices = [], []
            if fund_code == '164824':
                try:
                    for _nr in conn.execute(
                        "SELECT quote_ts_bj, price FROM nifty_index_quotes "
                        "WHERE substr(quote_ts_bj,1,10)=? AND price IS NOT NULL AND price>0 "
                        "ORDER BY quote_ts_bj ASC", (_d,)).fetchall():
                        _nhm = str(_nr[0])[11:16]
                        if len(_nhm) == 5 and _nhm[2] == ':':
                            _nifty_minutes.append(int(_nhm[:2]) * 60 + int(_nhm[3:5]))
                            _nifty_prices.append(float(_nr[1]))
                except Exception as _ne:
                    silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve.nifty_index', _ne)
            _pts = []
            for r in _rows:
                _t, _p = r[0], r[1]
                # [2026-12-08 东哥拍板] 集合竞价虚拟撮合价不画曲线：
                #   A 股 09:15–09:24 采到的 LOF 买一=卖一（虚拟撮合价，非真实盘口），
                #   溢价虚高（501018 实测 5.9%）把 Y 轴拉高，09:25 真实开盘后的平坦段被压扁。
                #   判定用时间 <09:25（已逐基金验证 09:25 起才 bid!=ask）；DB 数据一行不动，
                #   仅曲线不画这段（宁缺毋假：数据保留，只剔除不可信展示段）。
                if str(_t)[:5] < '09:25':
                    continue
                if _p is None or float(_p) <= 0:
                    continue
                try:
                    if _is_cm:
                        _v1 = (float(_p) / float(r[2]) - 1) * 100 if r[2] and float(r[2]) > 0 else None
                        _v2 = (float(_p) / float(r[3]) - 1) * 100 if r[3] and float(r[3]) > 0 else None
                    elif _is_jp:
                        # [2026-12-13 东哥定] 日本四只补齐绿色平仓线：与原油/印度 holding 曲线同款双档。
                        #   open_premium = LOF卖一/Safe−1（砸单开仓，红）；close_premium = LOF买一/Peg−1（砸单平仓，绿）。
                        #   两列由 sampler 用季报 nav × NK 期货盘口 safe/peg 落库（自己的持仓穿透口径），
                        #   与 woody 的 woody_open/woody_close 严格分离——本页 curve='holding' 只读 open/close_premium。
                        #   原实现 v2=None（早期当单线）导致绿线缺失，实测四只 close_premium 各 1034/1037 点齐全。
                        _v1 = float(r[4]) if r[4] is not None else None
                        _v2 = float(r[5]) if r[5] is not None else None
                    elif _woody_split:
                        # [2026-12-08 东哥拍板] 图1详情弹窗对四只穿透基金走 woody 口径（USO/INDA），
                        # 读 sampler 额外落的 woody 三列；woody_open=LOF卖一/Safe−1、woody_close=LOF买一/Peg−1。
                        # [2026-12-10 修复] 原读 r[9]/r[10]（=woody_val 净值绝对价 + woody_open）错位一列：
                        # SELECT 第10/11/12列(索引9/10/11)依次 woody_val/woody_open_premium/woody_close_premium，
                        # 两条溢价线应是 woody_open/woody_close = r[10]/r[11]。此前 woody 列同步漏带→本机全 NULL
                        # → 图1空白掩盖了此错位；12-10 补同步后暴露（v1 画出净值 1.36 而非溢价），故一并订正。
                        _v1 = float(r[10]) if r[10] is not None else None
                        _v2 = float(r[11]) if r[11] is not None else None
                    else:
                        _v1 = float(r[4]) if r[4] is not None else None
                        _v2 = float(r[5]) if r[5] is not None else None
                    if _v1 is None and _v2 is None:
                        continue
                    # 原始字段随点返回：8001 拼接段用 lof_bid1/ask1+open/close_premium 反推 Smart 口径，
                    # 与本地 3s tick 严格同尺，消除拼接台阶（8000 只用 v1/v2，多余字段无害）。
                    _pt = {
                        't': str(_t)[:5],
                        'price': round(float(_p), 4),
                        'v1': round(_v1, 3) if _v1 is not None else None,
                        'v2': round(_v2, 3) if _v2 is not None else None,
                    }
                    for _k, _i in (('rt_val', 2), ('lof_bid1', 7), ('lof_ask1', 8), ('open_premium', 4), ('close_premium', 5)):
                        _pt[_k] = round(float(r[_i]), 4) if r[_i] is not None else None
                    # [2026-12-10 东哥定] 期货走势线（第三轴紫线，与 164824 GIFT 同款展示）：
                    #   三原油优先 mcl_quotes（IB 分钟，前向匹配），无则 etf_ask1=CL 卖一(新浪/IB)；
                    #   日本4只 etf_ask1=NK 卖一(新浪 hf_NK)。164824 走 gift_price，不占 futures_price。
                    if fund_code in self._CURVE_OIL or _is_jp:
                        _fp = r[13]  # etf_ask1 兜底
                        if fund_code in self._CURVE_OIL and _mcl_minutes:
                            try:
                                import bisect as _bisect_m
                                _tmin_m = int(str(_t)[:2]) * 60 + int(str(_t)[3:5])
                                _idx_m = _bisect_m.bisect_right(_mcl_minutes, _tmin_m) - 1
                                if _idx_m >= 0 and _mcl_prices[_idx_m] > 0:
                                    _fp = _mcl_prices[_idx_m]
                            except (ValueError, IndexError):
                                pass
                        _pt['futures_price'] = round(float(_fp), 2) if _fp is not None and float(_fp) > 0 else None
                    # GIFT 绝对价（前向匹配最近的 5 分钟快照）：只对 164824 有值，前端第三轴画
                    if _gift_minutes:
                        try:
                            import bisect as _bisect
                            _tmin = int(str(_t)[:2]) * 60 + int(str(_t)[3:5])
                            _idx = _bisect.bisect_right(_gift_minutes, _tmin) - 1
                            _pt['gift_price'] = _gift_prices[_idx] if _idx >= 0 else None
                        except (ValueError, IndexError):
                            _pt['gift_price'] = None
                    # Nifty 现货指数（同款按分钟前向匹配）：前端与 GIFT 画同一右轴对照
                    if _nifty_minutes:
                        try:
                            import bisect as _bisect_n
                            _tmin_n = int(str(_t)[:2]) * 60 + int(str(_t)[3:5])
                            _idx_n = _bisect_n.bisect_right(_nifty_minutes, _tmin_n) - 1
                            _pt['nifty_index'] = round(_nifty_prices[_idx_n], 2) if _idx_n >= 0 else None
                        except (ValueError, IndexError):
                            _pt['nifty_index'] = None
                    _pts.append(_pt)
                except (TypeError, ValueError, ZeroDivisionError):
                    continue
            return _pts

        conn = self.db._get_conn()
        try:
            _dates = [r[0] for r in conn.execute(
                "SELECT DISTINCT date FROM fund_intraday_quotes WHERE fund_code=? "
                "ORDER BY date DESC LIMIT ?", (fund_code, days)).fetchall()]
            if not _dates:
                return out
            _asc = list(reversed(_dates))  # 升序：老→新，拼接成连续时间轴
            _pts = []
            for _d in _asc:
                _day_pts = _assemble_day(conn, _d)
                if days > 1:
                    for _pt in _day_pts:
                        _pt['date'] = _d          # 多日横轴带日期（前端拼 MM-DD HH:MM）
                _pts.extend(_day_pts)
            _d_label = _asc[-1] if days == 1 else f"{_asc[0]}~{_asc[-1]}"
            out.update({'ok': bool(_pts), 'date': _d_label, 'points': _pts,
                        'kind': 'commodity' if _is_cm else ('japan' if _is_jp else 'etf')})
            return out
        finally:
            try:
                conn.close()
            except Exception as e:
                silent_failures.note('services.fund.dashboard_aggregator.get_minute_curve', e)

    def get_unified_dashboard_data(self, watchlist: List[str] = None, category: str = None) -> List[Dict[str, Any]]:
        """
        [V8.1] 性能大修：SQL 级过滤 + 5秒缓存 + 批量历史查询
        """
        import time as _t  # [埋点A] 性能分段诊断
        _prof = {'start': _t.perf_counter()}
        # [2026-12-08] 必须先把请求参数存下来：估值循环里会逐基金覆盖同名 category 入参，循环结束停在最后一只（DB 顺序末尾是「商品」）⇒ 返回时
        # 用它过滤会把 52 只砍成 2 只（实测事故）。watchlist 一并保存，保持过滤口径唯一。
        _req_watchlist = watchlist
        _req_category = category
        # ── [2026-12-08 东哥拍板] 合并缓存 key：所有 tab / 单只详情共用一份全量结果 ──
        #   原 key = f"{watchlist}:{category}"，后台分类循环与详情页各算各的 ⇒ 同一基金重复估值。
        #   缓存恒为全量；命中后按请求参数本地过滤返回，零重算。
        cache_key = _DASH_ALL_CACHE_KEY
        cached = _dashboard_cache.get(cache_key)
        if cached is not None:
            return _filter_dashboard_rows(cached, _req_watchlist, _req_category)

        conn = self.db._get_conn()
        try:
            # ── 1. 全量下拉（不再按 watchlist/category 做 SQL 过滤） ──
            #   [2026-12-08] 缓存 key 已合并为 '__all__'，必须算全量才能在所有 tab 间共享。
            funds_df = pd.read_sql_query(
                # [AI-2026-09-23] paused_exempt 列随分类级暂停功能删除已废弃（仅保留表结构兼容），不再读取
                # [2026-12-14 东哥拍板] 带出 paused：暂停基金（主动取消订阅）实时估值列显示「暂取消订阅」，
                #   而非笼统「无取价源」。paused=1 的基金不进富途订阅白名单，取不到价是预期行为。
                "SELECT fund_code, fund_name, category, related_index, pos_ratio, idx_code, idx_name, "
                "COALESCE(paused, 0) AS paused FROM unified_fund_list",
                conn
            )

            if funds_df is None or funds_df.empty:
                _dashboard_cache.set(cache_key, [])
                return []

            # ── 2. 批量获取 fund_purchase_status 状态费率（AKShare 日更）──
            status_df = pd.read_sql_query(
                "SELECT fund_code, purchase_status, redemption_status, purchase_fee, redemption_fee, purchase_limit FROM fund_purchase_status",
                conn
            )
            status_dict = status_df.set_index('fund_code').to_dict('index')

            # ── 3. 一次性批量拉取所有基金的历史记录 ──
            codes = funds_df['fund_code'].tolist()
            code_placeholders = ",".join("?" for _ in codes)
            hist_df = pd.read_sql_query(
                f"""
                SELECT fund_code, date, price, nav, static_val, static_premium,
                       volume, trade_volume, shares, shares_added, turnover_rate
                FROM (
                    SELECT fund_code, date, price, nav, static_val,
                           premium as static_premium, volume, trade_volume, shares,
                           shares_added, turnover_rate,
                           ROW_NUMBER() OVER (
                               PARTITION BY fund_code ORDER BY date DESC
                           ) AS rn
                    FROM unified_fund_history
                    WHERE fund_code IN ({code_placeholders})
                )
                WHERE rn <= 10
                ORDER BY fund_code, date DESC
                """,
                conn,
                params=codes,
            )
            # 按 fund_code 分组，每组取前 10 条
            hist_grouped = hist_df.groupby('fund_code') if not hist_df.empty else {}

            # 【V7.0 工业级升级】 批量预取所有跟踪指数的日内涨跌幅
            # [AI-2026-09-23] 分类级暂停功能已删除，所有分类统一预取指数（空分类无基金，indices_to_fetch 自然为空）
            indices_to_fetch = funds_df['related_index'].dropna().tolist()
            index_changes_map = prefetch_index_changes(indices_to_fetch, conn=conn)
            _prof['prefetch_index'] = _t.perf_counter()  # [埋点A] 指数预取段结束

            # 预查哪些基金有完整权重篮子（跳过简化指数估值，直接用计算器）
            funds_with_basket = set()
            basket_symbols_by_fund = {}  # [AI-2026-08-17] code -> set(underlying_symbol)，供「未连接富途」源依赖判断
            try:
                # [AI-2026-09-22 第2步断源·补齐] 原 SQL 无日期过滤 ⇒ 取到的是**全历史**成分：
                #   已调出标的（160644 的 ASML/GOOGL/AVGO、501312 的 FINX、160216 的 CPER、
                #   港股 00700/03690/09988 等）与「最新篮子」差集达 63 vs 54 个，
                #   它们会被塞进下面的并发预取清单 → 走 get_realtime_quote → 触发富途订阅/取价，
                #   白白吃正股额度（1 标的=2 额度）并拖慢整个主面板重算。
                # 改为「每只基金自身最新日期」，口径与 fund_basket_weights（DB 唯一权威）/
                # market_data_service._get_futu_symbols 完全一致（单一权威）。
                # [AI-2026-10-09] 原参照 sampler_service._load_db_basket 已随本地采样移除（分时归 ARM）。
                # [AI-2026-12-08 东哥拍板] 补 fund_code IN (codes) 过滤：本函数已按 watchlist/category
                # 过滤出 codes，但原 SQL 仍拉**全市场**篮子（68 个标的）。只看 161226 白银时，
                # 无关的美股 ETF（ARKX/ARKQ/BOTZ/SMH…）也被塞进线程池 → 触发富途订阅/取价，
                # cProfile 实测 7009ms 中 6505ms 耗在 68 次 as_completed 等待（真取价仅 341ms）。
                # 按需收敛后：单只/分类只看自身篮子，全量刷新 codes=全量则行为不变。
                _basket_ph = ",".join("?" for _ in codes)
                basket_codes_df = pd.read_sql(
                    "SELECT b.fund_code, b.underlying_symbol FROM fund_basket_weights b "
                    "WHERE b.date = (SELECT MAX(date) FROM fund_basket_weights "
                    "WHERE fund_code = b.fund_code) "
                    f"AND b.fund_code IN ({_basket_ph})",
                    conn, params=codes)
                funds_with_basket = set(basket_codes_df['fund_code'].tolist())
                for _, r in basket_codes_df.iterrows():
                    basket_symbols_by_fund.setdefault(r['fund_code'], set()).add(r['underlying_symbol'])
            except BaseException as e:
                silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)
            _prof['db_read'] = _t.perf_counter()  # [埋点A] DB读取段结束

            # [V9.1] 并发预取所有基金的实时行情（解决序列调用 get_realtime_quote ~5s 卡顿）
            # [B1-2026-08-26] 同时预取篮子成分标的（USO/GLD/XOP/GC/CL/NK/AG…），避免估值循环里
            # 逐基金、逐成分调用 get_realtime_quote 触发新浪 15s 节流+挂死。预取结果按归一化 symbol
            # 写入 quotes_dict，估值循环直接复用缓存，不再触发任何新浪请求。
            quotes_dict = {}
            # [AI-2026-12-18 东哥定·bug修复] ^GLD-EU/^GLD-JP 等带 ^ 前缀是 woody 虚拟符号，
            # 交易所不认，实时估值一律用原型(GLD/USO)。🔴 归一规则须与下方估值循环 sym_base 完全一致
            # （去 ^ 前缀 + 去 -EU/-JP/-HK 地区后缀），否则预取 key 与循环读取 key 错位 → 整只基金
            # 稳定 no_quote。此前用原始符号去重：GLD/^GLD-EU/^GLD-JP 是三个不同字符串，被拆成
            # 3 次并发取价、写缓存时又都覆盖到归一后的 GLD key ⇒ 竞态污染（165513 三虚拟符号稳定失败）。
            def _prefetch_base(_s):
                _b = str(_s or '').replace('^', '')
                for _sfx in ('-EU', '-JP', '-HK'):
                    if _b.endswith(_sfx):
                        _b = _b[:-len(_sfx)]
                        break
                return _b

            _prefetch_symbols = list(codes)
            for _comps in basket_symbols_by_fund.values():
                for _s in _comps:
                    # 归一化后去重：GLD/^GLD-EU/^GLD-JP → 只并发取一次 GLD，杜绝覆盖竞态
                    _b = _prefetch_base(_s)
                    if _b and _b not in _prefetch_symbols:
                        _prefetch_symbols.append(_b)
            # [AI-2026-12-16 东哥拍板 方案A] 把循环内漏网的两类单点取价符号纳入本轮并发预取池：
            #   ① 各基金 trade_etf（原 line 2011 循环内 get_realtime_quote，撞新浪全局节流锁）；
            #   ② NK 日经期货（原 line 1281/1932 循环内 get_realtime_quote('NK')，同因撞锁 4~5s）。
            #   预取阶段 8 线程并发 + sina_cache coalesce，N 个漏网符号只占 1 个节流窗口，
            #   循环内改为只读 quotes_dict（见对应四处），彻底消除估值循环内同步撞锁。
            for _c in codes:
                try:
                    # 与循环内 resolved_trade_etf 口径完全一致（DB/YAML 优先，空则 fallback related_index）
                    _te = _trade_etf_of(_c)
                    if not _te:
                        _row = funds_df[funds_df['fund_code'] == _c]
                        if not _row.empty:
                            _te = _normalize_empty_symbol(_row.iloc[0].get('related_index', ''))
                except Exception:
                    _te = ''
                if _te and _te != '-':
                    _te = _prefetch_base(_te)  # 同篮子符号：归一后去重，避免与篮子 base 重复并发
                    if _te and _te not in _prefetch_symbols:
                        _prefetch_symbols.append(_te)
            # 日本基金（QDII日本）走 NK 期货备用源，按 category 判定覆盖全部、不硬编码代码
            try:
                if any(str(f.get('category', '')) == 'QDII日本' for _, f in funds_df.iterrows()):
                    if 'NK' not in _prefetch_symbols:
                        _prefetch_symbols.append('NK')
            except Exception:
                pass
            # [2026-12-11 东哥拍板] 富途残档标的快照（只读）：供 rt_status 细化为「报价污染」，
            #   替代笼统的「源无报价」。一次取，循环内只做 set 交集，不额外烧接口额度。
            #   futu_reader 是禁改内核，这里只用现成的 get_stale_info() 只读方法。
            _futu_stale_syms: set = set()
            if self.market_data_service:
                _fr = getattr(self.market_data_service, 'futu_reader', None)
                if _fr is not None:
                    try:
                        _stale_info = _fr.get_stale_info() or {}
                        _futu_stale_syms = {str(k).strip().upper() for k in _stale_info}
                    except Exception:
                        _futu_stale_syms = set()

            if self.market_data_service:
                from concurrent.futures import ThreadPoolExecutor, as_completed
                with ThreadPoolExecutor(max_workers=8) as executor:
                    fut_map = {executor.submit(self.market_data_service.get_realtime_quote, c): c for c in _prefetch_symbols}
                    for fut in as_completed(fut_map):
                        c = fut_map[fut]
                        try:
                            rt = fut.result()
                            if rt and rt.get('price'):
                                quotes_dict[c] = rt
                                _norm = rt.get('symbol') or c
                                if _norm != c:
                                    quotes_dict[_norm] = rt
                        except Exception as e:
                            silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)
            _prof['realtime_quotes'] = _t.perf_counter()  # [埋点A] 实时价线程池段结束

            # [AI-2026-12-08 东哥拍板] 本轮新浪快照：原循环内各基金各自 get_sina_quotes，
            # 反复撞 3s 全局节流锁（cProfile 实测一轮 5 次共 13s ⇒ 逐基金 1.5~9s）。
            # 按本轮 codes 一次性批量取，循环内只读快照；miss 才回退原函数。
            # 一轮一个时点，同时消除同类基金的口径漂移。
            _SNAP_NEEDED = []
            if '161226' in codes:
                _SNAP_NEEDED.append('nf_AG0')
            if '159985' in codes:
                _SNAP_NEEDED.append('nf_M0')
            if any(c in ('513000', '513520', '159866', '513880', '513800') for c in codes):
                _SNAP_NEEDED += ['znb_TOPIX', 'znb_NKY', 'hf_NK']
            # [2026-12-18 东哥定] 三个汇率 symbol 纳入同一批量窗口：
            #   原循环内 6 处 get_live_spot_fx 各自 get_sina_quotes([单个汇率]) 撞 3s 全局节流锁
            #   ⇒ 一轮估值循环稳定 30s（cProfile 铁证）。汇率是美元/日元/欧元基金的公共分母，
            #   无条件纳入批量预取（与 nf_AG0/znb_TOPIX 同批，一个 3s 窗口全抓完），
            #   预取后注入 fx_quotes 缓存，循环内直接命中、零取价。
            _SNAP_NEEDED += ['fx_susdcny', 'fx_sjpycny', 'fx_seurcny']
            # [2026-12-18] 161226 SI 估值取价漏网：get_si_based_valuation() 内部原本循环内
            #   单独 get_sina_quotes(['hf_SI','fx_susdcnh']) 撞 3s 全局节流锁（VAL-SLOWEST
            #   实测 161226 独慢 1811/4813ms，同轮其余 12ms）。并入本轮批量窗口，
            #   并把快照显式透传给估值函数，循环内零取价、同一时点口径。
            if '161226' in codes:
                _SNAP_NEEDED += ['hf_SI', 'fx_susdcnh']
            if _SNAP_NEEDED:
                from arbcore.utils.sina_cache import get_sina_quotes as _get_sina_snap
                _SINA_SNAP = _get_sina_snap(_SNAP_NEEDED)
                # 把批量抓到的汇率 raw 注入 fx_quotes 缓存 → 循环内 get_live_spot_fx 命中即返
                try:
                    prime_spot_fx_from_snap(_SINA_SNAP)
                except Exception as _e_fxprime:
                    silent_failures.note('services.fund.dashboard_aggregator.prime_spot_fx', _e_fxprime)
                # [2026-12-18] hf_NK 快照注入 → 循环内 _nk_quote_date() 读本轮 raw，
                #   不再 get_sina_quotes(['hf_NK']) 撞 3s 锁（watchdog 卡 15.7s 栈实证）
                try:
                    set_nk_quote_snap(_SINA_SNAP.get('hf_NK', ''))
                except Exception as _e_nkprime:
                    silent_failures.note('services.fund.dashboard_aggregator.prime_nk_date', _e_nkprime)
            else:
                _SINA_SNAP = {}

            def _sina_snap(sym):
                _v = _SINA_SNAP.get(sym)
                if _v:
                    return _v
                from arbcore.utils.sina_cache import get_sina_quotes as _get_sina_fb
                return (_get_sina_fb([sym]) or {}).get(sym) or ''

            result = []
            # [AI-2026-10-06] 非交易日检测（60s 缓存）：节假日/周末汇率中间价未公布，整体跳过实时估值
            trading_day = _is_trading_day(conn)
            # [AI-2026-10-08] 北京日期（供涨跌幅「昨收」判据）：显式固定 +08:00，
            #   勿用 date.today()——ARM 为 UTC，凌晨时段 UTC 日期会落后北京一天，两机口径会分叉。
            _today_bj = datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d')
            # [AI-2026-10-09 方案A] A股交易时段判据（现价列盘中实时价覆盖的休市守卫）
            from arbcore.utils.market_calendar import is_a_share_session
            # [AI-2026-11-09 东哥拍板] 盘中「昨收」必须严格等于上一个 A 股交易日。
            #   复用 arbcore 交易日历（含法定假日/调休补班），循环外只算一次，避免逐基金重复推算。
            #   日历不可用时 _expected_prev_d=None ⇒ 守卫降级为「距今 7 自然日」模糊窗口，
            #   保证任何异常都不会中断整列涨跌幅计算。
            try:
                from arbcore.utils.market_calendar import is_trading_day as _cal_td_guard
                _prev_td_d = datetime.strptime(_today_bj, '%Y-%m-%d').date() - timedelta(days=1)
                for _ in range(15):
                    if _cal_td_guard('A_SHARE', _prev_td_d):
                        break
                    _prev_td_d -= timedelta(days=1)
                _expected_prev_d = _prev_td_d.strftime('%Y-%m-%d')
            except Exception as _e_guard:
                logger.warning(f"[涨跌幅] A股交易日历不可用({_e_guard})，陈旧守卫降级为 7 自然日窗口")
                _expected_prev_d = None
            _vf_times: list = []  # [2026-12-11] 逐基金耗时汇总（取证用，取完可删）
            for _, fund in funds_df.iterrows():
                code = fund['fund_code']
                _vf_start = time.perf_counter()  # [埋点A] 逐基金计时起点
                category = fund.get('category', '')

                # ── 3a. 从批量历史数据中提取该基金的 metrics ──
                if not hist_df.empty and code in hist_grouped.groups:
                    metrics_df = hist_grouped.get_group(code).head(10)
                else:
                    metrics_df = pd.DataFrame()

                metrics = {'price': 0, 'nav': 0, 'static_val': 0, 'static_premium': 0,
                           'rt_val': None, 'rt_premium': None, 'sub_category': _FUNDS_SUB_CATEGORY.get(code, ''),
                           'volume': 0, 'trade_volume': 0, 'shares': 0, 'shares_added': 0, 'turnover_rate': 0}

                # [AI-2026-10-06] 篮子缺价标记必须在每只基金循环顶部初始化：
                # 原先只在下方 `if fund_cfg and trading_day:` 块内赋值（1905 行），非交易日
                # (trading_day=False，如国庆休市) 整块跳过 → 2076 行引用即 UnboundLocalError，
                # get_unified_dashboard_data 整体失败、看板空白。提到循环顶部保证全路径有定义。
                _basket_missing_etf = False
                # [AI-2026-10-09] 最新有价行是否=今天（供「现价」列盘中实时价覆盖判断）
                _price_is_today = (str(metrics_df.dropna(subset=['price']).iloc[0]['date'])[:10] == _today_bj) \
                                  if not metrics_df.empty and not metrics_df.dropna(subset=['price']).empty else False

                if not metrics_df.empty:
                    valid_navs = metrics_df[metrics_df['nav'] > 0]
                    if not valid_navs.empty:
                        metrics['nav'] = valid_navs.iloc[0]['nav']
                        metrics['nav_date'] = valid_navs.iloc[0]['date']

                    valid_vals = metrics_df[metrics_df['static_val'] > 0]
                    if not valid_vals.empty and float(valid_vals.iloc[0]['static_val']) > 0:
                        val = float(valid_vals.iloc[0]['static_val'])
                        if metrics.get('nav', 0) > 0 and abs(val - metrics['nav']) / metrics['nav'] > 0.5:
                            metrics['static_val'] = metrics['nav']
                        else:
                            metrics['static_val'] = val
                    else:
                        metrics['static_val'] = metrics.get('nav', 0)

                    valid_prices = metrics_df.dropna(subset=['price'])
                    if not valid_prices.empty:
                        p = valid_prices.iloc[0]['price']
                        metrics['price'] = float(p) if p is not None and float(p) > 0 else 0.0

                    for col in ['volume', 'trade_volume', 'shares', 'shares_added']:
                        valid_series = metrics_df.dropna(subset=[col])
                        metrics[col] = float(valid_series.iloc[0][col]) if not valid_series.empty else 0.0

                    # [AI-2026-12-21 东哥定] 份额/新增/换手率只认 A股交易日行：
                    #   周末补拉会把周五份额写进 12-19/12-20 等周六日行，主看板原取「最新非空」
                    #   会算出 +24/+55/+508 的假新增（513880 尤甚）。这里先过滤非交易日行。
                    from arbcore.utils.market_calendar import is_trading_day as _cal_td
                    def _is_td_row(x):
                        try:
                            return _cal_td('A_SHARE', datetime.strptime(str(x)[:10], '%Y-%m-%d').date())
                        except Exception:
                            return False
                    _sa_all = metrics_df.dropna(subset=['shares']).copy()
                    _sa_all = _sa_all[_sa_all['date'].apply(_is_td_row)].sort_values('date', ascending=False)
                    if not _sa_all.empty:
                        metrics['shares'] = float(_sa_all.iloc[0]['shares'])

                    # [AI-2026-08-06] 修复：新增份额必须基于【相邻交易日】差值；
                    # 若前一日份额缺失(如 VPS 当日漏采)，则显式留空(None)，禁止跨日兜底造出假差值(如 8-6减8-4)
                    if 'shares' in metrics_df.columns and len(_sa_all) >= 2:
                        _sa = _sa_all.sort_values('date')
                        if len(_sa) >= 2:
                            _prev = _sa['shares'].shift(1)
                            _gap = (pd.to_datetime(_sa['date']) - pd.to_datetime(_sa['date'].shift(1))).dt.days
                            _added = (_sa['shares'] - _prev).where(_prev.notna() & (_gap <= 4))
                            _last = _added.iloc[-1]
                            if pd.notna(_last):
                                metrics['shares_added'] = float(_last)
                            else:
                                metrics['shares_added'] = None  # 中间日缺失，不跨日兜底

                    # [2026-07-30] 换手率(%) = 成交量(手) / 份额(万)，与 woody 网页对齐
                    #   推导：手×100=份；万×10000=份；份/份×100 = 手/万，故 trade_volume/shares 直接为百分比数值
                    # 注意：历史表 turnover_rate 字段是旧口径残留，主面板不再信任，一律重算
                    tv = metrics.get('trade_volume', 0)  # 成交量（手）
                    sh = metrics.get('shares', 0)        # 份额（万份）
                    if tv > 0 and sh > 0:
                        metrics['turnover_rate'] = tv / sh

                    # [AI-2026-10-08 FIX] 涨跌幅「昨收」错位一天 —— 原实现无条件取 valid_prices.iloc[1]，
                    #   隐含假设 iloc[0] 是"当日行"。但当日行由 daily_updater 在收盘后（北京 15:1x）才落库
                    #   ⇒ 盘中（09:30–15:10）库里最新【有 price】的行其实是【前一交易日】，再退一格 iloc[1]
                    #   就成了【前前交易日】⇒ 涨跌幅整体错一天（2026-10-08 实测 10 只全错、161815 方向反转）。
                    #   正解：判「当日行是否已入库」——未入库时最新一行本身就是昨收（取 iloc[0]）。
                    #   valid_prices 按日期降序。今日非交易日（周末/节假日）走 elif 仍取 iloc[1]，
                    #   显示的即最后交易日的涨跌幅，不会退成 0。
                    if not valid_prices.empty:
                        _latest_d = str(valid_prices.iloc[0]['date'])[:10]
                        # [AI-2026-10-11 东哥报缺] 原条件 `trading_day and _latest_d != _today_bj`
                        #   在周末/节假日会误判：_is_trading_day 的判据是「exchange_rate 最新一行
                        #   是否有中间价」，而周末根本不写新行 ⇒ 最新一行是上周五（有中间价）⇒
                        #   被当成「今天仍是交易日」⇒ 昨收取到 iloc[0](最新收盘=当日现价)
                        #   ⇒ 主看板「涨跌幅」整列恒 0.00%（东哥 10-11 实测：全部基金只显示现价）。
                        #   正解：只有「今天确实是 A 股交易日 且 正处于盘中（今日收盘尚未落库）」
                        #   时，最新一行才代表"昨收"；周末/节假日/盘后已落库/开盘前一律取 iloc[1]，
                        #   即显示最后一个交易日的真实涨跌幅，不再恒 0。
                        _intraday = trading_day and is_a_share_session() and _latest_d != _today_bj
                        if _intraday:
                            # 交易日盘中且今日尚未收盘入库 ⇒ 最新一行即"昨收"
                            # [AI-2026-11-09 东哥拍板 v2] 陈旧基准守卫（口径级修正，非打补丁）：
                            #   v1 判据「距今 <= 7 自然日」只是模糊窗口，堵不住「隔了几天的旧行」：
                            #   本机 + 东京 VPS 10-15~11-08 长时间停机后主库断更到 10-16，
                            #   11-09 恢复时 price 已被今日实时价覆盖 ⇒ price_change 变成跨
                            #   16 个交易日的累计涨跌幅（160723 -5.76%、161226 -12.56%、
                            #   162411 -9.69%）却被当作当日涨跌幅展示；同理 11-10 开盘时若
                            #   11-09 收盘价尚未落库，仅隔 4 天 v1 也不会触发，仍会给出假数。
                            #   正解：盘中昨收必须**严格等于上一个 A 股交易日**（_expected_prev_d，
                            #   由交易日历推算），否则 prev_close=None → 前端显 "--"，宁缺毋假。
                            #   只作用于 _intraday 分支；盘后/周末仍走 iloc[1] 显示最后交易日
                            #   真实涨跌幅，避免重蹈 10-11「整列恒 0.00%」的日历守卫覆辙。
                            if _expected_prev_d is not None:
                                _stale = str(_latest_d)[:10] != _expected_prev_d
                                _reason = f"≠ 上一交易日 {_expected_prev_d}"
                            else:
                                try:
                                    _gap_days = (
                                        datetime.strptime(_today_bj, '%Y-%m-%d').date()
                                        - datetime.strptime(str(_latest_d)[:10], '%Y-%m-%d').date()
                                    ).days
                                except Exception:
                                    _gap_days = 0
                                _stale = _gap_days > 7
                                _reason = f"距今 {_gap_days} 天(日历降级)"
                            if _stale:
                                logger.warning(
                                    f"[涨跌幅] {code} 最新行情日 {str(_latest_d)[:10]} {_reason}，"
                                    f"基准陈旧，涨跌幅显 --（禁止用累计涨跌幅冒充当日涨跌幅）")
                                metrics['prev_close'] = None
                            else:
                                metrics['prev_close'] = valid_prices.iloc[0]['price']
                        elif len(valid_prices) >= 2:
                            metrics['prev_close'] = valid_prices.iloc[1]['price']
                        else:
                            # [AI-2026-08-07] 不足两日(无昨收)显 None，禁止用当日价/0 充当昨收（SUPREME 铁律）
                            metrics['prev_close'] = None
                    else:
                        metrics['prev_close'] = None

                # ── 4. 实时价格（从预取的 quotes_dict 取，避免逐只序列调用） ──
                # [AI-2026-07-29] 历史/卡片显示的「收盘价(price)」必须是 DB 官方收盘，
                #   严禁用腾讯实时盘中价覆盖（东哥发现：重启后端后实时 fetcher 生效，
                #   会把盘中最新价盖到历史收盘价上，导致与官方收盘差几分钱）。
                #   实时价单独存 realtime_price，仅供「实时溢价(rt_premium)」使用。
                # [AI-2026-10-09 东哥拍板修正] 上述 07-29 设计有个盘中缺陷：
                #   交易日 9:30–15:10「今日行未落库」时，DB 最新有价行是【昨日】收盘价，
                #   「现价」列停在前一日、官方/参考溢价分子也跟着错。
                #   现改为：**盘中（交易日 且 最新价行 date != 今天）时，「现价」price 用实时价覆盖；
                #   盘后今日已落库（最新价行 date == 今天）则保留 DB 官方收盘价。**
                #   实时价仍单独存 realtime_price，「实时溢价」逻辑不变。
                if self.market_data_service and code in quotes_dict:
                    rt = quotes_dict[code]
                    p = rt.get('price')
                    if p is not None and float(p) > 0:
                        metrics['realtime_price'] = float(p)
                        # 盘中今日未落库 → 现价列用实时价覆盖（东哥 10-09 拍板·方案A）
                        # 休市/非交易日守卫：实时源可能残留上个交易日脏值，此时不覆盖，
                        # 现价列回退 DB「上一交易日收盘价」（规则②），绝不显空、绝不用陈旧实时价。
                        if trading_day and is_a_share_session() and not _price_is_today:
                            metrics['price'] = round(float(p), 4)
                    # [2026-12-06 东哥拍板] rt_premium 改砸单开仓口径：分子=LOF卖一（吃卖一立刻买），
                    #   不再用腾讯最新成交价。A股源 ask 为5档list → _scalar_level 取卖一标量；
                    #   卖一缺失 → None（前端'-'，宁缺毋假，禁回退成交价）。
                    _ask1 = _scalar_level(rt.get('ask'))
                    try:
                        metrics['lof_ask1'] = float(_ask1) if _ask1 and float(_ask1) > 0 else None
                    except (TypeError, ValueError):
                        metrics['lof_ask1'] = None
                    if rt.get('amount'):
                        metrics['volume'] = rt['amount']  # 成交额（万元），主面板「成交额」列显示
                    # [2026-07-30] 实时成交量（股）→ 手；换手率 = 成交量(手) / 份额(万)，与 woody 对齐
                    if rt.get('volume'):
                        metrics['trade_volume'] = float(rt['volume']) / 100.0  # 股 → 手
                        sh = metrics.get('shares', 0)
                        if sh > 0:
                            metrics['turnover_rate'] = metrics['trade_volume'] / sh  # 直接为百分比数值
                elif self.market_data_service:
                    try:
                        rt = self.market_data_service.get_realtime_quote(code)
                        if rt and rt.get('price'):
                            metrics['realtime_price'] = float(rt['price'])
                            # 盘中今日未落库 → 现价列用实时价覆盖（方案A + 休市守卫，规则②）
                            if trading_day and is_a_share_session() and not _price_is_today:
                                metrics['price'] = round(float(rt['price']), 4)
                            # [2026-12-06 东哥拍板] 同上：rt_premium 分子=LOF卖一（砸单口径）
                            _ask1 = _scalar_level(rt.get('ask'))
                            try:
                                metrics['lof_ask1'] = float(_ask1) if _ask1 and float(_ask1) > 0 else None
                            except (TypeError, ValueError):
                                metrics['lof_ask1'] = None
                            if rt.get('amount'):
                                metrics['volume'] = rt['amount']  # 成交额（万元）
                            if rt.get('volume'):
                                metrics['trade_volume'] = float(rt['volume']) / 100.0  # 股 → 手
                                sh = metrics.get('shares', 0)
                                if sh > 0:
                                    metrics['turnover_rate'] = metrics['trade_volume'] / sh  # 直接为百分比数值
                    except Exception as e:
                        logger.error(f"Error getting realtime quote for {code}: {e}")

                # ── 5–6. 原有实时估值计算 ──
                # [AI-2026-10-11 东哥拍板] 原 `if code in BOND_ETF_CODES and trading_day` 分支
                # （511880/511360/511520 现金管理估值，调 BondETFValuation）**整块移除** ——
                # 债券/货币 ETF 估值已于 2026-09-18 迁至 ETFarb，LOFarb「现金管理」分类已空
                # ⇒ 该分支恒不执行，属死代码；移除后行为不变（非债券基金本就落到此 else 逻辑）。
                metrics['rt_val'] = None
                metrics['rt_premium'] = None

                # [AI-2026-07-23] QDII日本基金：NK期货实时估值（Woody 公式）
                # Woody: fVal = NK_real * JPYCNY_real / fFactor, fFactor = NK_base * JPYCNY_base / NAV_base
                # 等价于: rt_val = NAV_base * [(1-pos) + pos * (NK_real/NK_base) * (JPYCNY_real/JPYCNY_base)]
                # [AI-2026-10-11] 按驱动指数分派：日经225(N225)→NK 期货；东证TOPIX→新浪 znb_TOPIX 现货。
                #   TOPIX 无对应期货源；woody 旧符号 znb_TPX 已停更，新浪 znb_TOPIX 现货实时是活的，取「现价/昨收」作比值。
                if category == 'QDII日本' and metrics.get('nav', 0) > 0 and trading_day:
                    try:
                        _jp_driver = str(fund.get('related_index') or '').strip().upper()
                        # T-1 基准日数据（NAV + 日元在岸价），日经/TOPIX 共用
                        t1_row = conn.execute("""
                            SELECT h.date, h.nav, COALESCE(r.jpy_cny_spot, r.jpy_cny_mid) AS fx_base
                            FROM unified_fund_history h
                            LEFT JOIN exchange_rate r ON h.date = r.date
                            WHERE h.fund_code = ? AND h.nav > 0 AND (r.jpy_cny_spot > 0 OR r.jpy_cny_mid > 0)
                            ORDER BY h.date DESC LIMIT 1
                        """, (code,)).fetchone()
                        if _jp_driver == 'TOPIX':
                            # 东证TOPIX：新浪 znb_TOPIX 现货（[1]=现价, [9]=昨收；兜底 现价-涨跌额）
                            from arbcore.utils.sina_cache import get_sina_quotes
                            _raw_tp = _sina_snap('znb_TOPIX')
                            _tp = _raw_tp.split(',') if _raw_tp else []
                            tp_current = float(_tp[1]) if len(_tp) > 1 and _tp[1] else 0.0
                            tp_prev = float(_tp[9]) if len(_tp) > 9 and _tp[9] else (
                                (tp_current - float(_tp[2])) if len(_tp) > 2 and _tp[2] else 0.0)
                            if tp_current > 0 and tp_prev > 0 and t1_row and _quote_newer_than_base(
                                    _sina_field(_raw_tp, 6), t1_row[0], code, 'TOPIX'):
                                base_date = t1_row[0]
                                nav_base = float(t1_row[1])
                                fx_base = float(t1_row[2])
                                fx_current = get_live_spot_fx('jpy_cny_spot') or 0.0
                                if fx_current > 0 and fx_base > 0 and nav_base > 0:
                                    pos = float(fund.get('pos_ratio', 0.95))
                                    rt_val = basket_valuation(
                                        nav_base, pos,
                                        [{'symbol': 'TOPIX', 'current_price': tp_current,
                                          'base_price': tp_prev, 'weight': 1.0}],
                                        fx_base, fx_current, hedge=None,
                                    )
                                    if rt_val is not None:
                                        metrics['rt_val'] = round(rt_val, 4)
                                        if metrics.get('lof_ask1'):
                                            metrics['rt_premium'] = round((metrics['lof_ask1'] / rt_val - 1) * 100, 3)
                        else:
                            # [AI-2026-12-16 方案A] 只读预取缓存（NK 已纳入 _prefetch_symbols），
                            #   不再循环内 get_realtime_quote('NK') 撞新浪 3s 全局节流锁。
                            nk_quote = quotes_dict.get('NK')
                            nk_current = float(nk_quote.get('price', 0) or 0) if nk_quote else 0.0
                            # 报价日期守卫：只在拿到价后才去取日期（周末 nk_current=0，零额外开销）
                            _nk_date = _nk_quote_date() if nk_current > 0 else ''
                            if nk_current > 0 and t1_row and _quote_newer_than_base(
                                    _nk_date, t1_row[0], code, 'NK'):
                                base_date = t1_row[0]
                                nav_base = float(t1_row[1])
                                fx_base = float(t1_row[2])
                                # [2026-12-21 东哥定] NK 基准结算价必须 ≤ 估值基准日(base_date)，
                                #   不能裸取"最新一条"——否则期货表出现基准日之后的结算时，把 T 日涨幅
                                #   重复算进以 T 日为基准的估值(12-18 缺数据退到 12-17 坏值 58130 同坑)。
                                nk_base_row = conn.execute(
                                    "SELECT settle_price FROM futures_daily WHERE symbol='NK' AND settle_price > 0 "
                                    "AND date<=? ORDER BY date DESC LIMIT 1", (base_date,)
                                ).fetchone()
                                nk_base = float(nk_base_row[0]) if nk_base_row else 0.0
                                # 当前 JPY/CNY 在岸价（实时估值用对在岸价，不用中间价）
                                fx_current = get_live_spot_fx('jpy_cny_spot') or 0.0
                                if nk_base > 0 and fx_current > 0 and fx_base > 0 and nav_base > 0:
                                    pos = float(fund.get('pos_ratio', 0.95))
                                    # [AI-2026-07-27] 复用统一估值核心：NK期货价作单组件(weight=1.0)，hedge=None
                                    # 等价于原 Woody 公式 rt_val = nav_base * ((1-pos) + pos*(nk_current/nk_base)*(fx_current/fx_base))
                                    rt_val = basket_valuation(
                                        nav_base, pos,
                                        [{'symbol': 'NKY', 'current_price': nk_current,
                                          'base_price': nk_base, 'weight': 1.0}],
                                        fx_base, fx_current, hedge=None,
                                    )
                                    if rt_val is not None:
                                        metrics['rt_val'] = round(rt_val, 4)
                                        if metrics.get('lof_ask1'):
                                            metrics['rt_premium'] = round((metrics['lof_ask1'] / rt_val - 1) * 100, 3)
                    except Exception as e:
                        logger.error(f"[QDII日本] 实时估值计算失败 {code}: {e}")

                # 尝试实时计算估值 (仅非债券ETF已有，此处保留原逻辑)
                try:
                    if code == '161226' and trading_day:
                        import requests
                        from arbcore.utils.market_calendar import is_shfe_open
                        # [2026-07-30 FIX] SHFE 沪银交易时段守卫：休市时段（午夜-早盘间隙、周末、节假日）
                        # 新浪 nf_AG0 仍返回上一交易时段收盘价，若直接当"实时"会误导用户；故非交易时段
                        # 不采信 AG0 价 → rt_val / si_val 保持 None（前端显示 '-'），与沙盘页一致。
                        _ag_session_open = is_shfe_open()
                        ag_future_price, settlement_price, vwap = 0.0, 0.0, 0.0
                        
                        # [优先级1] 本程序自带的东财SSE长连接阅读器（最精准，无需程序1）
                        if _sse_reader.ag0_price > 0 and _sse_reader.ag0_settlement > 0:
                            ag_future_price = _sse_reader.ag0_price
                            settlement_price = _sse_reader.ag0_settlement
                            vwap = _sse_reader.ag0_vwap
                        
                        # [优先级2] 若SSE还没数据（刚启动），尝试从程序1(5000端口)获取
                        # [2026-12-17] Optarb 5000 已停用，OPTARB_FUTURES_ENDPOINT_ENABLED=False 时整体跳过
                        if OPTARB_FUTURES_ENDPOINT_ENABLED and (ag_future_price <= 0 or settlement_price <= 0):
                            try:
                                r = requests.get("http://127.0.0.1:5000/api/futures", timeout=1.0)
                                if r.status_code == 200:
                                    f_data = r.json()
                                    ag0 = f_data.get('AG0', {})
                                    ag_future_price = float(ag0.get('price', 0))
                                    settlement_price = float(ag0.get('settlement', 0))
                                    vwap = float(ag0.get('vwap', 0))
                            except BaseException as e:
                                silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)
                        
                        # [优先级3] 降级：新浪 nf_AG0 接口补充
                        if ag_future_price <= 0 or settlement_price <= 0:
                            try:
                                # [Plan C] 合并批量新浪：nf_AG0 走缓存，不再独立节流
                                from arbcore.utils.sina_cache import get_sina_quotes
                                _raw_map = {'nf_AG0': _sina_snap('nf_AG0')}
                                raw = _raw_map.get('nf_AG0')
                                if raw:
                                    parts = raw.split(',')
                                    if len(parts) >= 11:
                                        ag_future_price = float(parts[8])   # 最新价
                                        settlement_price = float(parts[10])  # 昨结算价
                                        # [AI-2026-10-15 FIX] 新浪 nf_AG0 实时格式中 parts[9] 恒为 0、
                                        # parts[28] 也会随档位漂移为 0；改用稳健扫描提取均价，
                                        # 否则 SSE/程序1 失效时 161226 官方估值/当日VWAP 也空白。
                                        vwap = _extract_sina_vwap(parts)
                            except BaseException as e:
                                silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)

                        # [AI-2026-08-31 东哥铁律] 删除原"优先级4：DB最新收盘价兜底实时价"。
                        # 历史收盘价不是实时价，拿它顶实时价=用旧值掩盖缺失（兜底），违反第一原则。
                        # SSE / 程序1 / 新浪三路真源都拿不到 → 实时价就是没有，rt_val / static_val 留空。

                        # [AI-2026-08-03] 实时链路(SSE/新浪)未给出 AG0 昨结算价 → 切 DB 备用源（真值，非兜底）。
                        # [AI-2026-08-31] futures_daily.settle_price 语义 = **该 date 当天**的官方结算价，
                        #   "昨结算价" = 上一交易日的结算价，故必须精确取 `date = prev_td`；
                        #   该日没有就是没有（铁律：绝不向更早日期回溯、绝不用旧值顶替）。
                        if settlement_price <= 0:
                            try:
                                from arbcore.utils.market_calendar import get_previous_trading_day
                                _prev_td = get_previous_trading_day().strftime('%Y-%m-%d')
                                _conn = self.db._get_conn()
                                _row = _conn.execute(
                                    "SELECT settle_price FROM futures_daily WHERE symbol='AG0' "
                                    "AND date=? AND settle_price>0",
                                    (_prev_td,)
                                ).fetchone()
                                if _row and _row[0] and float(_row[0]) > 0:
                                    settlement_price = float(_row[0])
                                    logger.debug(f"[{code}] AG0 昨结算价实时源缺失，改用DB备用源={settlement_price}（上一交易日 {_prev_td}）")
                                else:
                                    logger.debug(f"[{code}] AG0 昨结算价：实时源缺失且DB无 {_prev_td} 结算价，按铁律留空")
                            except Exception as _e:
                                logger.debug(f"[{code}] AG0 昨结算价DB备用源读取失败: {_e}")

                        # [2026-07-30 FIX → 2026-09-04 修正] 非交易时段丢弃"实时成交价"与"VWAP"，
                        # 避免陈旧实时价/午间 VWAP 被当实时展示；但**保留"昨结算价"(settlement_price)**——
                        # 昨结算价 = 上一交易日官方结算，跨交易时段恒定不变，东哥要求主看板始终展示。
                        # （rt_val 依赖实时成交价、static_val/si_val 依赖 VWAP，休市时仍留空，符合设计）
                        # [AI-2026-10-12 东哥拍板] 日盘 9:00-15:00 内的间隙（午休/小节休息）不丢弃：
                        # 此时新浪 nf_AG0 返回的是当日上一节真实收盘/VWAP（非隔夜陈旧值），主看板
                        # 应显示上午数据；15:00 后仍丢弃走盘后官方收盘分支（futures_daily 16:36 前
                        # 显 '-' 等待数据，无兜底）。
                        if not _ag_session_open and not _in_day_session_window():
                            logger.debug(f"[{code}] SHFE 当前休市，丢弃 AG0 实时成交价/VWAP(最新价={ag_future_price}/VWAP={vwap})，"
                                         f"保留昨结算价={settlement_price}")
                            ag_future_price, vwap = 0.0, 0.0

                        nav_home = float(metrics.get('nav', 0))
                        # [AI-2026-09-04] 昨结算价独立展示：只要取到真值(>0)就写 ag0_settlement，与是否交易时段无关
                        if settlement_price > 0:
                            metrics['ag0_settlement'] = settlement_price

                        # [AI-2026-10-09 东哥点名修复] 盘中实时价会被收盘后 rt_freeze 冻结成 15:00 快照
                        # （快照取的是一盘中时点 AG0 价 ≈14700，非官方收盘 14717），参考估值因此停在前一日
                        # 盘中值 1.6589，而非期望的官方收盘口径 1.6609（= NAV × AG0今收14717/昨结算14589）。
                        # 与「现价」方案A 同源原则：休市后参考估值也用官方收盘，而非陈旧盘中价。
                        # 这里在休市（盘后）且拿不到实时价时，改从 futures_daily 读当日官方收盘+今日结算，
                        # 用「官方收盘价」当 rt_val 分子、「今日结算价」当 static_val 分子重算两条估值。
                        if (not _ag_session_open and ag_future_price <= 0
                                and nav_home > 0 and settlement_price > 0):
                            try:
                                _conn_c = self.db._get_conn()
                                try:
                                    _today = datetime.now().strftime('%Y-%m-%d')
                                    _rd = _conn_c.execute(
                                        "SELECT close_price, settle_price FROM futures_daily "
                                        "WHERE symbol='AG0' AND date=? AND close_price>0 "
                                        "AND settle_price>0", (_today,)
                                    ).fetchone()
                                    # [AI-2026-10-11 东哥口径] 今日无官方收盘行（周末/节假日）→ 回退
                                    #   最近一个已收盘交易日的官方收盘/结算（futures_daily 最新一行 ≤ 今日），
                                    #   使"收盘后"的参考估值 / 实时成交价照常展示（分子用实盘价）。
                                    #   仅当今日非期货交易日时启用，避开交易日上午/傍晚入库前窗口误取旧值。
                                    _rd_fallback = False
                                    if not _rd:
                                        from arbcore.utils.market_calendar import is_trading_day as _cal_td
                                        if not _cal_td('A_SHARE', datetime.now().date()):
                                            _rd = _conn_c.execute(
                                                "SELECT close_price, settle_price, date FROM futures_daily "
                                                "WHERE symbol='AG0' AND date<=? AND close_price>0 "
                                                "AND settle_price>0 ORDER BY date DESC LIMIT 1", (_today,)
                                            ).fetchone()
                                            if _rd and _futures_row_stale(_rd[2]):
                                                _rd = None  # [AI-2026-11-21] >3交易日旧行拒绝顶替
                                            if _rd:
                                                _rd_fallback = True
                                    # 盘后官方收盘口径：rt_val 分子=官方收盘、static_val 分子=官方结算
                                    if _rd:
                                        # [AI-2026-11-29] 止血：回退行(非当日)把数据截止日透传给前端，
                                        # 前端商品 TAB 估值列标注「截至 MM-DD」，杜绝静默拿旧行当今日算
                                        # （11-27 事故：AG0 缺当日行，11-26 旧行被当今日 → 估值荒谬）。
                                        if _rd_fallback:
                                            metrics['ag0_asof'] = str(_rd[2])[:10]
                                        _close, _settle = float(_rd[0]), float(_rd[1])
                                        # [AI-2026-11-21] 分母校正：新浪「昨结算」在休市日会滚动到
                                        # 回退行同日 settle（周六 parts[10]=周五 settle），与分子同日
                                        # → 比值恒 1、static_val 退化为 NAV。改为取回退行 date 的
                                        # 上一交易日结算价做分母（= 公式本义 settle(D)/settle(D-1)）。
                                        _denom = settlement_price
                                        try:
                                            from arbcore.utils.market_calendar import get_previous_trading_day as _gptd
                                            from datetime import date as _date_cls
                                            _rd_d = _date_cls.fromisoformat(str(_rd[2])[:10])
                                            _prev_rd = _gptd(_rd_d).strftime('%Y-%m-%d')
                                            _pr = _conn_c.execute(
                                                "SELECT settle_price FROM futures_daily "
                                                "WHERE symbol='AG0' AND date=? AND settle_price>0",
                                                (_prev_rd,)
                                            ).fetchone()
                                            if _pr and float(_pr[0]) > 0:
                                                _denom = float(_pr[0])
                                        except Exception as e:
                                            silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)
                                        _rt = nav_home * (_close / _denom)
                                        metrics['rt_val'] = round(_rt, 4)
                                        if metrics.get('lof_ask1'):
                                            metrics['rt_premium'] = round((metrics['lof_ask1'] / _rt - 1) * 100, 3)
                                        metrics['static_val'] = round(nav_home * (_settle / _denom), 4)
                                        # [AI-2026-10-11 东哥口径] 「实时成交价」列收盘后显示"实盘价"（官方收盘）
                                        metrics['ag0_price'] = _close
                                        metrics['ag0_close'] = _close
                                        # [AI-2026-10-11 东哥要求] 「当日VWAP(结算价)」列：休市时=当日官方结算价
                                        metrics['ag0_vwap'] = _settle
                                        logger.debug(f"[{code}] 盘后官方收盘口径 rt_val={metrics['rt_val']} "
                                                     f"(AG0官方收盘={_close}) static_val={metrics['static_val']} "
                                                     f"(AG0今日结算={_settle})")
                                finally:
                                    _conn_c.close()
                            except Exception as _e:
                                logger.debug(f"[{code}] 盘后官方收盘估值计算失败: {_e}")

                        if ag_future_price > 0 and settlement_price > 0 and nav_home > 0:
                            # 🚀 为了让前端展示 AG0 盘口数据（仅实时成交价，休市时为空白）
                            metrics['ag0_price'] = ag_future_price

                            # 参考估值 (rt_val) = 昨天净值 * (实时成交价 / 昨结算价)
                            rt_val = nav_home * (ag_future_price / settlement_price)
                            metrics['rt_val'] = round(rt_val, 4)
                            if metrics.get('lof_ask1'):
                                metrics['rt_premium'] = round((metrics['lof_ask1'] / rt_val - 1) * 100, 3)

                            # 🚀 官方估值 (static_val) = 昨天净值 × (今日结算价 / 昨结算价)
                            # [AI-2026-10-09 东哥拍板口径] 分母=昨结算(parts[10])，分子=今日结算价：
                            #   盘中 = VWAP(parts[9] 动态结算均价，今日结算价的盘中替身)；
                            #   盘后(>=15:00) parts[9] 即当日官方结算价。
                            # 所以分子直接用 vwap(=parts[9])，盘前/盘中/盘后同一公式，无需分时段。
                            # [AI-2026-08-21] 严禁 fallback 到 NAV：VWAP 缺失即无官方估值，留 None。
                            if vwap > 0 and settlement_price > 0:
                                metrics['static_val'] = round(nav_home * (vwap / settlement_price), 4)
                                # [AI-2026-10-11 东哥要求] 「当日VWAP(结算价)」列：盘中=VWAP动态结算均价
                                metrics['ag0_vwap'] = vwap
                            else:
                                metrics['static_val'] = None

                        # [SI 实时估值] 基于 COMEX 白银期货的实时估值（和 Woody GetRealtimeNetValue 一致）
                        # [AI-2026-12-06 修复] 解绑 _ag_session_open 守卫：
                        #   SI 估值 = NAV × (SI折算RMB / AG0昨结算)，分子是 COMEX SI（近乎 24h 交易），
                        #   分母是【昨结算价】（静态真值，休市也保留，见 2339 行 ag0_settlement）。
                        #   它【不依赖 AG0 实时价】，因此不应被 SHFE 交易时段守卫挡掉——Woody 在周末/
                        #   盘后照样算出 1.12（其截图 16:59 的 SI 估值），本程序此前用 _ag_session_open
                        #   一刀切，导致午休/盘后/周末 si_val 恒 '-'，与 Woody 不一致，是"一直算不出"的主因。
                        #   新守卫：只要拿到昨结算真值(>0)就算；拿不到则 get_si_based_valuation 内部
                        #   仍以 ag0_prev_settle<=0 拒绝，绝不静默用旧值兜底（东哥第一原则）。
                        if settlement_price > 0 and self.market_data_service:
                            try:
                                si_result = self.market_data_service.get_si_based_valuation(
                                    nav_t1=nav_home,
                                    calibration_factor=1.0,
                                    position=float(fund.get('pos_ratio') or 0.95),
                                    ag0_prev_settle=settlement_price,
                                    ag0_realtime=ag_future_price,
                                    sina_quotes=_SINA_SNAP  # [2026-12-18] 本轮预取快照，避免循环内撞 3s 锁
                                )
                                if si_result and si_result.get('nav') and si_result['nav'] > 0:
                                    metrics['si_val'] = si_result['nav']
                                    # [AI-2026-08-21 FIX] si_premium 改由下方实时溢价三件套用 realtime_price 统一重算
                            except Exception as e:
                                logger.debug(f"[161226] SI 实时估值失败: {e}")
                                metrics['si_val'] = None
                                metrics['si_premium'] = None

                    # [AI-2026-10-09] 159985 豆粕ETF华夏：大商所豆粕期货 M（新浪 nf_M0 豆粕连续）驱动。
                    # 与 161226 白银对称：实时价/昨结算/VWAP 全部走新浪 nf_M0 单通道（东财 SSE/push2 对
                    # 大商所 M 取不到，不强行加 SSE）。休市时段守卫：不采信实时成交价/VWAP（丢弃），
                    # 但保留昨结算价（m0_settlement 独立展示，东哥要求）。估值口径与 161226 完全一致
                    # （对齐文档 010 §3.2 / §4.8，东哥 10-09 拍板）：
                    #   参考估值 rt_val     = nav(T-1) × (M实时价 / M昨结算)
                    #   官方估值 static_val  = nav(T-1) × (M今日结算价 / M昨结算)
                    #     分母=M昨结算(parts[10])；分子=M今日结算价，盘中用 VWAP(parts[9]) 替身、
                    #     盘后 parts[9] 即官方结算价 —— 盘前/盘中/盘后同一公式，分子直接取 m_vwap。
                    if code == '159985' and trading_day:
                        from arbcore.utils.market_calendar import is_dce_open, get_previous_trading_day
                        from arbcore.utils.sina_cache import get_sina_quotes
                        _m_session_open = is_dce_open()
                        m_future_price, m_settlement, m_vwap = 0.0, 0.0, 0.0

                        # [优先级1] 本程序自带的东财SSE长连接阅读器（结构对齐 ag0 白银块）。
                        # 东财 SSE 仅订阅沪银(113_agm_qt)，大商所 M0 无对应 SSE 通道
                        # （所有候选 URL 实测均返回空），故 m0_* 当前恒为 0；接入大商所 SSE 后此优先级自动生效。
                        if _sse_reader.m0_price > 0 and _sse_reader.m0_settlement > 0:
                            m_future_price = _sse_reader.m0_price
                            m_settlement   = _sse_reader.m0_settlement
                            m_vwap         = _sse_reader.m0_vwap

                        # [优先级2] 若SSE还没数据（刚启动/无通道），尝试从程序1(5000端口)获取
                        # [2026-12-17] Optarb 5000 已停用，OPTARB_FUTURES_ENDPOINT_ENABLED=False 时整体跳过
                        if OPTARB_FUTURES_ENDPOINT_ENABLED and (m_future_price <= 0 or m_settlement <= 0):
                            try:
                                import requests
                                r = requests.get("http://127.0.0.1:5000/api/futures", timeout=1.0)
                                if r.status_code == 200:
                                    f_data = r.json()
                                    m0 = f_data.get('M0', {})
                                    m_future_price = float(m0.get('price', 0))
                                    m_settlement   = float(m0.get('settlement', 0))
                                    m_vwap         = float(m0.get('vwap', 0))
                            except BaseException as e:
                                silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)

                        # [优先级3] 降级：新浪 nf_M0 接口补充（稳健提取均价，避免 parts[9]/parts[28] 漂移为0）
                        if m_future_price <= 0 or m_settlement <= 0:
                            try:
                                _raw_map = {'nf_M0': _sina_snap('nf_M0')}
                                _raw = _raw_map.get('nf_M0')
                                if _raw:
                                    _p = _raw.split(',')
                                    if len(_p) >= 11:
                                        m_future_price = float(_p[8])     # 最新价
                                        m_settlement   = float(_p[10])    # 昨结算价（上一交易日官方结算）
                                        # [AI-2026-10-15 FIX] 新浪 nf_M0 均价位置漂移（parts[9]=0、parts[28] 有时也=0），
                                        # 改用稳健扫描提取，与 161226 ag0 块完全同逻辑。
                                        m_vwap         = _extract_sina_vwap(_p)  # 动态结算均价(今均价)
                            except Exception as _e:
                                logger.debug(f"[159985] 新浪 nf_M0 读取失败: {_e}")
                        # 实时链路未给昨结算价 → 切 DB 备用源（futures_daily symbol='M0'，上一交易日）
                        if m_settlement <= 0:
                            try:
                                _prev_td = get_previous_trading_day().strftime('%Y-%m-%d')
                                _row = self.db._get_conn().execute(
                                    "SELECT settle_price FROM futures_daily WHERE symbol='M0' "
                                    "AND date=? AND settle_price>0", (_prev_td,)).fetchone()
                                if _row and _row[0] and float(_row[0]) > 0:
                                    m_settlement = float(_row[0])
                                    logger.debug(f"[159985] M0 昨结算实时源缺失，改用DB={m_settlement}（{_prev_td}）")
                            except Exception as _e:
                                logger.debug(f"[159985] M0 昨结算 DB 备用源读取失败: {_e}")
                        # 休市时段：丢弃实时成交价/VWAP，保留昨结算价
                        # [AI-2026-10-12 东哥拍板] 日盘 9:00-15:00 内间隙（午休/小节休息）不丢弃：
                        # 新浪 nf_M0 返回当日上一节真实收盘/VWAP（非隔夜陈旧值），主看板显示上午数据；
                        # 15:00 后仍丢弃走盘后官方收盘分支（futures_daily 16:36 前显 '-' 等待数据）。
                        if not _m_session_open and not _in_day_session_window() and m_settlement > 0:
                            m_future_price, m_vwap = 0.0, 0.0
                        nav_home = float(metrics.get('nav', 0))
                        if m_settlement > 0:
                            metrics['m0_settlement'] = m_settlement   # 驱动列：M0 昨结算价（独立展示）
                        if m_future_price > 0 and m_settlement > 0 and nav_home > 0:
                            metrics['m0_price'] = m_future_price
                            _rt = nav_home * (m_future_price / m_settlement)
                            metrics['rt_val'] = round(_rt, 4)
                            if metrics.get('lof_ask1'):
                                metrics['rt_premium'] = round((metrics['lof_ask1'] / _rt - 1) * 100, 3)
                        # ── 官方估值 static_val（与 161226 对称，东哥 10-09 拍板）──
                        # 分母 = M 昨结算(parts[10])；分子 = M 今日结算价（盘中用 VWAP parts[9] 替身，
                        # 盘后 parts[9] 即官方结算价）。盘前/盘中/盘后同一公式，分子直接取 m_vwap。
                        # [AI-2026-10-11 东哥报缺] 仅在 M0 交易时段内覆盖 static_val：休市时 m_vwap 已被
                        #   上方守卫置 0，若仍走 else→None 会把库里 step12 写好的官方结算估值清空
                        #   ——豆粕「官方估值」整夜/周末恒显示 '-' 的根因。对齐 161226：休市不覆盖。
                        # [AI-2026-10-12 东哥拍板] 日盘内间隙（午休）m_vwap 已保留上午真实 VWAP，
                        #   同样进入覆盖（m_vwap>0 守卫防 sina 缺数据时 else→None 误清官方估值，10-11 修复不回归）。
                        if _m_session_open or (_in_day_session_window() and m_vwap > 0):
                            if m_vwap > 0 and m_settlement > 0 and nav_home > 0:
                                metrics['static_val'] = round(nav_home * (m_vwap / m_settlement), 4)
                                # [AI-2026-10-11 东哥要求] 「当日VWAP(结算价)」列：盘中=VWAP动态结算均价
                                metrics['m0_vwap'] = m_vwap
                            else:
                                metrics['static_val'] = None

                        # [AI-2026-10-09] 159985 M0 盘后官方收盘口径（与 161226 AG0 分支对称，
                        # 模板=fund_service.py 1943-1975）：盘中实时价会被收盘后收敛丢弃（休市守卫
                        # 置 0），此时若 futures_daily 已落当日 M0 官方收盘+结算（16:36 才入库，
                        # 之前查询 no-op → 前端"等待数据"，无兜底），改用官方收盘当 rt_val 分子、
                        # 官方结算当 static_val 分子重算两条估值，并写 m0_close 供前端展示。
                        if (not _m_session_open and m_future_price <= 0
                                and nav_home > 0 and m_settlement > 0):
                            try:
                                _conn_m = self.db._get_conn()
                                try:
                                    _today = datetime.now().strftime('%Y-%m-%d')
                                    _rdm = _conn_m.execute(
                                        "SELECT close_price, settle_price FROM futures_daily "
                                        "WHERE symbol='M0' AND date=? AND close_price>0 "
                                        "AND settle_price>0", (_today,)
                                    ).fetchone()
                                    # [AI-2026-10-11 东哥口径] 与 161226 对称：今日无官方收盘行（周末/节假日）
                                    #   → 回退最近一个已收盘交易日的官方收盘/结算（最新一行 ≤ 今日）。
                                    _rdm_fallback = False
                                    if not _rdm:
                                        from arbcore.utils.market_calendar import is_trading_day as _cal_td
                                        if not _cal_td('A_SHARE', datetime.now().date()):
                                            _rdm = _conn_m.execute(
                                                "SELECT close_price, settle_price, date FROM futures_daily "
                                                "WHERE symbol='M0' AND date<=? AND close_price>0 "
                                                "AND settle_price>0 ORDER BY date DESC LIMIT 1", (_today,)
                                            ).fetchone()
                                            if _rdm and _futures_row_stale(_rdm[2]):
                                                _rdm = None  # [AI-2026-11-21] >3交易日旧行拒绝顶替
                                            if _rdm:
                                                _rdm_fallback = True
                                    # 盘后官方收盘口径：rt_val 分子=官方收盘、static_val 分子=官方结算
                                    if _rdm:
                                        # [AI-2026-11-29] 与 AG0 对称：回退行透传数据截止日给前端标注
                                        if _rdm_fallback:
                                            metrics['m0_asof'] = str(_rdm[2])[:10]
                                        _m_close, _m_settle = float(_rdm[0]), float(_rdm[1])
                                        # [AI-2026-11-21] 与 AG0 对称：分母用回退行上一交易日结算价
                                        _denom_m = m_settlement
                                        try:
                                            from arbcore.utils.market_calendar import get_previous_trading_day as _gptd
                                            from datetime import date as _date_cls
                                            _rdm_d = _date_cls.fromisoformat(str(_rdm[2])[:10])
                                            _prev_rdm = _gptd(_rdm_d).strftime('%Y-%m-%d')
                                            _prm = _conn_m.execute(
                                                "SELECT settle_price FROM futures_daily "
                                                "WHERE symbol='M0' AND date=? AND settle_price>0",
                                                (_prev_rdm,)
                                            ).fetchone()
                                            if _prm and float(_prm[0]) > 0:
                                                _denom_m = float(_prm[0])
                                        except Exception as e:
                                            silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)
                                        _rt_m = nav_home * (_m_close / _denom_m)
                                        metrics['rt_val'] = round(_rt_m, 4)
                                        if metrics.get('lof_ask1'):
                                            metrics['rt_premium'] = round((metrics['lof_ask1'] / _rt_m - 1) * 100, 3)
                                        metrics['static_val'] = round(nav_home * (_m_settle / _denom_m), 4)
                                        # [AI-2026-10-11 东哥口径] 「实时成交价」列收盘后显示"实盘价"（官方收盘）
                                        metrics['m0_price'] = _m_close
                                        metrics['m0_close'] = _m_close
                                        # [AI-2026-10-11 东哥要求] 「当日VWAP(结算价)」列：休市时=当日官方结算价
                                        metrics['m0_vwap'] = _m_settle
                                        logger.debug(f"[{code}] 盘后官方收盘口径 rt_val={metrics['rt_val']} "
                                                     f"(M0官方收盘={_m_close}) static_val={metrics['static_val']} "
                                                     f"(M0今日结算={_m_settle})")
                                finally:
                                    _conn_m.close()
                            except Exception as _em:
                                logger.debug(f"[{code}] 盘后官方收盘估值计算失败: {_em}")

                    # 3.2 【普通国内LOF/QDII亚洲极速估值】 - 仅对无权重篮子且无trade_etf的基金使用简化指数估值
                    # [AI-2026-07-20] 有 YAML trade_etf（如161125→SPY, 161130→QQQ）的基金跳过指数估值，走3.3 ETF实时估值
                    rel_idx = fund.get('related_index', '')
                    idx_category, _ = _classify_index_symbol(rel_idx)
                    is_us_etf = (idx_category == 'skip')  # 美股ETF在_classify_index_symbol中返回'skip'
                    # [AI-2026-09-11] 指数价(index_close)独立赋值：不再受 rt_val 是否已算的限制。
                    # 此前 QDII日本等指数ETF 的 rt_val 先被篮子/SI/trade_etf 路径算出，导致下方 3.2 块被
                    # `not metrics.get('rt_val')` 跳过，index_close 永不赋值 → 主面板「指数价」恒为空白。
                    if rel_idx and rel_idx != '-':
                        idx_data = index_changes_map.get(rel_idx)
                        if idx_data is not None and isinstance(idx_data, dict):
                            metrics['index_close'] = idx_data.get('price', 0.0)
                            metrics['index_pct'] = idx_data.get('pct', 0.0)
                        else:
                            # [FIX] 无实时数据时设置为0，前端统一显示 '-'
                            # 注：index_changes_map 中找不到该指数，可能原因：
                            # 1. index_history 表没有该指数数据
                            # 2. related_index 字段值为文本描述而非代码
                            # 3. 数据源异常
                            metrics['index_pct'] = 0.0
                            metrics['index_close'] = 0.0
                    # 3.2 【普通国内LOF/QDII亚洲极速估值】 - 仅对无权重篮子且无trade_etf的基金使用简化指数估值
                    # [AI-2026-09-11] rt_val 计算与 index_close 解耦：此处仅在 rt_val 尚未算出且指数源可用时补算。
                    if not metrics.get('rt_val') and code not in funds_with_basket and not is_us_etf and not _trade_etf_of(code) and rel_idx and rel_idx != '-' and trading_day:
                        nav_home = float(metrics.get('nav', 0))
                        if nav_home > 0:
                            idx_data = index_changes_map.get(rel_idx)
                            # [2026-12-06 东哥拍板] 数据驱动守卫：DB 备用源拿到的涨跌幅必须**是今天的**。
                            # 周末/节假日 latest=上周五收盘、prev=上周四收盘 ⇒ pct 是上周五的涨跌幅，
                            # 而 nav_home 也是上周五净值（已含那天的涨跌）⇒ 乘一遍就是双算。
                            # 实证：513800 周日 1.7686×(1−0.95×1.73%) = 1.7395，溢价由 −0.20% 翻成 +1.15%。
                            # 只有「收盘日 == 今天」才允许参与实时估值；否则 rt_val 留空（前端显 '-'）。
                            if isinstance(idx_data, dict) and idx_data.get('src') == 'db_backup':
                                _idx_d = str(idx_data.get('date') or '')[:10]
                                if _idx_d != datetime.now().strftime('%Y-%m-%d'):
                                    logger.debug(f"[{code}] 指数 {rel_idx} 备用源收盘日 {_idx_d or '-'} 非今日，"
                                                 f"不参与实时估值（避免把上一交易日的涨跌再乘一遍）")
                                    idx_data = None
                            if idx_data is not None and isinstance(idx_data, dict):
                                pct = idx_data.get('pct', 0.0)
                                # [V10.15] pct!=0：用实时涨跌幅计算 rt_val
                                # pct==0：指数未变化（收盘后/非交易日/平盘）→ rt_val=最新净值
                                pos = float(fund.get('pos_ratio') or 0.95)
                                rt_val = nav_home * (1.0 + pos * (pct / 100.0))
                                metrics['rt_val'] = round(rt_val, 4)
                                if metrics.get('lof_ask1'):
                                    metrics['rt_premium'] = round((metrics['lof_ask1'] / rt_val - 1) * 100, 3)

                    # 3.3 【美股原油/黄金等高价值一篮子基金】 - 保持原有基于 lof_config.yaml 的矩阵公式推演
                    calculator = self._get_calculator() if not metrics.get('rt_val') else None
                    if calculator:
                        # 获取基金配置(动态从数据库构建，彻底废弃 yaml)
                        # [AI-2026-07-20] trade_etf 优先从 YAML 取（SPY/QQQ），YAML 无值时降级用 related_index（.INX）
                        yaml_trade_etf = _trade_etf_of(code)  # [2026-11-26] DB 权威，YAML 兜底
                        resolved_trade_etf = yaml_trade_etf or _normalize_empty_symbol(fund.get('related_index', ''))
                        fund_cfg = {
                            "code": code,
                            "trade_etf": resolved_trade_etf,
                            "holdings": {"equity_ratio": float(fund.get('pos_ratio') or 0.95) * 100},
                            "trade_future": "CL" if "原油" in str(fund.get('fund_name')) else ("GC" if "金" in str(fund.get('fund_name')) else ("AG0" if "白银" in str(fund.get('fund_name')) else ""))
                        }
                        try:
                            basket_df = pd.read_sql("SELECT underlying_symbol as symbol, weight FROM fund_basket_weights WHERE fund_code=? AND date = (SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?)", conn, params=(code, code))
                            if not basket_df.empty:
                                fund_cfg["valuation_portfolio"] = basket_df.to_dict('records')
                            else:
                                # [AI-2026-07-20] valuation_portfolio 优先从 YAML 加载（数据库无此列），再降级到 hedging_portfolio
                                yaml_portfolio = _YAML_VALUATION_PORTFOLIO.get(code) or fund.get('valuation_portfolio') or fund.get('hedging_portfolio')
                                if yaml_portfolio:
                                    fund_cfg["valuation_portfolio"] = yaml_portfolio
                        except BaseException as e:
                            silent_failures.note('services.fund.dashboard_aggregator.get_unified_dashboard_data', e)
                        
                        if fund_cfg and trading_day:
                            # 获取最新汇率
                            current_fx = None
                            try:
                                # [V10.1] 汇率当天不变，直接读内存
                                _ensure_daily_snapshot(conn)
                                # [AI-2026-07-23] QDII日本基金使用日元中间价
                                if code in EUR_FUND_CODES:
                                    current_fx = _daily_snapshot.get('eur_cny_mid')
                                    if not current_fx or current_fx <= 0:
                                        logger.warning(f"[{code}] eur_cny_mid 不可用，跳过实时估值")
                                elif category == 'QDII日本':
                                    current_fx = _daily_snapshot.get('jpy_cny_mid')
                                    if not current_fx or current_fx <= 0:
                                        logger.warning(f"[{code}] jpy_cny_mid 不可用，跳过实时估值")
                                else:
                                    current_fx = _daily_snapshot.get('usd_cny_mid')
                                # [V11.0] 在岸价基金：用快照里的在岸价（启动时已从新浪加载）
                                if code in _FUNDS_WITH_SPOT_RATE:
                                    spot_col = 'eur_cny_spot' if code in EUR_FUND_CODES else 'usd_cny_spot'
                                    spot_fx = get_live_spot_fx(spot_col) or 0
                                    if spot_fx > 0:
                                        current_fx = spot_fx
                                        logger.debug(f"[{code}] 使用快照在岸价: {spot_fx}")
                                    else:
                                        current_fx = 0  # 在岸价不可用，禁止用中间价兜底
                                        logger.warning(f"[{code}] 快照在岸价为空，跳过估值")
                            except Exception as e:
                                logger.warning(f"[{code}] 获取快照汇率失败: {e}")
                            
                            # [AI-2026-07-06] 篮子基金ETF行情缺失标记（INDA低流动性场景专用）
                            _basket_missing_etf = False
                            if current_fx and current_fx > 0:
                                # 获取实时 ETF 价格
                                current_etfs = {}
                                # [2026-12-14 东哥拍板 C] 统计篮子里用 ask 兜底的成分数（EARLY 单边卖盘）。
                                #   >0 则本只基金 rt_val 含 ask 口径，透传前端显示「ask」小字。
                                _ask_fallback_count = 0
                                # [2026-12-16 东哥拍板] 统计用 last(成交价) 兜底的成分数：夜盘流动性差、
                                #   富途/IB 无 bid 无 ask 时才退成交价。>0 则前端在估值旁标「last」，
                                #   一眼看出该 rt_val 是成交价口径（非盘口 bid），避免误判。
                                _last_fallback_count = 0
                                if self.market_data_service:
                                    portfolio = fund_cfg.get('valuation_portfolio', [])
                                    from arbcore.utils.market_calendar import symbol_to_exchange, is_trading_day
                                    now_dt = datetime.now()
                                    required_bases = set()
                                    for item in portfolio:
                                        raw_sym = item.get('symbol', '')
                                        sym_base = raw_sym.replace('^', '')
                                        # 去掉地区后缀，得到基础代码 USO/GLD
                                        has_suffix = False
                                        for suffix in ['-EU', '-JP', '-HK']:
                                            if sym_base.endswith(suffix):
                                                sym_base = sym_base[:-len(suffix)]
                                                has_suffix = True
                                                break
                                        required_bases.add(sym_base)
                                        # [AI-2026-07-07] 检查该组件对应的交易所今天是否开市
                                        # 有后缀的 → 查对应的区域交易所；无后缀的 → 美股(NYSE)
                                        ex = symbol_to_exchange(raw_sym)
                                        if ex and not is_trading_day(ex, now_dt.date()):
                                            logger.debug(f"[{code}] 跳过 {raw_sym}（{ex} 今日休市）")
                                            continue
                                        # [B1-2026-08-26] 优先复用预取的篮子成分价（已含新浪期货路径），绝不再触发新浪请求
                                        # [FIX-2026-09-23] 篮子成分可能含 woody 合成对冲符号(如 znb_DAX/znb_NKY)或未在
                                        # lof_config.yaml 声明的 symbol，get_realtime_quote 会因路由 KeyError 抛异常。
                                        # 此处容错：单个成分取价失败 → 记 WARNING 并跳过该成分(已加入 required_bases 但不进
                                        # current_etfs → 触发下方 _basket_missing_etf → 实时值干净为 None)，绝不让单只成分
                                        # 拖垮整只基金实时估值、更绝不回落到陈旧采样值兜底(见 2062 行 stale 分支)。
                                        # [AI-2026-12-16 方案A] 只读预取缓存，miss 不再同步撞新浪节流锁。
                                        #   篮子成分（含 ^GLD-EU 归一化后的 GLD）已在 _prefetch_symbols 内并发取过；
                                        #   真 miss = 该源无价，跳过成分 → _basket_missing_etf → rt_val 保持 None（宁缺毋假）。
                                        try:
                                            q = quotes_dict.get(sym_base)
                                        except Exception as e:
                                            # [FIX-2026-09-23] 路由 KeyError（symbol 未在 symbol_sources 声明，
                                            # 如 woody 合成对冲符号 znb_DAX/znb_NKY）= 设计内预期：该成分本就不参与
                                            # 实时估值（东哥拍板实时值静默显 '-'），降级为 debug 不刷 WARNING。
                                            # 其他真实异常（网络/行情源故障）仍记 WARNING，避免掩盖真实故障。
                                            if isinstance(e, KeyError) or ('未在' in str(e) and 'symbol_sources' in str(e)):
                                                logger.debug(f"[{code}] 篮子成分 {sym_base} 未声明数据源(合成/对冲符号)，跳过该成分: {e}")
                                            else:
                                                logger.warning(f"[{code}] 篮子成分 {sym_base} 实时价获取失败，跳过该成分: {e}")
                                            continue
                                        # [AI-2026-07-20] 实时估值必须用买一价 bid，禁止用成交价 price（见 AGENTS.md 7.3.4）
                                        # [AI-2026-08-17] A股源 bid 为5档list，IB/FUTU 为标量 → 统一取买一价标量（bid[0]）
                                        if q:
                                            _q_bid = _scalar_level(q.get('bid'))
                                            _q_price = q.get('price')
                                            _q_ask = _scalar_level(q.get('ask'))
                                            if _q_bid and _q_bid > 0:
                                                current_etfs[sym_base] = _q_bid
                                            elif _q_price and _q_price > 0:
                                                # [2026-12-16 东哥拍板] 夜盘流动性差、无 bid/ask 才退成交价(last)；
                                                #   打标记供前端显示「last」，不静默当 bid 用。
                                                current_etfs[sym_base] = _q_price
                                                _last_fallback_count += 1
                                            elif _q_ask and _q_ask > 0:
                                                # [2026-12-14 东哥拍板 C] 美股 EARLY 单边卖盘（bid=0、ask>0）时
                                                #   用卖一 ask 估值，替代原先整只被门禁判缺价。打标记 rt_val_basis=ask
                                                #   透传前端显示「ask」小字，明确告知该估值口径非买一 bid，避免误导下单。
                                                current_etfs[sym_base] = _q_ask
                                                _ask_fallback_count += 1
                                    # [2026-07-30 FIX] 实时估值必须每个"去重基准标的"都有活价：
                                    # 区域后缀(^GLD-EU 等)会折叠到基础代码(GL D)取价，current_etfs 的 key 数恒等于去重基准数，
                                    # 故按"去重基准数"而非组合长度判定；否则含区域后缀的基金会因 key 数永远少于 portfolio 长度
                                    # 而误判缺价、永不显示实时估值。任一去重基准缺活价 → 视为无实时行情，保持 rt_val=None。
                                    if required_bases and len(current_etfs) < len(required_bases):
                                        _basket_missing_etf = True
                                        logger.debug(f"[{code}] 篮子组件缺活价({len(current_etfs)}/{len(required_bases)})，跳过实时估值，避免显示陈旧基准价")
                                
                                # 计算实时估值：仅当全部组件都有活价（_basket_missing_etf 未置位）才计算，
                                # 否则保持 rt_val=None → 前端显示 '-'，与实时沙盘页面一致，不把基准价当实时
                                if not _basket_missing_etf:
                                    res = calculator.calculate(fund_cfg, current_fx, current_etfs)
                                    val_res = res.get('rt_val') if res else None
                                    if val_res and val_res > 0:
                                        metrics['rt_val'] = round(val_res, 4)
                                        # [2026-12-14 东哥拍板 C] ask 兜底标记：篮子含 ask 成分才标 ask。
                                        # [2026-12-16 东哥拍板] last 兜底优先于 ask 标注——成交价口径最需警示。
                                        if _last_fallback_count > 0:
                                            metrics['rt_val_basis'] = 'last'
                                        elif _ask_fallback_count > 0:
                                            metrics['rt_val_basis'] = 'ask'
                                        # 重新计算溢价率
                                        if metrics.get('lof_ask1'):
                                            metrics['rt_premium'] = round((metrics['lof_ask1'] / metrics['rt_val'] - 1) * 100, 3)

                            # [AI-2026-07-23] QDII日本基金：用 NK 期货 + 在岸价 做实时估值（Woody 公式）
                            # [AI-2026-10-11] 按驱动指数分派：日经225(N225)→NK 期货；东证TOPIX→新浪 znb_TOPIX 现货
                            if not metrics.get('rt_val') and category == 'QDII日本':
                                try:
                                    # 获取在岸价
                                    jpy_spot = get_live_spot_fx('jpy_cny_spot') or 0
                                    # [AI-2026-07-27] T-1 基准(NAV+日元在岸价)，日经/TOPIX 共用
                                    t1_row = conn.execute("""
                                        SELECT h.date, h.nav, COALESCE(r.jpy_cny_spot, r.jpy_cny_mid) AS fx_base
                                        FROM unified_fund_history h
                                        LEFT JOIN exchange_rate r ON h.date = r.date
                                        WHERE h.fund_code = ? AND h.nav > 0 AND (r.jpy_cny_spot > 0 OR r.jpy_cny_mid > 0)
                                        ORDER BY h.date DESC LIMIT 1
                                    """, (code,)).fetchone()
                                    _jp_driver = str(fund.get('related_index') or '').strip().upper()
                                    if _jp_driver == 'TOPIX':
                                        # 东证TOPIX：新浪 znb_TOPIX 现货（[1]=现价, [9]=昨收；兜底 现价-涨跌额）
                                        from arbcore.utils.sina_cache import get_sina_quotes
                                        _raw_tp = _sina_snap('znb_TOPIX')
                                        _tp = _raw_tp.split(',') if _raw_tp else []
                                        tp_current = float(_tp[1]) if len(_tp) > 1 and _tp[1] else 0.0
                                        tp_prev = float(_tp[9]) if len(_tp) > 9 and _tp[9] else (
                                            (tp_current - float(_tp[2])) if len(_tp) > 2 and _tp[2] else 0.0)
                                        if tp_current > 0 and tp_prev > 0 and jpy_spot > 0 and t1_row and _quote_newer_than_base(
                                                _sina_field(_raw_tp, 6), t1_row[0], code, 'TOPIX'):
                                            nav_base = float(t1_row[1])
                                            fx_base = float(t1_row[2])
                                            pos = float(fund.get('pos_ratio', 0.95))
                                            rt_val = basket_valuation(
                                                nav_base, pos,
                                                [{'symbol': 'TOPIX', 'current_price': tp_current,
                                                  'base_price': tp_prev, 'weight': 1.0}],
                                                fx_base, jpy_spot, hedge=None,
                                            )
                                            if rt_val is not None:
                                                metrics['rt_val'] = round(rt_val, 4)
                                                if metrics.get('lof_ask1'):
                                                    metrics['rt_premium'] = round((metrics['lof_ask1'] / rt_val - 1) * 100, 3)
                                                logger.debug(f"[{code}] TOPIX实时估值(备用源): tp={tp_current}, jpy={jpy_spot}, rt_val={rt_val:.4f}")
                                    else:
                                        # 日经225：NK 期货实时价（hf_NK）
                                        # [AI-2026-12-16 方案A] 只读预取缓存，不再循环内撞新浪全局节流锁
                                        nk_quote = quotes_dict.get('NK')
                                        nk_price = nk_quote.get('bid') or nk_quote.get('price') if nk_quote else 0
                                        # 报价日期守卫（同主分支口径）：报价日必须严格晚于基准净值日
                                        _nk_date2 = _nk_quote_date() if nk_price > 0 else ''
                                        nk_base_row = conn.execute(
                                            "SELECT settle_price FROM futures_daily WHERE symbol='NK' AND settle_price > 0 ORDER BY date DESC LIMIT 1"
                                        ).fetchone()
                                        if (nk_price > 0 and jpy_spot > 0 and t1_row and nk_base_row
                                                and _quote_newer_than_base(_nk_date2, t1_row[0], code, 'NK')):
                                            nav_base = float(t1_row[1])
                                            fx_base = float(t1_row[2])
                                            nk_base = float(nk_base_row[0])
                                            pos = float(fund.get('pos_ratio', 0.95))
                                            rt_val = basket_valuation(
                                                nav_base, pos,
                                                [{'symbol': 'NKY', 'current_price': nk_price,
                                                  'base_price': nk_base, 'weight': 1.0}],
                                                fx_base, jpy_spot, hedge=None,
                                            )
                                            if rt_val is not None:
                                                metrics['rt_val'] = round(rt_val, 4)
                                                if metrics.get('lof_ask1'):
                                                    metrics['rt_premium'] = round((metrics['lof_ask1'] / rt_val - 1) * 100, 3)
                                                logger.debug(f"[{code}] NK实时估值(备用源): nk={nk_price}, jpy={jpy_spot}, rt_val={rt_val:.4f}")
                                except Exception as e:
                                    logger.warning(f"[{code}] 实时估值失败: {e}")

                            # [AI-2026-10-08] QDII欧洲（513080 法国CAC / 513030·159561 德国DAX）：
                            # 用欧系指数期货做实时估值。与上面的 QDII日本(NK 期货)同构 —— 把
                            # 「基准日现货收盘 17:30 的期货价(锚点) → 当前期货价」折成单组件喂 basket_valuation。
                            # 为什么必须用期货：欧洲现货(巴黎/柏林)当地 17:30 收盘，而对应期货交易到 22:00；
                            # A股盘中(北京 9:30-15:00 = 当地 3:30-9:00)现货还没开盘，只能用期货估 T 日腿。
                            # 锚点四级来源见 arbcore/fetchers/eu_futures_store.resolve_anchor
                            # （库锚点 > 1m tick > 日线结算 > boerse-frankfurt）；缺数据 → 保持 None（前端 '-'）。
                            if not metrics.get('rt_val') and code in EUR_FUND_CODES:
                                try:
                                    from arbcore.fetchers.eu_futures_store import t_day_component
                                    eur_spot = get_live_spot_fx('eur_cny_spot') or 0
                                    bd_eur = calculator.get_base_data(code)
                                    if bd_eur and eur_spot > 0:
                                        comp = t_day_component(None, code, bd_eur.get('date'))
                                        if comp:
                                            rt_val = basket_valuation(
                                                bd_eur.get('nav'), bd_eur.get('position'), [comp],
                                                bd_eur.get('exchange_rate'), float(eur_spot), hedge=None,
                                            )
                                            if rt_val is not None:
                                                metrics['rt_val'] = round(rt_val, 4)
                                                if metrics.get('lof_ask1'):
                                                    metrics['rt_premium'] = round((metrics['lof_ask1'] / rt_val - 1) * 100, 3)
                                                logger.debug(
                                                    f"[{code}] 欧系期货实时估值: {comp['symbol']} "
                                                    f"{comp['base_price']}→{comp['current_price']} "
                                                    f"(anchor_from={comp.get('anchor_from')}, "
                                                    f"delay={comp.get('delay_min')}min, base={bd_eur.get('date')}), "
                                                    f"rt_val={rt_val:.4f}")
                                except Exception as e:
                                    logger.warning(f"[{code}] 欧系期货实时估值失败: {e}")

                            # 尝试用 trade_etf 备用源 [V10.8]
                            # basket为空时（如162411的XOP），直接用 trade_etf 获取实时ETF价格做 hedge 估值
                            # 放在 current_fx 条件外，让无basket基金也能走魔法公式
                            if not metrics.get('rt_val') and trading_day:
                                trade_etf = fund_cfg.get('trade_etf', '')
                                if trade_etf and trade_etf != '-' and self.market_data_service:
                                    # [V10.9] [AI-2026-09-02 注释修正] 跳过指数类符号（HSI/HSTECH等）。
                                    # 指数实时涨跌统一走 prefetch_index_changes() 批量预取，不走个股路径。
                                    from arbcore.config.source_routing import get_symbol_source
                                    # [AI-2026-08-05] HSCHK25 等未在 symbol_sources 声明的符号会抛 KeyError
                                    # 非兜底——确实无数据源，跳过实时ETF估值，前端显示 --
                                    try:
                                        _sym_src = get_symbol_source(trade_etf)
                                    except KeyError:
                                        _sym_src = None
                                    if _sym_src in ('SINA', None):
                                        pass  # 指数/无数据源符号不加入实时行情查询
                                    else:
                                        # [AI-2026-07-20] 实时估值用买一价 bid，无 bid 时降级用成交价 price
                                        # [AI-2026-12-16 方案A] trade_etf 已纳入 _prefetch_symbols，只读缓存不撞锁
                                        try:
                                            q = quotes_dict.get(trade_etf)
                                            etf_price = 0
                                            # [AI-2026-08-17] 同 1847 模式：A股源 bid 为5档list，必须降标量为买一价，否则 q['bid']>0 抛 list>int
                                            if q:
                                                _trade_bid = _scalar_level(q.get('bid'))
                                                if _trade_bid and _trade_bid > 0:
                                                    etf_price = _trade_bid
                                                elif q.get('price') and q['price'] > 0:
                                                    etf_price = q['price']
                                            # ⬇️ 估值计算：bid/price 取到后统一加载 base_data 计算，防止 bid 分支漏算
                                            if etf_price > 0:
                                                base_data = calculator.get_base_data(code)
                                                if base_data:
                                                    b_nav = float(base_data.get('nav', 0) or 0)
                                                    b_hedge = float(base_data.get('hedge', 0) or 0)
                                                    b_position = base_data.get('position', None)
                                                    if pd.isna(b_position) or b_position is None:
                                                        b_position = float(fund.get('pos_ratio') or 0.95)
                                                    # [V11.0] 在岸价基金：用快照在岸价，不降级
                                                    if code in _FUNDS_WITH_SPOT_RATE:
                                                        spot_fx = get_live_spot_fx('usd_cny_spot') or 0
                                                        fx = spot_fx if spot_fx > 0 else 0
                                                    else:
                                                        # current_fx 可能为空，从 base_data 补充(mid真值)
                                                        fx = current_fx if (current_fx and current_fx > 0) else float(base_data.get('exchange_rate', 0) or 0)
                                                    if b_nav > 0 and b_hedge > 0 and fx > 0:
                                                        # val = nav * (1 - pos) + (etf_price * fx) / hedge
                                                        val_res = b_nav * (1.0 - b_position) + (etf_price * fx) / b_hedge
                                                        if val_res > 0:
                                                            metrics['rt_val'] = round(val_res, 4)
                                                            if metrics.get('lof_ask1'):
                                                                metrics['rt_premium'] = round((metrics['lof_ask1'] / metrics['rt_val'] - 1) * 100, 3)
                                        except Exception as e:
                                            logger.warning(f"{code} trade_etf({trade_etf}) 实时行情获取失败: {e}")
                except Exception as e:
                    import traceback
                    logger.error(f"实时计算 {code} 估值失败: {e}\n{traceback.format_exc()}")

                # [V6.1] 备用源：如果实时计算失败（例如未连行情源，或美股休市无最新价），从采样表获取最近一次的记录
                if not metrics.get('rt_val') or metrics['rt_val'] <= 0:
                    # [AI-2026-07-06] 篮子基金ETF行情缺失时跳过stale兜底（INDA等低流动性场景）
                    if _basket_missing_etf:
                        # 篮子组件缺活价：实时估值无效，保持空（前端显示 '-'），不显示陈旧基准价
                        metrics['rt_val'] = None
                        metrics['rt_premium'] = None
                    else:
                        try:
                            sample_query = "SELECT date, rt_val, premium, lof_ask1 FROM fund_intraday_quotes WHERE fund_code=? ORDER BY date DESC, time DESC LIMIT 1"
                            sample_df = pd.read_sql(sample_query, conn, params=(code,))
                            if not sample_df.empty:
                                sample_date = str(sample_df.iloc[0]['date'])
                                today_str = datetime.now().strftime('%Y-%m-%d')
                                # [2026-07-30 FIX] 仅接受"当日"采样作实时备用源，防止展示陈旧历史快照
                                # （库里曾残留 6 周前的采样，会当成"实时估值"误导用户）
                                if sample_date != today_str:
                                    logger.debug(f"[{code}] 采样表最新记录({sample_date})非当日，跳过实时备用源")
                                    metrics['rt_val'] = None
                                    metrics['rt_premium'] = None
                                else:
                                    rv = sample_df.iloc[0]['rt_val']
                                    if rv is not None and float(rv) > 0:
                                        metrics['rt_val'] = float(rv)
                                        pm = sample_df.iloc[0]['premium']
                                        metrics['rt_premium'] = float(pm) if pm is not None else 0
                                        # [2026-12-16 东哥拍板] 兜底行 lof_ask1 为空 = 该 premium 是
                                        #   收盘后无盘口、用现价(成交价)兜底算的 ⇒ 标 last，与实时路径同款红字。
                                        try:
                                            _la = sample_df.iloc[0]['lof_ask1']
                                            if pm is not None and (_la is None or pd.isna(_la) or float(_la) <= 0):
                                                metrics['rt_val_basis'] = 'last'
                                        except Exception:
                                            pass
                                    else:
                                        metrics['rt_val'] = None
                                        metrics['rt_premium'] = None
                            else:
                                metrics['rt_val'] = None
                                metrics['rt_premium'] = None
                        except Exception as e:
                            logger.error(f"从采样表获取 {code} 历史记录失败: {e}")
                            metrics['rt_val'] = None
                            metrics['rt_premium'] = None

                # 3. [V4.0] 灵魂逻辑重算 (确保静态溢价率和涨跌幅不为 0)
                cp = float(metrics.get('price') or 0)
                sv = float(metrics.get('static_val') or 0)
                _pc_raw = metrics.get('prev_close')
                pc = float(_pc_raw) if _pc_raw else None

                # [AI-2026-08-07] 缺失昨收(prev_close)时 price_change 显 None → 前端显 --，禁止用 0 掩盖
                if cp > 0 and pc is not None and pc > 0:
                    metrics['price_change'] = (cp / pc - 1) * 100
                else:
                    metrics['price_change'] = None

                # [AI-2026-08-21 FIX] static_premium 用 DB 官方收盘价(cp) 作分子，
                #   与 rt_premium 区分，避免分母错位：
                #   - static_premium = cp / static_val - 1（官方收盘 vs 官方估值）✅
                #   - rt_premium = LOF卖一 / rt_val - 1（砸单口径）✅
                #   原错误写法用 realtime_price 作 static_premium 分子，导致盘中错乱、盘后为 None。
                rt_p = metrics.get('realtime_price')
                if cp > 0 and sv > 0:
                    metrics['static_premium'] = (cp / sv - 1) * 100
                # [2026-12-06 东哥拍板·最终覆盖点] rt_premium = 砸单开仓口径：
                #   分子 = LOF卖一（吃卖一立刻买），不再用 realtime_price（腾讯最新成交价）。
                #   卖一缺失 → 保持 None（前端'-'，宁缺毋假，禁回退成交价）。
                #   si_premium 等其余列仍用 realtime_price 口径，不变。
                if metrics.get('lof_ask1') and metrics.get('rt_val') and metrics['rt_val'] > 0:
                    metrics['rt_premium'] = round((metrics['lof_ask1'] / metrics['rt_val'] - 1) * 100, 3)
                    # [2026-12-14] 口径标记：盘中=卖一砸单；盘后被 realtime_freeze 覆写为 close
                    metrics['rt_premium_basis'] = 'ask'
                # [AI-2026-12-06 修复] si_premium 实时溢价(SI) 休市空白：
                #   原写法只用 realtime_price 作分子，但周末/盘后 quotes_dict 无实时价 ⇒ realtime_price=None
                #   ⇒ si_val 虽已算出 1.0997，si_premium 仍恒 None（主看板「实时溢价(SI)」列显 '-'）。
                #   与 rt_premium 口径对齐：优先 realtime_price，缺失时回退 DB 官方收盘价 cp（price）。
                _si_p = rt_p if (rt_p and rt_p > 0) else (cp if cp > 0 else None)
                if _si_p and metrics.get('si_val') and metrics['si_val'] > 0:
                    metrics['si_premium'] = round((_si_p / metrics['si_val'] - 1) * 100, 3)

                # 4. [V4.0] 精度规范：现价3位、溢价率3位、涨跌幅2位
                # 先创建 fund_dict 用于存储基金数据
                fund_dict = fund.to_dict()
                fund_dict.update(metrics)

                # [AI-2026-08-17] rt_val 为空且基金实时估值依赖 FUTU 行情源、而本地 FUTU 未连接 →
                #   标记 rt_unavailable='FUTU'，前端主看板据此显示「未连接富途」(而非笼统 '-')，明确是源未连而非无数据。
                #   仅 futu_reader.disabled 才标记：若 FUTU 已连(如接 OpenD)但盘后无行情，rt_val=None 属正常，仍显示 '-'。
                if metrics.get('rt_val') is None and _fund_requires_futu(code, basket_symbols_by_fund, fund):
                    _fr = getattr(self.market_data_service, 'futu_reader', None)
                    if _fr is not None and getattr(_fr, 'disabled', False):
                        fund_dict['rt_unavailable'] = 'FUTU'

                # [2026-12-06 东哥拍板] 空白自解释：rt_status / rt_status_text（口径见 _rt_blank_reason）
                _rt_syms = set(basket_symbols_by_fund.get(code, set()) or ())
                _rt_te = _trade_etf_of(code)
                if _rt_te:
                    _rt_syms.add(_rt_te)
                _rt_ri = _normalize_empty_symbol(fund.get('related_index', '') if hasattr(fund, 'get') else '')
                if _rt_ri:
                    _rt_syms.add(_rt_ri)
                # [2026-12-25 东哥拍板] 交易所假日门禁（覆盖主看板全部路径）：
                #   篮子逐成分门禁只守 1956 分支，trade_etf 备用源(2145)与欧系期货(2117)
                #   无假日判据；境外法定假日全天休市时富途仍返回昨收盘口且 is_stale=False，
                #   导致昨收价冒充今日实时估值。统一按估值依赖标的所属交易所判当日休市，
                #   命中即清空 rt_val / 溢价，下方统一标 target_closed（与持仓穿透「休」同源）。
                _holiday_labels = holiday_closed_exchanges(_rt_syms)
                if _holiday_labels:
                    fund_dict['rt_val'] = None
                    fund_dict['rt_premium'] = None
                    fund_dict['si_premium'] = None
                    logger.debug(f"[{code}] 交易所假日门禁命中（{'/'.join(_holiday_labels)}休市），清空实时估值")
                _rt_st, _rt_txt = _rt_blank_reason(
                    _rt_syms, bool(metrics.get('rt_val')),
                    futu_off=(fund_dict.get('rt_unavailable') == 'FUTU'),
                )
                fund_dict['rt_status'] = _rt_st
                fund_dict['rt_status_text'] = _rt_txt
                # [2026-12-14 东哥拍板] 两类「无取价源」细化为专属文案（仅 rt_val 为空时标注）：
                #   ① paused=1 = 东哥主动取消订阅（不进富途白名单），显示「暂取消订阅」，不是故障；
                #   ② QDII 欧系期货（513080 等）缺 CAC/FDAX 期货锚点采样，显示「缺行情」。
                #   优先级：残档(报价污染) > 这两类 > 通用 no_quote；残档升级在下方覆盖本结果。
                if _rt_st != 'ok':
                    if bool(fund.get('paused', 0)):
                        fund_dict['rt_status'] = 'unsubscribed'
                        fund_dict['rt_status_text'] = '暂取消订阅'
                    elif code in EUR_FUND_CODES:
                        fund_dict['rt_status'] = 'missing_quote'
                        fund_dict['rt_status_text'] = '缺行情'
                # [2026-12-11 东哥拍板] 缺价原因细化：若该基金篮子/标的里有富途残档标的，
                #   rt_status 升为 futu_stale，前端单元格直接显示「报价污染」短标签，
                #   不再笼统说「无」。优先级高于 no_quote（残档是缺价的确切根因）。
                #   仅 rt_val 为空时标注；有值时 _rt_blank_reason 返回 ok，不动。
                # 🔴 [2026-12-14 东哥拍板] 删除"美股常规时段之外=休市"的误判门槛：
                #   美股 5×23h + EARLY 全时段交易、不存在非交易时段；且 futu_reader 残档闸门
                #   已同步改为"双边全无才算残档、EARLY 单边 bid 放行"（不再误剔）。
                #   故这里恢复无条件升级——真被判残档的只可能是双边全无的坏源，
                #   显示「报价污染」属实。此前 _us_regular_session_now() 门槛已废。
                if _rt_st != 'ok' and _futu_stale_syms:
                    _stale_hit = [s for s in _rt_syms if str(s).strip().upper() in _futu_stale_syms]
                    if _stale_hit:
                        fund_dict['rt_status'] = 'futu_stale'
                        fund_dict['rt_status_text'] = '报价污染'
                # 假日门禁状态优先于「缺行情 / 报价污染」；仅「暂取消订阅」保留用户主动操作的原因
                if _holiday_labels and not bool(fund.get('paused', 0)):
                    fund_dict['rt_status'] = 'target_closed'
                    fund_dict['rt_status_text'] = '/'.join(_holiday_labels) + '休市'
                # [2026-12-06] 商品 TAB（161226/159985）非交易日按「最近已收盘交易日」出参考估值：
                #   值是真值、日期不是今天 ⇒ 状态降级为 asof，前端标「旧」+「截至 MM-DD」，
                #   绝不与今日实时值混淆（11-27 白银事故同源纪律）。
                _asof = metrics.get('ag0_asof') or metrics.get('m0_asof')
                if _rt_st == 'ok' and _asof:
                    fund_dict['rt_status'] = 'asof'
                    fund_dict['rt_status_text'] = '截至 %s' % str(_asof)[:10]

                # 精度处理
                for k in ['price', 'nav', 'static_val', 'rt_val']:
                    if k in fund_dict and fund_dict[k]:
                        fund_dict[k] = round(float(fund_dict[k]), 4 if k != 'price' else 3)
                # 溢价率3位小数
                for k in ['static_premium', 'rt_premium']:
                    if k in fund_dict and fund_dict[k]:
                        fund_dict[k] = round(float(fund_dict[k]), 3)
                # 涨跌幅2位小数
                if 'price_change' in fund_dict and fund_dict['price_change']:
                    fund_dict['price_change'] = round(float(fund_dict['price_change']), 2)
                
                # 状态与费率
                pure_code = code.split('.')[0] if '.' in code else code
                st = status_dict.get(pure_code) or status_dict.get(code) or {}
                fund_dict['purchase_status'] = st.get('purchase_status', '未知')
                fund_dict['redemption_status'] = st.get('redemption_status', '未知')
                fund_dict['purchase_fee'] = st.get('purchase_fee', '-')
                fund_dict['redemption_fee'] = st.get('redemption_fee', '-')
                fund_dict['purchase_limit'] = st.get('purchase_limit', None)
                
                # 指数信息
                fund_dict['idx_code'] = fund.get('idx_code', '-')
                fund_dict['idx_name'] = fund.get('idx_name', '-')

                # 💡 强力防 NaN 注入：将所有 pd.isna 的值转换为 None，防止 json 序列化抛出 ValueError
                for k, v in list(fund_dict.items()):
                    if pd.isna(v):
                        fund_dict[k] = None

                _vf_ms = int((time.perf_counter() - _vf_start) * 1000)  # [埋点A] 逐基金耗时
                _vf_times.append((_vf_ms, code))  # [2026-12-11] 取证用，取完可删
                # [AI-2026-09-02] 阈值 500→1500ms：指数改腾讯优先前，新浪 3s 节流等待使盘中
                # 500ms+ 成为常态（单日刷 3500 条 WARNING），1500ms 才是真异常信号
                if _vf_ms >= 1500:
                    logger.warning("[VAL-PER-FUND] code=%s cat=%s took=%dms", code, category, _vf_ms)
                else:
                    logger.debug("[VAL-PER-FUND] code=%s cat=%s took=%dms", code, category, _vf_ms)

                result.append(fund_dict)

            # 🔴 [2026-12-15 东哥拍板] 15:00 看板快照：必须在任何盘后收敛**之前**拍，
            # 此刻 result 的 rt_val 才是「看板 15:00 显示的实时估值」本身（非分钟采样表拼凑）。
            # 仅在 15:00±30s 窗口 + 当日无快照时落盘，幂等；拍失败只 warning 不影响看板。
            try:
                capture_from_dashboard(result, self.db, source='request')
            except Exception as e:
                logger.warning(f"[1500快照] 看板请求触发拍快照失败(不影响看板): {e}")

            # [AI-2026-10-09] 冻结机制已取消（东哥拍板：程序估值与时间无关）。
            # 盘后只做「现价收敛到官方收盘」：hour<15 直接 return；否则 realtime_price=price。
            # 数据缺失就保持缺失（显示"等待数据"），绝不兜底。rt_frozen 恒不写入。
            # [AI-2026-08-25] 盘后兜底：若今天官方收盘价未入库（price=NULL），先补齐再收敛，
            # 防止前端用昨天收盘当"现价"。幂等——已写则 _step4_fetch_prices 内部跳过。
            try:
                self._ensure_today_close_price()
            except Exception as e:
                logger.warning(f"[盘后兜底] 获取今天收盘价失败(不影响其他): {e}")
            try:
                apply_post_close_price_convergence(result)
            except Exception as e:
                logger.error(f"[盘后收敛] 现价收敛到官方收盘失败: {e}")
            # [2026-12-11 东哥拍板] 盘后估值收敛：rt_val/现价统一到当日15:00真实采样，
            #   杜绝主看板(冻结快照)与ETF轮动(现算)用不同时刻的美股分母算出不同 rt_val。
            #   与现价收敛同族、同调用点；无当日采样则 fail-closed 不动该基金。
            try:
                apply_post_close_valuation(result, self.db)
            except Exception as e:
                logger.error(f"[盘后收敛] 估值收敛到15:00采样失败: {e}")
            # [2026-12-14 东哥拍板] 盘后溢价统一用 DB 官方收盘价/已收敛估值，
            #   不依赖盘中卖一（盘后常缺 ⇒ ETF轮动页空值）；盘中完全不动。
            try:
                apply_post_close_premium_from_official_close(result)
            except Exception as e:
                logger.error(f"[盘后收敛] 溢价改按官方收盘价计算失败: {e}")

            logger.debug(f"Dashboard数据生成完成，共 {len(result)} 只基金")
            _prof['valuation_done'] = _t.perf_counter()  # [埋点A] 估值循环段结束
            _elapsed = lambda a, b: int((_prof[b] - _prof[a]) * 1000)
            # [2026-12-11] 取证：本轮最慢 5 只基金（定位 valuation_loop 内部谁在拖）。取完可删。
            try:
                _slow = sorted(_vf_times, reverse=True)[:5]
                logger.info("[VAL-SLOWEST] " + " | ".join(f"{c}={m}ms" for m, c in _slow))
            except Exception:
                pass
            # [2026-12-11] 临时提升为 info：定位「单轮 11s」到底花在哪一段（原 debug 从未落盘，
            #   所以一直只能靠猜）。取证完成后改回 debug。
            logger.info(
                "[DASHBOARD-PROFILE] cat=%s codes=%d total=%dms | "
                "db_read=%dms prefetch_index=%dms realtime_quotes=%dms valuation_loop=%dms",
                _req_category or 'watchlist', len(codes),
                _elapsed('start', 'valuation_done'),
                _elapsed('start', 'db_read'),
                _elapsed('db_read', 'prefetch_index'),
                _elapsed('prefetch_index', 'realtime_quotes'),
                _elapsed('realtime_quotes', 'valuation_done'),
            )
            _dashboard_cache.set(cache_key, result)
            return _filter_dashboard_rows(result, _req_watchlist, _req_category)
        except Exception as e:
            import traceback
            logger.error(f"get_unified_dashboard_data 失败: {e}")
            logger.error(traceback.format_exc())
            _dashboard_cache.set(cache_key, [])
            return []
        finally:
            conn.close()

