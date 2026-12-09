# -*- coding: utf-8 -*-
"""[AI-2026-07-29] 标的->数据源路由。单一真相源=lof_config.yaml 的 symbol_sources。
取代 symbol_source_map.py：路由规则全部在 YAML 声明，未知 symbol 显式报错，不再静默 auto_classify。

[2026-12-09 东哥定] 美股「走 IB 还是走富途」不再由 YAML 白名单决定，改由**库表**
`quote_permission.route` 决定（前端「主标的取源」单选直接写这一列）。
  · venue  = 实测能不能拿到（IB 权限事实，seed_quote_permission.py 写）
  · route  = 现在选哪条通道（东哥的决定，前端写）
原来的 `ib_core_symbols` 白名单 + 下面那句 `base not in IB_CORE_ARBITRAGE_SYMBOLS`
的硬编码判断已退役，仅在读库失败时作兜底。改一次取源不用再动 YAML、不用重启。
"""
import os, time, yaml

_CFG = os.path.join(os.path.dirname(__file__), 'lof_config.yaml')
with open(_CFG, encoding='utf-8') as f:
    _cfg = yaml.safe_load(f) or {}

SYMBOL_SOURCE_MAP = dict(_cfg.get('symbol_sources', {}))
# [AI-2026-12-08] 前缀级兜底（YAML 权威）：znb_CAC/DAX/NKY/TPX 等 woody 遗留指数符号
# 在 symbol_sources 逐个登记永远补不完；znb_ 是新浪指数命名空间，统一路由 SINA。
PREFIX_SOURCE_MAP = dict(_cfg.get('symbol_source_prefixes', {}) or {})
# 已退役的白名单，仅作「读库失败」时的兜底，不再参与正常判定
IB_CORE_ARBITRAGE_SYMBOLS = list(_cfg.get('ib_core_symbols', []))

SOURCE_SYMBOL_MAP = {s: [] for s in ['IB', 'IB_CORE_ONLY', 'FUTU', 'TDX', 'QMT_YH', 'QMT_GJ', 'SINA', 'WOODY', 'TENCENT']}
SOURCE_SYMBOL_MAP['IB_CORE_ONLY'] = list(IB_CORE_ARBITRAGE_SYMBOLS)
for _k, _v in SYMBOL_SOURCE_MAP.items():
    if _v == 'IB':
        SOURCE_SYMBOL_MAP['IB' if _k in IB_CORE_ARBITRAGE_SYMBOLS else 'FUTU'].append(_k)
    elif _v in SOURCE_SYMBOL_MAP:
        SOURCE_SYMBOL_MAP[_v].append(_k)
for _s in SOURCE_SYMBOL_MAP:
    SOURCE_SYMBOL_MAP[_s] = sorted(set(SOURCE_SYMBOL_MAP[_s]), key=lambda x: str(x))

US_ETF_MAP = {k: v for k, v in SYMBOL_SOURCE_MAP.items() if v == 'IB'}


# ───────────────────────── route 缓存 ─────────────────────────
# 取价是热路径（每轮刷新 × 几十只标的），不能每次都开 sqlite 连接。
# 60s TTL：东哥在页面上点完单选，最多 60 秒内生效，不用重启。
_ROUTE_TTL = 60.0
_ROUTE_CACHE = {'ts': 0.0, 'map': {}}


def _load_routes():
    import sqlite3
    from arbcore.database.db_manager import _resolve_db_path
    m = {}
    con = sqlite3.connect(_resolve_db_path(), timeout=5)
    try:
        for sym, rt in con.execute('SELECT symbol, route FROM quote_permission'):
            if sym:
                m[str(sym).upper()] = str(rt or 'FUTU').strip().upper()
    finally:
        con.close()
    return m


def route_map():
    """{symbol: 'IB'|'FUTU'}。读库失败沿用上次结果，绝不因库异常中断取价。"""
    now = time.time()
    if _ROUTE_CACHE['map'] and (now - _ROUTE_CACHE['ts']) < _ROUTE_TTL:
        return _ROUTE_CACHE['map']
    try:
        _ROUTE_CACHE['map'] = _load_routes()
    except Exception:
        pass                      # 保留旧值；ts 照样推进，避免每轮都去撞库
    _ROUTE_CACHE['ts'] = now
    return _ROUTE_CACHE['map']


