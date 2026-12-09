# -*- coding: utf-8 -*-
"""行情取源基础数据库：逐只基金给出「估值走哪条通道、对冲走哪条通道」

🔴 唯一数据源 = 数据库，不读 YAML
──────────────────────────────────
  · 基金主数据   `unified_fund_list`（category / fund_name / trade_etf / trade_future / related_index）
  · 估值篮子     `fund_basket_weights`（每只基金自身最新日期）
  · 行情权限     `quote_permission`（venue: IB / FUTU / NONE / SINA / EASTSSE）
  · 基金级例外   `fund_quote_override`（kind: hrv_future / extra_future / force_futu）

  [2026-12-09 东哥定] YAML 已淘汰，一切以库为准。本模块**不得**再 import lof_config.yaml。
  唯一残留是 `ib_core_symbols`（IB 订阅白名单，前端 POST 直接写 YAML），
  它迁库后 `_ib_core_symbols()` 改成查表即可，其余逻辑不动。

口径（东哥 2026-12-09 逐条确认，勿擅自改）
──────────────────────────────────────────
· **主标的** = `trade_etf` → `related_index` → `trade_future` → 篮子权重最大的真实成分。
  **合成锚点（`^USO-EU` / `*-JP` / `*-HK`）一律不显示** —— 东哥：「不能用虚拟的 ^USO-EU」。
· **HRV 标的** = `fund_quote_override.kind='hrv_future'`。
  东哥不关心 BNO/CRUD 这些只用于 HSV 计算的成分，真正套利看 HRV：
  原油三只（501018 / 160723 / 161129）= MCL，印度（164824）= Nifty。
· **篮子缺口** = 篮子里 `quote_permission.venue='NONE'` 的成分，即 **IB 无权限**（NASDAQ 独家）。
  ⚠️ 缺口 ≠ 两边都没数据。富途**能拿到**，所以缺口基金的估值源必然是富途。
· **估值源** = 估值这条路（主标的 + 整个篮子）实际走哪条通道：
  篮子只要有一个 IB 无权限成分，就必须靠富途补 ⇒ 富途。
· **对冲源** = 只看主标的这一条腿走哪条通道。
  所以 161815 会出现「估值源=富途 / 对冲源=IB」：篮子缺 COMT 等，但 GLD 主腿 IB 拿得到。

⚠️ 关于「表里写 IB，看板却显示无」
──────────────────────────────────
本表描述的是**配置应有路由**。当前全局开关 `USE_FUTU_FOR_US_QUOTES=True`
（market_data_service），所有美股实时价实际都走富途；富途对 DBA / DBB / OIH / XOP /
RSPH / AGG / ARKK 等会返回**残档**（2026-12-09 盘前实测价差 1.7%~25.8%），
残档命中即 fail-closed ⇒ 该基金实时估值显示「无」。
典型：160216 国泰大宗商品 —— IB 权限完整（无缺口），但篮子含 DBA/DBB/OIH/XOP 四个残档，
所以看板一直是「无」。这不是本表的错，是「还没切回 IB」的代价。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from arbcore.database.db_manager import _resolve_db_path

CATEGORY_ORDER = ['黄金原油', 'QDII欧美', 'QDII日本', '商品']

# venue → 中文。NONE 表示 IB 无权限，美股只能走富途
VENUE_CN = {'IB': 'IB', 'FUTU': '富途', 'SINA': '新浪', 'EASTSSE': '东财SSE', 'NONE': '富途'}

# 非美股符号特征（库里 symbol_master 只有 75 行且缺 znb_ 系，只能靠命名判断）
_NON_US_PREFIX = ('znb_', '^')
_NON_US_SUFFIX = ('-EU', '-JP', '-HK', '.L', '.T')
_NON_US_EXACT = {'NK', 'NKY', 'N225', 'DAX', 'CAC', 'TPX', 'TOPIX', 'AG0', 'M0'}


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(_resolve_db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    return con


def _ib_core_symbols() -> List[str]:
    """IB 订阅白名单。

    ⚠️ 本模块唯一还碰 YAML 的地方：`ib_core_symbols` 至今由 lof_config.yaml 持有
    （`source_routing.py` import 时读入，前端 POST 写回 YAML）。等它迁库后改成查表即可。
    """
    try:
        from arbcore.config.source_routing import IB_CORE_ARBITRAGE_SYMBOLS
        return list(IB_CORE_ARBITRAGE_SYMBOLS)
    except Exception:
        return []


def _is_real_symbol(s: str) -> bool:
    """剔除合成锚点：^USO-EU / ^INDA-JP / ^GLD-HK 这类不是可交易标的"""
    if not s:
        return False
    if s.startswith('^'):
        return False
    return not any(s.endswith(suf) for suf in ('-EU', '-JP', '-HK'))


def _looks_non_us(s: str) -> bool:
    if not s:
        return False
    if s.startswith(_NON_US_PREFIX) or s in _NON_US_EXACT:
        return True
    return any(s.endswith(suf) for suf in _NON_US_SUFFIX)


def _load(con: sqlite3.Connection):
    funds = con.execute(
        'SELECT fund_code, fund_name, category, trade_etf, trade_future, related_index, paused '
        'FROM unified_fund_list ORDER BY fund_code'
    ).fetchall()

    perm: Dict[str, Dict[str, Any]] = {}
    for r in con.execute('SELECT symbol, asset_type, venue, state, note FROM quote_permission'):
        perm[r['symbol']] = {
            'asset_type': r['asset_type'], 'venue': r['venue'],
            'state': r['state'], 'note': r['note'] or '',
        }

    baskets: Dict[str, List[Tuple[str, float]]] = {}
    for r in con.execute(
        'SELECT b.fund_code, b.underlying_symbol, b.weight FROM fund_basket_weights b '
        'WHERE b.date = (SELECT MAX(date) FROM fund_basket_weights WHERE fund_code = b.fund_code) '
        'ORDER BY b.fund_code, b.weight DESC'
    ):
        try:
            w = float(r['weight'] or 0)
        except (TypeError, ValueError):
            w = 0.0
        baskets.setdefault(r['fund_code'], []).append((r['underlying_symbol'], w))

    overrides: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for r in con.execute('SELECT fund_code, kind, symbol, state, note FROM fund_quote_override'):
        overrides.setdefault(r['fund_code'], {}).setdefault(r['kind'], []).append(
            {'symbol': r['symbol'] or '', 'state': r['state'] or 'unknown', 'note': r['note'] or ''}
        )
    return funds, perm, baskets, overrides


def _channel(symbol: str, extra: List[str], perm: Dict[str, Dict[str, Any]],
             ib_core: set, force_futu: bool = False) -> str:
    """某条取价路径走哪个源。

    extra = 这条路径**还依赖**的其它标的（估值路径传整个篮子，对冲路径传空）。
    篮子只要有一个 IB 无权限成分，估值就必须靠富途补 ⇒ 富途。
    """
    if force_futu:
        return '富途'
    if not symbol:
        return ''

    venue = (perm.get(symbol) or {}).get('venue') or ''

    # 内盘 / 指定源（AG0 东财SSE、M0 新浪）—— 直连，不参与 IB/富途 判断
    if venue in ('EASTSSE', 'SINA'):
        return VENUE_CN[venue]

    # IB 无权限 ⇒ 美股只能靠富途
    if venue == 'NONE':
        return '富途'

    # IB 有权限：还得真的订阅了，且这条路径的其它成分不能有缺口
    if venue == 'IB':
        if symbol not in ib_core:
            return '富途'          # 有权限但不在订阅白名单 ⇒ 实际走富途
        if any((perm.get(s) or {}).get('venue') == 'NONE' for s in extra):
            return '富途'          # 篮子有 IB 拿不到的成分，必须富途补
        return 'IB'

    # 权限表没登记：非美股走新浪，其余按富途保守处理
    return '新浪' if _looks_non_us(symbol) else '富途'


def build_rows() -> List[Dict[str, Any]]:
    con = _conn()
    try:
        funds, perm, baskets, overrides = _load(con)
    finally:
        con.close()

    ib_core = set(_ib_core_symbols())
    rows: List[Dict[str, Any]] = []

    for f in funds:
        code = str(f['fund_code'])
        ov = overrides.get(code, {})
        force_futu = bool(ov.get('force_futu'))
        basket = baskets.get(code, [])

        # ── 主标的：trade_etf → related_index → trade_future → 篮子最大真实成分
        main, main_from = '', ''
        for field in ('trade_etf', 'related_index', 'trade_future'):
            v = str(f[field] or '').strip()
            if v and _is_real_symbol(v):
                main, main_from = v, field
                break
        if not main:
            main = next((s for s, _ in basket if _is_real_symbol(s)), '')
            main_from = 'basket' if main else ''

        basket_syms = [s for s, _ in basket]
        # 篮子缺口 = IB 无权限的成分（富途能拿到，不是「两边都没数据」）
        gap = [s for s in basket_syms if (perm.get(s) or {}).get('venue') == 'NONE']

        # ── HRV 标的（原油 MCL / 印度 Nifty），已落库 fund_quote_override
        hrv = next((x for x in ov.get('hrv_future', []) if x['symbol']), None)
        hrv_symbol = hrv['symbol'] if hrv else ''
        hrv_state = hrv['state'] if hrv else ''

        # ── 两条通道：估值看整条路径，对冲只看主腿
        val_src = _channel(main, basket_syms, perm, ib_core, force_futu)
        hedge_src = _channel(main, [], perm, ib_core, force_futu)

        if gap or val_src == '富途':
            level = 'warn'
        elif not main:
            level = 'na'
        elif val_src == 'IB':
            level = 'ok'
        else:
            level = 'na'

        rows.append({
            'code': code,
            'name': f['fund_name'] or '',
            'category': f['category'] or '其他',
            'val_main': main,
            'val_main_from': main_from,
            'hrv_symbol': hrv_symbol,
            'hrv_state': hrv_state,
            'gap': gap,
            'val_src': val_src,
            'hedge_src': hedge_src,
            'level': level,
            'paused': bool(f['paused']),
        })

    rows.sort(key=lambda r: (
        CATEGORY_ORDER.index(r['category']) if r['category'] in CATEGORY_ORDER else len(CATEGORY_ORDER),
        r['code'],
    ))
    return rows


def get_matrix() -> Dict[str, Any]:
    """权限矩阵原始事实（图例 / 诊断脚本用）"""
    con = _conn()
    try:
        perm = {r['symbol']: dict(r) for r in con.execute('SELECT * FROM quote_permission')}
    finally:
        con.close()

    def pick(asset: str, venue: Optional[str] = None, state: Optional[str] = None):
        return sorted(s for s, p in perm.items()
                      if p['asset_type'] == asset
                      and (venue is None or p['venue'] == venue)
                      and (state is None or p['state'] == state))

    return {
        'ib_ok': pick('ETF', venue='IB'),
        'ib_no': pick('ETF', venue='NONE'),
        'fut_ok': pick('FUT', state='ok'),
        'fut_no': pick('FUT', state='no'),
        'fut_unknown': pick('FUT', state='unknown'),
        'ib_core_symbols': _ib_core_symbols(),
        'notes': {s: p['note'] for s, p in perm.items() if p.get('note')},
    }


def build_summary(rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    rows = build_rows() if rows is None else rows
    return {
        'total': len(rows),
        'val_ib': sum(1 for r in rows if r['val_src'] == 'IB'),
        'val_futu': sum(1 for r in rows if r['val_src'] == '富途'),
        'val_other': sum(1 for r in rows if r['val_src'] not in ('IB', '富途', '')),
        'val_none': sum(1 for r in rows if not r['val_src']),
        'gap_funds': sum(1 for r in rows if r['gap']),
        'paused': sum(1 for r in rows if r['paused']),
    }
