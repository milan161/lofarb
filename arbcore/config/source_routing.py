# -*- coding: utf-8 -*-
"""标的->数据源路由。单一真相源=主库表 `symbol_source_map`（2026-12-10 起）。

取代 lof_config.yaml 的 symbol_sources —— YAML 已淘汰，本模块 import 时零文件 IO、
零 YAML 依赖；映射首次使用时从库里读，60s TTL 缓存。未知 symbol 显式报错，
不再静默 auto_classify。

分表分工（三张表都是 DB）：
  · symbol_source_map.kind='symbol'  逐标的通道（IB/FUTU/TDX/SINA/TENCENT/WOODY…）
  · symbol_source_map.kind='prefix'  前缀规则（znb_ → SINA）
  · symbol_source_map.kind='ib_core' 退役白名单，仅在读库失败时兜底
  · quote_permission.route           美股「现走 IB 还是富途」的最终决定（前端 radio 写）

[2026-12-09 东哥定] 美股路由不再由 YAML 白名单决定，改由 `quote_permission.route`
决定（前端「主标的取源」单选直接写这一列）：
  · venue  = 实测能不能拿到（IB 权限事实，seed_quote_permission.py 写）
  · route  = 现在选哪条通道（东哥的决定，前端写）
改一次取源不用再动配置文件、不用重启。
"""
import time

# ───────────────────────── 从库加载的映射缓存 ─────────────────────────
# 取价是热路径（每轮刷新 × 几十只标的），不能每次都开 sqlite 连接。
# 60s TTL：东哥在库里改完路由，最多 60 秒内生效。
_MAP_TTL = 60.0
_MAP_CACHE = {
    'ts': 0.0,
    'symbols': {},    # {SYMBOL: SOURCE}
    'prefixes': {},   # {PREFIX: SOURCE}
    'ib_core': [],    # [SYMBOL]
}
# 最后兜底：连库都读不到时，至少保住 12 只核心套利标的的 IB 订阅，
# 宁可多订阅几只，也不能因为库异常导致 IB 一只都不订阅。
_FALLBACK_IB_CORE = ['XOP', 'GLD', 'USO', 'SLV', 'INDA', 'QQQ',
                     'SPY', 'XBI', 'VGT', 'XLE', 'XLY', 'KWEB']
_FALLBACK_PREFIXES = {'znb_': 'SINA'}


def _load_maps():
    import sqlite3
    from arbcore.database.db_manager import _resolve_db_path
    syms, prefixes, cores = {}, {}, []
    con = sqlite3.connect(_resolve_db_path(), timeout=5)
    try:
        for sym, src, kind in con.execute(
                'SELECT symbol, source, kind FROM symbol_source_map'):
            if not sym:
                continue
            key = str(sym).upper()
            if kind == 'prefix':
                prefixes[key] = str(src or '').upper()
            elif kind == 'ib_core':
                cores.append(key)
            else:
                syms[key] = str(src or '').upper()
    finally:
        con.close()
    return syms, prefixes, cores


def _maps():
    """返回 (symbols, prefixes, ib_core)。读库失败沿用上次结果，绝不因库异常中断取价。"""
    now = time.time()
    if _MAP_CACHE['symbols'] and (now - _MAP_CACHE['ts']) < _MAP_TTL:
        pass
    else:
        try:
            s, p, c = _load_maps()
            if s:
                _MAP_CACHE['symbols'], _MAP_CACHE['prefixes'], _MAP_CACHE['ib_core'] = s, p, c
        except Exception:
            pass                      # 保留旧值；ts 照样推进，避免每轮都去撞库
        _MAP_CACHE['ts'] = now
    return _MAP_CACHE['symbols'], _MAP_CACHE['prefixes'], _MAP_CACHE['ib_core']


def invalidate_symbol_cache():
    """写完 symbol_source_map 后立刻失效，让下一轮取价就用上新值。"""
    _MAP_CACHE['ts'] = 0.0


def _symbol_map():
    return _maps()[0]


