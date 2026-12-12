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
    def __init__(self, db, market_data_service=None, fund_service=None,
                 dashboard_snapshot_service=None):
        self.db = db
        self.market_data_service = market_data_service
        # [2026-12-11 东哥拍板] 盘口价/T-1净值/实时估值/溢价统一读主看板，杜绝两套真相源。
        # [2026-12-12 东哥拍板] 必须读**后台快照**，不准在本接口现算：
        #   原实现每 3s 调 fund_service.get_unified_dashboard_data(watchlist=...)，
        #   5s 缓存一过期就把 52 只基金全量重算（现场日志 total=20~46s，curl 60s 超时），
        #   而主看板自己已有 3s 后台快照（/api/dashboard 0.01s 返回）⇒ 纯属重复烧 CPU + 用户干等。
        self.fund_service = fund_service
        self.dashboard_snapshot_service = dashboard_snapshot_service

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
        # [2026-12-12] 15s 本地 TTL（_fx_cache 原先声明了却从未使用）：页面 3s 轮询时避免
        #   每次都走新浪 3s 节流 + 3s 超时，盘后无行情时这是纯等待。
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

    # [2026-12-12] 原 _get_us_price 现场取 4 个美股锚点价已删除：
    #   返回字段 us_prices 前端从未使用，4 次行情调用只会拖慢本页，且不再参与估值。

    # ─── 基准数据: 一次批量读 DB（盘口价/T-1净值/对冲值不现场计算） ──

    def _load_base_data_from_db(self, codes: set) -> Dict[str, Dict[str, Any]]:
        """一次性从 fund_daily_factors 读 nav/position/hedge，不逐只开连接、不反推 hedge。

        [2026-12-12 东哥定] 对冲值是 DB 真值、不是行情推演值：当日行常见 hedge 待算为空，
        取该基金最近一条 hedge>0 的真值行；完全没有真值就留 None（前端 '-'），禁现场推演。
        """
        out: Dict[str, Dict[str, Any]] = {}
        if not codes:
            return out
        placeholders = ",".join("?" for _ in codes)
        try:
            conn = self.db._get_conn()
            try:
                rows = conn.execute(
                    f"SELECT fund_code, nav, position, hedge FROM fund_daily_factors "
                    f"WHERE fund_code IN ({placeholders}) ORDER BY fund_code, date DESC",
                    tuple(codes)).fetchall()
            finally:
                conn.close()
            for r in rows:
                code = str(r[0])
                item = out.setdefault(code, {'nav': None, 'position': None, 'hedge': None})
                if item['nav'] is None and r[1] is not None and float(r[1]) > 0:
                    item['nav'] = float(r[1])
                if item['position'] is None and r[2] is not None:
                    item['position'] = float(r[2])
                if item['hedge'] is None and r[3] is not None and float(r[3]) > 0:
                    item['hedge'] = float(r[3])
        except Exception as e:
            logger.warning("[BASE] 批量读 fund_daily_factors 失败: %s", e)
        return out

    def _get_dashboard_rows(self, codes: set) -> Dict[str, Dict[str, Any]]:
        """[2026-12-12] 只读主看板后台快照；本接口绝不触发全量估值重算。"""
        if self.dashboard_snapshot_service is not None:
            try:
                snap = self.dashboard_snapshot_service.get_snapshot() or {}
                rows = snap.get('data') or []
                return {r.get('fund_code'): r for r in rows if r.get('fund_code') in codes}
            except Exception as e:
                logger.warning("[ROT] 主看板快照读取失败（估值字段留空）: %s", e)
                return {}
        # 兼容未注入快照服务的测试/调用方：仅在没有快照服务时才走同步计算
        if self.fund_service:
            try:
                rows = self.fund_service.get_unified_dashboard_data(watchlist=list(codes)) or []
                return {r.get('fund_code'): r for r in rows if r.get('fund_code') in codes}
            except Exception as e:
                logger.warning("[ROT] 主看板估值读取失败（估值字段留空）: %s", e)
        return {}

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

        # [2026-12-11 东哥拍板] 实时估值/溢价/盘口价/T-1净值统一读主看板，杜绝两套真相源。
        # [2026-12-12 东哥拍板] 只读后台快照：原实现这里调 get_unified_dashboard_data(watchlist=...)，
        #   5s 缓存一过期就同步重算全量 52 只（现场 total=20~46s、curl 60s 超时），页面 3s 轮询
        #   等于不断重复烧 CPU；主看板 /api/dashboard 早已有 3s 后台快照可直接读。
        dash_rows = self._get_dashboard_rows(all_codes)

        # [2026-12-12] us_prices / A股实时价不再现场取：
        #   us_prices 前端根本没用（只展示汇率），4 次美股行情调用纯属等待；
        #   盘口价直接取主看板 realtime_price/price（盘后已收敛到当日采样），不再逐只打行情源。
        us_prices = {}
        base_by_code = self._load_base_data_from_db(all_codes)

        # 逐基金组装：hedge/nav/position 本服务算（数量匹配用），估值两字段取主看板。
        result_funds = {}
        for code in all_codes:
            gid, ftype = code_to_group[code]
            us_sym = GROUP_US_MAP.get(gid, 'SPY')

            # [2026-12-12 东哥定] 三列全部「读」不再「算」：
            #   盘口价/T-1净值 = 主看板快照；对冲值 = DB fund_daily_factors 真值。
            _dash = dash_rows.get(code) or {}
            base = base_by_code.get(code) or {}
            _dash_nav = _dash.get('nav')
            nav = float(_dash_nav) if _dash_nav is not None and float(_dash_nav) > 0 else (base.get('nav') or 0.0)
            position = base.get('position')
            hedge = base.get('hedge')
            _dash_px = _dash.get('realtime_price') or _dash.get('price')
            price = float(_dash_px) if _dash_px is not None and float(_dash_px) > 0 else 0.0

            # 🔴 [2026-12-11 东哥拍板] 实时估值 = 主看板同源值，删掉本服务老公式。
            #   fail-closed：主看板取不到 → None，绝不回退老公式/盘口值。
            rt_val = _dash.get('rt_val')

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
                'position': round(position, 4) if position is not None else None,
                'hedge': round(hedge, 4) if hedge else None,
                'rt_val': round(rt_val, 4) if rt_val and rt_val > 0 else None,
                'rt_premium': rt_premium,  # 现价口径，可能为 None，前端显 '-'
                # [2026-12-12] 透传主看板缺价原因，前端据此显示「休/报价污染/…」而非自创「无基准」
                'rt_status': _dash.get('rt_status'),
                'rt_status_text': _dash.get('rt_status_text'),
                'rt_unavailable': _dash.get('rt_unavailable'),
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