def invalidate_route_cache():
    """写完 route 后立刻失效，让下一轮取价就用上新值。"""
    _ROUTE_CACHE['ts'] = 0.0


def get_route(symbol, default='FUTU'):
    return route_map().get(str(symbol or '').upper().strip(), default)


def get_ib_route_symbols():
    """IB 需要订阅的标的集 = route='IB' 的那些。

    取代原来的 YAML `ib_core_symbols` 白名单。读库失败（map 为空）时退回旧白名单，
    宁可多订阅几只，也不能因为库异常导致 IB 一只都不订阅。
    """
    m = route_map()
    if not m:
        return list(IB_CORE_ARBITRAGE_SYMBOLS)
    return sorted(s for s, r in m.items() if r == 'IB')


def get_symbol_source(symbol, use_ib=True):
    s = symbol.upper().strip()
    if s.startswith(('SH', 'SZ')):  # [AI-2026-07-29] 兼容 A 股 SH/SZ 前缀代码
        s = s[2:]
    base = s.lstrip('^')
    for suf in ('-EU', '-JP', '-HK'):
        if base.endswith(suf):
            base = base[:-len(suf)]
            break
    for cand in (s, s.split('.')[0] if '.' in s else None, base):
        if cand and cand in SYMBOL_SOURCE_MAP:
            src = SYMBOL_SOURCE_MAP[cand]
            # [2026-12-09 东哥定] 美股（YAML 标 IB 或 FUTU 的）一律以库表 route 为准。
            #   ⚠️ 必须对 **FUTU 也查表**：37 只非核心标的在 YAML 里写着 FUTU，
            #   只判 src=='IB' 的话，前端把它们点成 IB 也不会生效（历史坑）。
            if src in ('IB', 'FUTU'):
                if not use_ib:
                    return 'FUTU'
                return get_route(cand, default='FUTU')
            return src
    # [AI-2026-10-12 东哥拍板] 6位纯数字 = A股上市 LOF/ETF 代码（权威源=DB unified_fund_list，
    # YAML symbol_sources 只是路由加速表，不是准入名单）。未声明时不再抛 KeyError，直接路由
    # TDX —— market_data_service 对 TDX 落 RealtimeMarketManager 回退链（tdx→guojin→galaxy→sina→tencent），
    # historical/manager 对 TDX 走 sina 历史，均为正确 A 股通道。曾因 159513/513650/159660 等
    # 新增基金未同步 YAML 导致主看板每轮刷新刷屏 KeyError（fund_service 1858 捕获）。
    # 非6位数字的未知 symbol（znb_*/HSCHK25 等合成/指数符号）仍显式报错，保留防静默错配设计。
    if base.isdigit() and len(base) == 6:
        return 'TDX'
    # [AI-2026-12-08] 前缀级路由（YAML symbol_source_prefixes 权威），按最长前缀优先。
    for _pref, _src in sorted(PREFIX_SOURCE_MAP.items(), key=lambda kv: -len(str(kv[0]))):
        if base.lower().startswith(str(_pref).lower()):
            return _src
    raise KeyError(f"symbol '{s}' 未在 lof_config.yaml 的 symbol_sources 声明，无法路由。请先在 YAML 添加该 symbol 的数据源。")


def get_symbols_by_source(source):
    return SOURCE_SYMBOL_MAP.get(source, [])


def get_us_stock_source(use_ib=True):
    return 'IB' if use_ib else 'FUTU'


def get_cn_stock_source(qmt_type=None):
    return 'QMT_YH' if qmt_type == 'YH' else 'QMT_GJ' if qmt_type == 'GJ' else 'TDX'


def add_custom_mapping(symbol, source):
    SYMBOL_SOURCE_MAP[symbol.upper()] = source
    if source in SOURCE_SYMBOL_MAP and symbol not in SOURCE_SYMBOL_MAP[source]:
        SOURCE_SYMBOL_MAP[source].append(symbol)
        SOURCE_SYMBOL_MAP[source].sort()