def _prefix_map():
    return _maps()[1] or _FALLBACK_PREFIXES


def ib_core_symbols():
    """退役白名单，仅 get_ib_route_symbols 读库失败时兜底。"""
    return _maps()[2] or list(_FALLBACK_IB_CORE)


# 兼容旧调用方（只读；勿在模块级缓存，库更新后要能生效）
def get_symbols_by_source(source):
    src = str(source or '').upper()
    return sorted(k for k, v in _symbol_map().items() if v == src)


def get_us_stock_source(use_ib=True):
    return 'IB' if use_ib else 'FUTU'


def get_cn_stock_source(qmt_type=None):
    return 'QMT_YH' if qmt_type == 'YH' else 'QMT_GJ' if qmt_type == 'GJ' else 'TDX'


def add_custom_mapping(symbol, source):
    """写库并失效缓存。原实现只改内存字典，进程重启即丢。"""
    import sqlite3
    from arbcore.database.db_manager import _resolve_db_path
    con = sqlite3.connect(_resolve_db_path(), timeout=5)
    try:
        con.execute('''INSERT INTO symbol_source_map(symbol,source,kind) VALUES (?,?,'symbol')
                       ON CONFLICT(kind,symbol) DO UPDATE SET source=excluded.source,
                       updated_at=datetime('now','localtime')''',
                    (str(symbol).upper(), str(source).upper()))
        con.commit()
    finally:
        con.close()
    invalidate_symbol_cache()


# ───────────────────────── route 缓存（美股 IB/富途） ─────────────────────────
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
        pass
    _ROUTE_CACHE['ts'] = now
    return _ROUTE_CACHE['map']


def invalidate_route_cache():
    _ROUTE_CACHE['ts'] = 0.0


def get_route(symbol, default='FUTU'):
    return route_map().get(str(symbol or '').upper().strip(), default)


def get_ib_route_symbols():
    """IB 需要订阅的标的集 = route='IB' 的那些。

    读库失败（map 为空）时退回 symbol_source_map 的 ib_core 白名单，
    再兜底内置 12 只 —— 绝不因库异常导致 IB 一只都不订阅。
    """
    m = route_map()
    if not m:
        return ib_core_symbols()
    return sorted(s for s, r in m.items() if r == 'IB')


def get_symbol_source(symbol, use_ib=True):
    s = str(symbol or '').upper().strip()
    if s.startswith(('SH', 'SZ')):  # 兼容 A 股 SH/SZ 前缀代码
        s = s[2:]
    base = s.lstrip('^')
    for suf in ('-EU', '-JP', '-HK'):
        if base.endswith(suf):
            base = base[:-len(suf)]
            break
    smap = _symbol_map()
    for cand in (s, s.split('.')[0] if '.' in s else None, base):
        if cand and cand in smap:
            src = smap[cand]
            # 美股（库里标 IB 或 FUTU 的）一律以 quote_permission.route 为准。
            # ⚠️ 必须对 FUTU 也查表：只判 src=='IB' 的话，前端把它们点成 IB 也不会生效。
            if src in ('IB', 'FUTU'):
                if not use_ib:
                    return 'FUTU'
                return get_route(cand, default='FUTU')
            return src
    # 6位纯数字 = A股上市 LOF/ETF 代码（不在 symbol_source_map 里的走 TDX 回退链）。
    # 注意：000300/000905 这类指数在库里显式登记为 TENCENT，上面已命中，不会落到这里。
    if base.isdigit() and len(base) == 6:
        return 'TDX'
    # 前缀级路由，按最长前缀优先（znb_ → SINA）
    for pref, src in sorted(_prefix_map().items(), key=lambda kv: -len(str(kv[0]))):
        if base.lower().startswith(str(pref).lower()):
            return src
    raise KeyError(
        f"symbol '{s}' 未在 symbol_source_map 声明，无法路由。"
        f"请先在库表 symbol_source_map 添加该 symbol 的数据源（或跑 seed_symbol_source.py）。")
