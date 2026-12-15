# -*- coding: utf-8 -*-
"""行情取源基础数据库：逐只基金给出「估值走哪条通道、对冲走哪条通道」

🔴 唯一数据源 = 数据库，不读 YAML
──────────────────────────────────
  · 基金主数据   `unified_fund_list`（category / fund_name / trade_etf / trade_future /
                  related_index / valuation_method）
  · 估值篮子     `fund_basket_weights`（每只基金自身最新日期）
  · 行情权限     `quote_permission`（venue 实测可用 / route 当前选用 / exchange 上市地）
  · 对冲腿明细   `fund_hedge_legs`（一只基金可多条，如 161815 = GC 75% + CL 25%）
  · 基金级例外   `fund_quote_override`（kind: hrv_future / extra_future / force_futu）

  [2026-12-09 东哥定] YAML 已淘汰，一切以库为准。本模块**不得**再 import lof_config.yaml。

[2026-12-09 东哥定·合并表]
──────────────────────────
原「基金大盘点」弹窗（前端 JS 按 YAML 现推算法）与本表（后端按库算通道）是
**两套数据源 + 两套推导逻辑**，同一只基金可能给出两个结论。东哥决定合并成一张表，
算法只算一次 ⇒ 本模块接管原前端的 `invStaticAlgo` / `invDynAlgo` / `invHedgeStr`，
输出 `algo_static` / `algo_dyn` / `hedge_tools` 等字段，前端不再自己推。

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
· **route vs venue**：venue 是「实测能不能拿到」（事实，seed 脚本写），
  route 是「现在选哪条」（东哥的决定，前端单选写）。通道判定一律看 route。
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

# 估值算法短标签（合并表主行用；完整描述放 algo_*_full 供 hover）
ALGO_SHORT = {
    'index': '指数公式',
    'equity_asia': '指数公式',
    'lof_domestic': '指数公式',
    'etf': 'ETF魔法',
    'basket': '篮子矩阵',
    'futures': '商品期货',
}


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(_resolve_db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    return con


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
        'SELECT fund_code, fund_name, category, trade_etf, trade_future, related_index, '
        '       valuation_method, paused FROM unified_fund_list ORDER BY fund_code'
    ).fetchall()

    perm: Dict[str, Dict[str, Any]] = {}
    for r in con.execute('SELECT symbol, asset_type, venue, state, exchange, route, note '
                         'FROM quote_permission'):
        perm[r['symbol']] = {
            'asset_type': r['asset_type'], 'venue': r['venue'],
            'state': r['state'], 'exchange': r['exchange'] or '',
            'route': (r['route'] or 'FUTU').strip().upper(),
            'note': r['note'] or '',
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

    legs: Dict[str, List[Dict[str, Any]]] = {}
    for r in con.execute('SELECT fund_code, symbol, delivery_month, weight, currency, exchange, '
                         'name, sort_order FROM fund_hedge_legs '
                         'ORDER BY fund_code, sort_order'):
        legs.setdefault(r['fund_code'], []).append({
            'symbol': r['symbol'] or '', 'delivery_month': r['delivery_month'] or '',
            'weight': r['weight'] or 0, 'currency': r['currency'] or '',
            'exchange': r['exchange'] or '', 'name': r['name'] or '',
        })

    overrides: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for r in con.execute('SELECT fund_code, kind, symbol, state, note FROM fund_quote_override'):
        overrides.setdefault(r['fund_code'], {}).setdefault(r['kind'], []).append(
            {'symbol': r['symbol'] or '', 'state': r['state'] or 'unknown', 'note': r['note'] or ''}
        )
    return funds, perm, baskets, legs, overrides


def _channel(symbol: str, extra: List[str], perm: Dict[str, Dict[str, Any]],
             force_futu: bool = False) -> str:
    """某条取价路径走哪个源。

    extra = 这条路径**还依赖**的其它标的（估值路径传整个篮子，对冲路径传空）。
    篮子只要有一个 IB 无权限成分，估值就必须靠富途补 ⇒ 富途。
    """
    if force_futu:
        return '富途'
    if not symbol:
        return ''

    p = perm.get(symbol) or {}
    venue = p.get('venue') or ''

    # 内盘 / 指定源（AG0 东财SSE、M0 新浪）—— 直连，不参与 IB/富途 判断
    if venue in ('EASTSSE', 'SINA'):
        return VENUE_CN[venue]

    # IB 无权限 ⇒ 美股只能靠富途
    if venue == 'NONE':
        return '富途'

    if venue == 'IB':
        # [2026-12-09] 判据从「在不在 YAML 白名单」改为「route 选的是谁」。
        #   route='FUTU' = 东哥主动选了富途（或还没切成 IB）⇒ 走富途，不做无用功。
        if p.get('route') != 'IB':
            return '富途'
        if any((perm.get(s) or {}).get('venue') == 'NONE' for s in extra):
            return '富途'          # 篮子有 IB 拿不到的成分，必须富途补
        return 'IB'

    # 权限表没登记：非美股走新浪，其余按富途保守处理
    return '新浪' if _looks_non_us(symbol) else '富途'


def _algo_labels(vm: str, category: str, related_index: str,
                 basket: List[Tuple[str, float]]) -> Tuple[str, str, str, str]:
    """返回 (静态短标签, 静态全描述, 实时短标签, 实时全描述)

    规则移植自原「基金大盘点」前端的 invStaticAlgo / invDynAlgo，但**由后端算一次**，
    不再让前端按 YAML 现推。差异只有一处：原前端对黄金原油整类硬编码成
    「矩阵(篮子)标准公式 / woody API」，这里改为按 valuation_method 走统一映射
    —— 黄金原油 13 只的 vm 本来全是 basket，结果等价，但不再有第二套特例逻辑。
    """
    vm = (vm or '').strip()
    ri = related_index or ''
    n = len(basket)

    # QDII 日本：静态看日经 225 指数，实时看 NK 期货（新浪 hf_NK）
    if category == 'QDII日本':
        return ('日经指数', '指数公式(N225)：日经225点位（Yahoo/新浪）',
                'NK期货', 'NK 期货标准公式：新浪 hf_NK 实时价 + futures_daily NK 结算价 + 日元在岸价')

    s_short = ALGO_SHORT.get(vm, '')
    if vm == 'etf' or (not vm and n == 1):
        s_full = '魔法公式(单一ETF+hedge)；hedge 缺失 → 矩阵(篮子)标准公式'
        d_short, d_full = 'ETF魔法+篮子', (
            'Tier1 魔法公式(单一ETF+hedge)；Tier2 矩阵(篮子)标准公式。'
            'Tier1: 主标的实时价 + Woody hedge；Tier2: 各 ETF 净值 + 篮子权重')
    elif vm == 'basket' or (not vm and n > 1):
        s_full = '矩阵(篮子)标准公式：各 ETF 净值 + 篮子权重'
        d_short, d_full = '篮子矩阵', '矩阵(篮子)标准公式：各 ETF 实时价 + 基准价 + 篮子权重'
    elif vm == 'futures':
        s_full = '商品期货标准公式：期货结算价 + 持仓比例'
        d_short, d_full = '商品期货', '商品期货标准公式：期货实时价 + 持仓比例'
    elif vm in ('index', 'equity_asia', 'lof_domestic'):
        s_full = f'指数公式({ri or "指数"})：指数点位（新浪/东财）'
        if n == 1:
            d_short, d_full = 'ETF魔法+篮子', (
                'Tier1 魔法公式(单一ETF+hedge)；Tier2 矩阵(篮子)标准公式。'
                'Tier1: 主标的实时价 + Woody hedge；Tier2: 各 ETF 净值 + 篮子权重')
        else:
            d_short, d_full = '指数公式', f'指数公式({ri or "指数"})：指数点位（新浪/东财）'
    else:
        s_short, s_full = '待确认', '待确认（valuation_method 为空且无法按篮子推断）'
        d_short, d_full = '待确认', '待确认'

    return (s_short or '待确认', s_full, d_short, d_full)


def build_rows() -> List[Dict[str, Any]]:
    con = _conn()
    try:
        funds, perm, baskets, legs, overrides = _load(con)
    finally:
        con.close()

    rows: List[Dict[str, Any]] = []

    for f in funds:
        code = str(f['fund_code'])
        ov = overrides.get(code, {})
        force_futu = bool(ov.get('force_futu'))
        basket = baskets.get(code, [])
        vm = str(f['valuation_method'] or '')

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

        # 篮子逐成分明细（合并表点击展开用），每个成分带上它自己走哪条通道
        basket_detail = [{
            'symbol': s,
            'weight': round(w, 2),
            'channel': _channel(s, [], perm, force_futu),
            'venue': (perm.get(s) or {}).get('venue') or '',
            'real': _is_real_symbol(s),
        } for s, w in basket]

        # ── HRV 标的（原油 MCL / 印度 Nifty），已落库 fund_quote_override
        hrv = next((x for x in ov.get('hrv_future', []) if x['symbol']), None)
        hrv_symbol = hrv['symbol'] if hrv else ''
        hrv_state = hrv['state'] if hrv else ''

        # ── 两条通道：估值看整条路径，对冲只看主腿
        val_src = _channel(main, basket_syms, perm, force_futu)
        hedge_src = _channel(main, [], perm, force_futu)

        # ── 对冲工具串（[2026-12-09 东哥定] 去掉「ETF」「期货」汉字前缀，
        #    直接列标的：GLD / MGC。工具类型看标的本身就知道，加前缀只是噪音）
        te = str(f['trade_etf'] or '').strip()
        tf = str(f['trade_future'] or '').strip()
        leg_list = legs.get(code, [])
        parts = []
        if te:
            parts.append(te)
        if tf:
            parts.append(tf)
        else:
            for h in leg_list:
                if h['symbol']:
                    parts.append(h['symbol'])
        hedge_tools = ' / '.join(parts) if parts else '未配置'
        if str(f['category'] or '') in ('QDII亚洲', '国内LOF'):
            hedge_tools = '无法对冲'
        # [2026-12-09] 没有对冲腿就别硬报一个通道 —— 原来 160644/501312/501300 会显示
        #   「对冲 未配置 / 通道 富途」，看着像「有条腿在走富途」，其实这条腿根本不存在。
        if hedge_tools in ('未配置', '无法对冲'):
            hedge_src = ''

        s_short, s_full, d_short, d_full = _algo_labels(vm, str(f['category'] or ''),
                                                        str(f['related_index'] or ''), basket)

        mp = perm.get(main) or {}
        if gap or val_src == '富途':
            level = 'warn'
        elif not main:
            level = 'na'
        elif val_src == 'IB':
            level = 'ok'
        else:
            level = 'na'

        # [2026-12-09 东哥问「161815 估值通道写富途啥意思」] 光给一个词看不懂，补一句原因。
        #   典型：161815 主腿 GLD 走 IB，但篮子里 COMT/PDBA/PDBC 三只 IB 报 10089 无权限，
        #   估值要把 10 个成分全算进去，缺 3 个就必须靠富途补 ⇒ 整只基金估值走富途。
        #   而对冲只看 GLD 这一条腿 ⇒ 对冲通道 = IB。两个值不一样是正常的，不是 bug。
        if not main:
            val_src_reason = '该基金没有可识别的主标的，无法判定估值通道'
        elif force_futu:
            val_src_reason = '整只基金强制走富途（主腿 IB 无权限，不做无用功）'
        elif gap:
            val_src_reason = (
                f'估值要把篮子 {len(basket)} 个成分全算进去，其中 '
                f'{"/".join(gap)} 共 {len(gap)} 只 IB 报 10089 无权限，'
                f'必须靠富途补 ⇒ 整只基金估值走富途。'
                f'（对冲只看 {main} 这一条腿，它走 {hedge_src}，所以两列值不同是正常的）')
        elif val_src == 'IB':
            val_src_reason = f'主标的 {main} 与全部 {len(basket)} 个篮子成分都能从 IB 取到实时盘口 ⇒ 走 IB'
        elif mp.get('venue') == 'NONE':
            val_src_reason = f'主标的 {main} IB 报 10089 无权限（NASDAQ/NYSE 未购）⇒ 只能走富途'
        elif mp.get('route') != 'IB':
            val_src_reason = f'主标的 {main} 实测 IB 有权限，但「主标的取源」选的是富途 ⇒ 走富途'
        else:
            val_src_reason = f'主标的 {main} 走 {val_src or "—"}'

        rows.append({
            'code': code,
            'name': f['fund_name'] or '',
            'category': f['category'] or '其他',
            'paused': bool(f['paused']),
            # 估值算法（短标签 + 全描述）
            'vm': vm,
            'algo_static': s_short,
            'algo_static_full': s_full,
            'algo_dyn': d_short,
            'algo_dyn_full': d_full,
            # 主标的（含当前取源，供前端单选）
            'val_main': main,
            'val_main_from': main_from,
            'val_main_venue': mp.get('venue') or '',
            'val_main_route': mp.get('route') or '',
            'val_main_exchange': mp.get('exchange') or '',
            # 篮子
            'basket_n': len(basket),
            'basket': basket_detail,
            'gap': gap,
            # 通道
            'val_src': val_src,
            'val_src_reason': val_src_reason,
            'hedge_src': hedge_src,
            'hedge_tools': hedge_tools,
            'hedge_legs': leg_list,
            # HRV
            'hrv_symbol': hrv_symbol,
            'hrv_state': hrv_state,
            'level': level,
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

    ib_route = sorted(s for s, p in perm.items() if (p.get('route') or '').upper() == 'IB')

    # [2026-12-15 东哥定] 8001 系统页「Network B 行情状态牌」：列出每只走 IB 的美股 ETF，
    #   带**上市地**（ARCA/BATS）与**对应套利 LOF 基金**（主标的 + 篮子成分两个来源合并）。
    #   只读展示，取代原「主标的取源」可点胶囊；东哥要一眼看清"哪些走 IB、对应哪几只 LOF"。
    #   route=IB 事实来自库（INDA 已按 12-10 实测剔除、改 FUTU），随 seed 脚本自动更新。
    _etf2lof: Dict[str, set] = {s: set() for s in ib_route}
    for r in build_rows():
        code = r.get('code')
        mains = [r.get('val_main')] + [b.get('symbol') for b in (r.get('basket') or [])]
        for sym in mains:
            if sym in _etf2lof:
                _etf2lof[sym].add(code)
    ib_etf_lof = [
        {
            'symbol': s,
            'exchange': (perm.get(s) or {}).get('exchange') or '',
            'lofs': sorted(_etf2lof[s]),
        }
        for s in ib_route
    ]

    return {
        'ib_ok': pick('ETF', venue='IB'),
        'ib_no': pick('ETF', venue='NONE'),
        'fut_ok': pick('FUT', state='ok'),
        'fut_no': pick('FUT', state='no'),
        'fut_unknown': pick('FUT', state='unknown'),
        'ib_route_symbols': ib_route,
        'ib_etf_lof': ib_etf_lof,
        'tested_at': max((str(p.get('tested_at') or '') for p in perm.values()), default=''),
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
