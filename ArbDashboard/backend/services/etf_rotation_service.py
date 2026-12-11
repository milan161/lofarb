# -*- coding: utf-8 -*-
# etf_rotation_service.py - ETF 轮动服务（程序4 功能融合版）
# 独立于 LOF 体系，所有 ETF 轮动逻辑集中于此

import logging
import time
import requests
import pandas as pd
from typing import List, Dict, Any, Optional

# [AI-2026-08-21] 新浪请求节流：15秒间隔防封IP
try:
    from arbcore.utils.sina_throttle import throttle_sina_request as _throttle_sina
except ImportError:
    def _throttle_sina(): pass

logger = logging.getLogger(__name__)

# 分组 -> 美股锚点映射
GROUP_US_MAP = {1: 'XOP', 2: 'XBI', 3: 'SPY', 4: 'QQQ'}
GROUP_NAMES = {1: '油气', 2: '生物科技', 3: '标普500', 4: '纳指100'}

# 新浪缓存（15秒 TTL）
_fx_cache = {'rate': 0.0, 'time': 0.0}


class ETFRotationService:
    def __init__(self, db, market_data_service=None, fund_service=None):
        self.db = db
        self.market_data_service = market_data_service
        # [2026-12-11 东哥拍板] 实时估值/溢价统一读主看板，杜绝两套真相源。
        #   本服务只保留 hedge/nav/position（数量匹配用）；rt_val/rt_premium 一律取
        #   fund_service.get_unified_dashboard_data() 里主看板已算好的值（口径=卖一/rt_val−1）。
        self.fund_service = fund_service

    # ─── 基础: 读取 ETF 轮动配置 ──────────────────────────

    def get_rotation_list(self) -> List[Dict[str, Any]]:
        """返回 etf_rotation_list 表中的分组配置"""
        conn = self.db._get_conn()
        try:
            df = pd.read_sql("SELECT * FROM etf_rotation_list ORDER BY group_id", conn)
            if df.empty:
                return []
            # 按 group_id 聚合为分组结构
            groups = {}
            for _, row in df.iterrows():
                gid = int(row['group_id'])
                if gid not in groups:
                    groups[gid] = {'group_id': gid, 'group_name': GROUP_NAMES.get(gid, f'组{gid}'), 'funds': []}

                lof_code = str(row.get('lof_code', '') or '').split('.')[0].strip()
                etf_code = str(row.get('etf_code', '') or '').split('.')[0].strip()

                # LOF 条目
                if lof_code and lof_code.lower() not in ('nan', ''):
                    fund_key = (gid, lof_code, 'LOF')
                    if not any(f['code'] == lof_code and f['type'] == 'LOF' for f in groups[gid]['funds']):
                        groups[gid]['funds'].append({
                            'group_id': gid,
                            'code': lof_code,
                            'name': str(row.get('lof_name', '') or ''),
                            'type': 'LOF'
                        })

                # ETF 条目
                if etf_code and etf_code.lower() not in ('nan', ''):
                    fund_key = (gid, etf_code, 'ETF')
                    if not any(f['code'] == etf_code and f['type'] == 'ETF' for f in groups[gid]['funds']):
                        groups[gid]['funds'].append({
                            'group_id': gid,
                            'code': etf_code,
                            'name': str(row.get('etf_name', '') or ''),
                            'type': 'ETF'
                        })

            result = []
            for gid in sorted(groups.keys()):
                result.append(groups[gid])
            return result
        finally:
            conn.close()

    # ─── 汇率: 实时在岸价（ETF 用） ─────────────────────

    def get_realtime_fx_spot(self) -> float:
        """从新浪获取 USD/CNY 实时在岸价（ETF 基金用，实盘市场汇率）"""
        now = time.time()
        if now - _fx_cache['time'] < 15 and _fx_cache['rate'] > 0:
            return _fx_cache['rate']

        try:
            _throttle_sina()
            resp = requests.get(
                "http://hq.sinajs.cn/list=fx_susdcny",
                headers={"Referer": "https://finance.sina.com.cn/"},
                timeout=3.0,
                proxies={"http": None, "https": None}
            )
            resp.encoding = 'gbk'
            if resp.text and '="' in resp.text:
                parts = resp.text.split('"')[1].split(',')
                if len(parts) >= 2:
                    rate = float(parts[1])
                    if rate > 0:
                        _fx_cache['rate'] = rate
                        _fx_cache['time'] = now
                        logger.debug(f"[FX] 新浪在岸价: {rate}")
                        return rate
        except Exception as e:
            logger.warning(f"[FX] 获取新浪在岸价失败: {e}")

        # [AI-2026-08-07] 实时拉取失败：回退 DB 当日真实在岸价（exchange_rate.usd_cny_spot，每日9:20由daily_updater入库），
        # 仍无则返 None（缺失即显 --，禁止用 7.25 假常量掩盖，SUPREME 铁律）
        db_spot = self._get_db_spot('usd_cny_spot')
        if db_spot is not None:
            return db_spot
        return None

    def _get_db_spot(self, col: str) -> Optional[float]:
        """从 exchange_rate 取当日真实汇率（9:20由daily_updater入库的真值），缺失返None。"""
        try:
            conn = self.db._get_conn()
            cur = conn.cursor()
            row = cur.execute(
                f"SELECT {col} FROM exchange_rate WHERE {col} IS NOT NULL ORDER BY date DESC LIMIT 1"
            ).fetchone()
            if row and row[0] is not None:
                return float(row[0])
        except Exception as e:
            logger.debug(f"[FX] DB真值查询失败 {col}: {e}")
        return None

    # ─── 汇率: 人民币中间价（LOF 用）───────────────────

    def get_fx_mid(self) -> float:
        """从数据库获取 USD/CNY 人民币中间价（LOF 基金估值用，PBOC 每日发布）"""
        try:
            conn = self.db._get_conn()
            cur = conn.cursor()
            cur.execute("SELECT usd_cny_mid FROM exchange_rate ORDER BY date DESC LIMIT 1")
            row = cur.fetchone()
            conn.close()
            if row and row[0] and row[0] > 0:
                return float(row[0])
        except Exception as e:
            logger.warning(f"[FX] 获取中间价失败: {e}")
        # 备用源：回落为在岸价
        return self.get_realtime_fx_spot()

    # ─── 实时行情: 美股锚点价格 ────────────────────────

    def _get_us_price(self, symbol: str) -> float:
        """通过 IB/富途/新浪获取美股实时价格"""
        if self.market_data_service:
            try:
                q = self.market_data_service.get_realtime_quote(symbol)
                if q and q.get('price', 0) > 0:
                    return q['price']
            except Exception as e:
                logger.debug(f"[US] {symbol} IB获取失败: {e}")

        # 降级：新浪美股接口
        try:
            _throttle_sina()
            resp = requests.get(
                f"http://hq.sinajs.cn/list=gb_{symbol.lower()}",
                headers={"Referer": "https://finance.sina.com.cn/"},
                timeout=2.0,
                proxies={"http": None, "https": None}
            )
            resp.encoding = 'gbk'
            if resp.text and '="' in resp.text:
                parts = resp.text.split('"')[1].split(',')
                if len(parts) >= 2:
                    return float(parts[1])
        except Exception as e:
            logger.debug(f"[US] {symbol} 新浪获取失败: {e}")

        return 0.0

    # ─── 估值: 获取基准数据 ──────────────────────────

    def _get_fund_base_data(self, code: str, fund_type: str, group_id: int) -> Dict[str, Any]:
        """
        获取基金估值所需的基准数据
        - LOF: 从 fund_daily_factors 获取 nav/position/hedge
        - ETF: nav 从 unified_fund_history；position/hedge 优先从 fund_daily_factors 真值读
               [2026-12-11 东哥拍板] 513350/159518 DB position=1.0（旧硬编码 0.95 作废）
        """
        result = {'nav': 0.0, 'position': None, 'hedge': None}  # [AI-2026-08-07] position 初始 None，禁止 0.95 默认

        if fund_type == 'LOF':
            # LOF: 优先从 fund_daily_factors 取最新数据
            try:
                conn = self.db._get_conn()
                # [2026-12-11] 优先取 hedge 真值行：当日行常 hedge 待算为空，取最新行会误走推演、
                #   建议数量偏小（162411 推演 1333 vs DB 真值 1358）。无 hedge 行才退回最新行。
                df = pd.read_sql(
                    "SELECT nav, position, hedge FROM fund_daily_factors "
                    "WHERE fund_code=? AND hedge IS NOT NULL AND hedge > 0 "
                    "ORDER BY date DESC LIMIT 1",
                    conn, params=(code,)
                )
                if df.empty:
                    df = pd.read_sql(
                        "SELECT nav, position, hedge FROM fund_daily_factors "
                        "WHERE fund_code=? ORDER BY date DESC LIMIT 1",
                        conn, params=(code,)
                    )
                if not df.empty:
                    row = df.iloc[0]
                    result['nav'] = float(row['nav']) if pd.notna(row['nav']) and row['nav'] > 0 else 0.0
                    result['position'] = float(row['position']) if pd.notna(row['position']) else None  # [AI-2026-08-07] 缺失即 None
                    result['hedge'] = float(row['hedge']) if pd.notna(row['hedge']) else None

                # 备用源: 从 unified_fund_history 取 nav
                if result['nav'] <= 0:
                    df2 = pd.read_sql(
                        "SELECT COALESCE(nav, 0) as nav FROM unified_fund_history "
                        "WHERE fund_code=? AND nav > 0 ORDER BY date DESC LIMIT 1",
                        conn, params=(code,)
                    )
                    if not df2.empty:
                        result['nav'] = float(df2.iloc[0]['nav'])
                conn.close()
            except Exception as e:
                logger.warning(f"[BASE] LOF {code} 获取基准数据失败: {e}")

        else:
            # ETF: 从 unified_fund_history 获取 nav
            try:
                conn = self.db._get_conn()
                df = pd.read_sql(
                    "SELECT COALESCE(nav, 0) as nav FROM unified_fund_history "
                    "WHERE fund_code=? AND nav > 0 ORDER BY date DESC LIMIT 1",
                    conn, params=(code,)
                )
                if not df.empty:
                    result['nav'] = float(df.iloc[0]['nav'])

                # 也尝试从 fund_daily_factors 拿（虽然数据可能旧一些）
                if result['nav'] <= 0:
                    df2 = pd.read_sql(
                        "SELECT nav, position, hedge FROM fund_daily_factors "
                        "WHERE fund_code=? ORDER BY date DESC LIMIT 1",
                        conn, params=(code,)
                    )
                    if not df2.empty:
                        result['nav'] = float(df2.iloc[0]['nav']) if pd.notna(df2.iloc[0]['nav']) else 0.0
                conn.close()
            except Exception as e:
                logger.warning(f"[BASE] ETF {code} 获取基准数据失败: {e}")

            # [2026-12-11 东哥拍板] ETF position/hedge 读 DB 真值（513350/159518=1.0），
            #   不再是硬编码 0.95；缺失才留 None 走 _compute_hedge 兜底（SUPREME 不臆造）。
            try:
                conn = self.db._get_conn()
                # [2026-12-11] 必须取「有 hedge 真值」的最近一行：当日行常见 position 已填、hedge 待算为空，
                #   若只按 position IS NOT NULL 命中会拿到 hedge=None → 误走 _compute_hedge 推演（933 vs 真值 955）。
                df3 = pd.read_sql(
                    "SELECT position, hedge FROM fund_daily_factors "
                    "WHERE fund_code=? AND position IS NOT NULL AND hedge IS NOT NULL AND hedge > 0 "
                    "ORDER BY date DESC LIMIT 1",
                    conn, params=(code,)
                )
                conn.close()
                if not df3.empty:
                    row = df3.iloc[0]
                    result['position'] = float(row['position']) if pd.notna(row['position']) else None
                    result['hedge'] = float(row['hedge']) if pd.notna(row['hedge']) and float(row['hedge']) > 0 else None
            except Exception as e:
                logger.debug(f"[BASE] ETF {code} 读 position/hedge 失败: {e}")

        return result

    def _compute_hedge(self, code: str, us_symbol: str, nav: float, position: float, fx: float) -> Optional[float]:
        """
        当数据库中 hedge 缺失时，通过 T-1 数据动态推演 hedge
        hedge = (US_prev_close * FX_mid) / (NAV * position)
        fx 参数由调用方根据基金类型传入（LOF→中间价，ETF→在岸价）
        """
        if nav <= 0 or position is None or position <= 0:
            return None
        try:
            conn = self.db._get_conn()
            # 获取最近的 usa_etf_daily_prices
            df_us = pd.read_sql(
                "SELECT price, netvalue, date FROM usa_etf_daily_prices "
                "WHERE symbol=? AND (price>0 OR netvalue>0) ORDER BY date DESC LIMIT 1",
                conn, params=(us_symbol,)
            )
            if df_us.empty:
                # 也试试带 ^ 前缀的符号
                df_us = pd.read_sql(
                    "SELECT price, netvalue, date FROM usa_etf_daily_prices "
                    "WHERE symbol=? AND (price>0 OR netvalue>0) ORDER BY date DESC LIMIT 1",
                    conn, params=(f"^{us_symbol}",)
                )
            conn.close()

            if not df_us.empty:
                us_prev = float(df_us.iloc[0].get('netvalue') or df_us.iloc[0].get('price') or 0)
                if us_prev > 0 and fx > 0:
                    return (us_prev * fx) / (nav * position)
        except Exception as e:
            logger.debug(f"[HEDGE] 计算 {code} 对冲值失败: {e}")
        return None

    # ─── 核心: 批量获取实时价格和估值 ──────────────────

    def get_rotation_prices(self) -> Dict[str, Any]:
        """
        获取所有轮动基金实时价格和估值
        返回结构:
        {
            "funds": { "162411": { price, rt_val, rt_premium, ... }, ... },
            "fx_spot": 7.2512,      # 在岸价（ETF 用）
            "fx_mid": 7.2010,       # 中间价（LOF 用）
            "us_prices": { "XOP": 152.3, ... },
            "update_time": "..."
        }
        """
        groups = self.get_rotation_list()
        fx_spot = self.get_realtime_fx_spot()   # 在岸价 → ETF
        fx_mid = self.get_fx_mid()               # 中间价 → LOF

        # 收集所有需要行情的代码
        all_codes = set()
        code_to_group = {}  # code -> (group_id, type)
        for g in groups:
            for f in g['funds']:
                all_codes.add(f['code'])
                code_to_group[f['code']] = (g['group_id'], f['type'])

        # [2026-12-11 东哥拍板] 批量取主看板已算好的实时估值/溢价，建立 code→row 索引。
        #   老实现本服务自算 rt_val=nav*(1-pos)+us_price*fx/hedge、hedge 又从美股昨收反推，
        #   A股时段美股未开 → 分子分母同源抵消 → rt_val≈nav（假估值，513350 实测 1.1935 vs 主看板 1.1504）。
        #   现在估值两字段一律以主看板为准（同源 5s 缓存，开销可忽略）；取不到留 None（fail-closed，禁回退老公式）。
        dash_rows = {}
        if self.fund_service:
            try:
                rows = self.fund_service.get_unified_dashboard_data(watchlist=list(all_codes))
                for r in (rows or []):
                    _c = r.get('fund_code')
                    if _c:
                        dash_rows[_c] = r
            except Exception as e:
                logger.warning(f"[ROT] 主看板估值读取失败（估值字段留空，不回退老公式）: {e}")

        # 获取各分组的美股价格（仅 us_prices 展示用，不再参与估值）
        us_prices = {}
        for gid, sym in GROUP_US_MAP.items():
            price = self._get_us_price(sym)
            if price > 0:
                us_prices[sym] = price

        # A股实时价格（LOF + ETF）
        cn_prices = {}
        if self.market_data_service:
            for code in all_codes:
                try:
                    q = self.market_data_service.get_realtime_quote(code)
                    if q and q.get('price', 0) > 0:
                        cn_prices[code] = q['price']
                except Exception as e:
                    logger.debug(f"[CN] {code} 获取A股行情失败: {e}")

        # 逐基金组装：hedge/nav/position 本服务算（数量匹配用），估值两字段取主看板。
        result_funds = {}
        for code in all_codes:
            gid, ftype = code_to_group[code]
            us_sym = GROUP_US_MAP.get(gid, 'SPY')

            # [AI-2026-07-08] LOF → 中间价，ETF → 在岸价（仅 hedge 推演兜底用）
            fx = fx_mid if ftype == 'LOF' else fx_spot

            # 基准数据（hedge/nav/position 供数量匹配与展示，不再参与估值）
            base = self._get_fund_base_data(code, ftype, gid)
            nav = base['nav']
            position = base['position']
            hedge = base['hedge']
            if (hedge is None or hedge <= 0) and nav > 0:
                hedge = self._compute_hedge(code, us_sym, nav, position, fx)

            price = cn_prices.get(code, 0.0)

            # 🔴 [2026-12-11 东哥拍板] 实时估值 = 主看板同源值，删掉本服务老公式。
            #   - rt_val = 主看板 rt_val（篮子估值引擎，分母用 XOP 实时价，正确）
            #   - fail-closed：主看板取不到 → None，绝不回退老公式/盘口值。
            _dash = dash_rows.get(code) or {}
            rt_val = _dash.get('rt_val')
            # 盘口价格优先用主看板 realtime_price（与主看板展示一致），本服务实时源兜底
            _dash_px = _dash.get('realtime_price') or _dash.get('price')
            if _dash_px and float(_dash_px) > 0:
                price = float(_dash_px)

            # [2026-12-11 东哥拍板·临时] 溢价率改「现价/估值−1」，与主看板屏幕显示逐字一致。
            #   背景：主看板后端 rt_premium 字段口径=卖一/估值−1（砸单开仓口径），而主看板屏幕
            #   实际是前端 Dashboard.vue:481 用 curPrice/realtime_price 现算的「现价/估值−1」，
            #   两者差一个价差（162411 卖一0.863 vs 现价0.862 → 2.592% vs 2.473%）。
            #   本页字符串显示必须与主看板屏幕一致，故在此显式现算；不复用后端卖一口径字段。
            #   ⚠️ 临时方案，东哥明确"以后还要详细讨论"，届时要统一两页口径再回来改。
            #   fail-closed：估值或现价任一缺失 → None（前端显 '-'），不臆造。
            if rt_val and rt_val > 0 and price and price > 0:
                rt_premium = round((price / rt_val - 1) * 100, 3)
            else:
                rt_premium = None

            result_funds[code] = {
                'price': round(price, 3) if price and price > 0 else 0,
                'nav': round(nav, 4),
                'position': round(position, 4),
                'hedge': round(hedge, 4) if hedge else None,
                'rt_val': round(rt_val, 4) if rt_val and rt_val > 0 else None,
                'rt_premium': rt_premium,  # 现价口径，可能为 None，前端显 '-'
                'type': ftype,
                'group_id': gid,
                'us_symbol': us_sym,
                'val_src': 'dashboard' if _dash else None,  # 供排障：估值是否来自主看板
            }

        return {
            'funds': result_funds,
            'fx_spot': round(fx_spot, 4) if fx_spot is not None else None,
            'fx_mid': round(fx_mid, 4) if fx_mid is not None else None,
            'us_prices': us_prices,
            'update_time': pd.Timestamp.now().strftime('%Y-%m-%d %H:%M:%S')
        }

    # ─── 历史轮动数据 ──────────────────────────────

    def get_group_history(self, group_id: int) -> List[Dict[str, Any]]:
        """
        获取某分组的 LOF 历史折溢价数据（轮动分析用）
        返回每个交易日 LOF vs ETF 的对比
        """
        groups = self.get_rotation_list()
        target_group = None
        for g in groups:
            if g['group_id'] == group_id:
                target_group = g
                break
        if not target_group:
            return []

        # 找到该分组的 LOF
        lof_code = None
        for f in target_group['funds']:
            if f['type'] == 'LOF':
                lof_code = f['code']
                break
        if not lof_code:
            return []

        conn = self.db._get_conn()
        try:
            # 取 LOF 历史数据
            hist = pd.read_sql(
                "SELECT date, price, COALESCE(nav, 0) as nav, "
                "COALESCE(premium, 0) as premium "
                "FROM unified_fund_history "
                "WHERE fund_code=? AND date >= date('now', '-90 days') "
                "ORDER BY date DESC",
                conn, params=(lof_code,)
            )
            if hist.empty:
                return []

            # 也取 ETF 的价格（用于对比）
            etf_codes = [f['code'] for f in target_group['funds'] if f['type'] == 'ETF']
            etf_history = {}
            if etf_codes:
                codes_str = ','.join(f"'{c}'" for c in etf_codes)
                etf_df = pd.read_sql(
                    f"SELECT fund_code, date, price, COALESCE(nav, 0) as nav "
                    f"FROM unified_fund_history "
                    f"WHERE fund_code IN ({codes_str}) AND date >= date('now', '-90 days') "
                    f"ORDER BY date DESC",
                    conn
                )
                if not etf_df.empty:
                    for _, row in etf_df.iterrows():
                        date = row['date']
                        if date not in etf_history:
                            etf_history[date] = {}
                        etf_history[date][row['fund_code']] = {
                            'price': float(row['price']) if pd.notna(row['price']) else 0,
                            'nav': float(row['nav']) if pd.notna(row['nav']) else 0,
                        }

            result = []
            for _, row in hist.iterrows():
                date = row['date']
                funds_data = [{
                    'fund_code': lof_code,
                    'type': 'LOF',
                    'price': float(row['price']) if pd.notna(row['price']) else 0,
                    'nav': float(row['nav']) if pd.notna(row['nav']) else 0,
                    'premium': float(row['premium']) if pd.notna(row['premium']) else None
                }]
                # 添加同日期 ETF 数据
                if date in etf_history:
                    for etf_code in etf_codes:
                        if etf_code in etf_history[date]:
                            ed = etf_history[date][etf_code]
                            etf_premium = None
                            if ed['price'] > 0 and ed['nav'] > 0:
                                etf_premium = round((ed['price'] / ed['nav'] - 1) * 100, 3)
                            funds_data.append({
                                'fund_code': etf_code,
                                'type': 'ETF',
                                'price': ed['price'],
                                'nav': ed['nav'],
                                'premium': etf_premium
                            })

                result.append({'date': date, 'funds': funds_data})

            return result
        finally:
            conn.close()
