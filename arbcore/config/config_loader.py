# arbcore/config/config_loader.py - 统一配置加载器（DB 唯一权威）
#
# [AI-2026-12-11 东哥拍板] **lof_config.yaml 已彻底删除**，本模块改为从 DB 主库组装
# 等价的 {'funds': [...]} 结构，函数签名与返回结构完全不变 ⇒ 所有调用方（base_app /
# daily_updater / common.py / verify 脚本）零改动。
#
# 历史沿革（供排障参考）：
#   · 原实现每次 load_config() 都 open()+yaml.safe_load() 整个 54KB/2633 行文件，实测 209ms；
#     py-spy 火焰图实测该路径占 8000 进程 51.5% CPU（52 只全量一轮白烧 10.7s / 21.6s）。
#   · 2026-12-11 下午先加 mtime 缓存（216ms→4ms，54 倍），但根子上仍是「YAML 当真相源」，
#     与铁律冲突：YAML 只是 fund_basket_weights / unified_fund_list 的过期镜像
#     （实测 8 只基金篮子权重 YAML 滞后，如 160719 56.88/43.12 vs DB 55.8749/44.1251）。
#   · 东哥当日拍板：把 YAML 里唯一还在被读的两列（rate_type / sub_category）正式落库，
#     篮子 16 只缺口补齐后，直接删文件。本模块自此不再 import yaml。
#
# 组装字段与 YAML funds[] 逐键等价（已 52 只逐字段验证）：
#   code / name / category / related_index / data_source / trade_etf / trade_future /
#   holding_kind / valuation_method / rate_type / sub_category / position /
#   valuation_portfolio / hedging_portfolio(恒空，YAML 里也从来没有过)
#
# 缓存：TTL 30s（元数据日内几乎不变，但篮子每日更新；30s 足够挡掉 daily_updater 的密集调用，
#       又不至于让当天补录的基金半小时看不到）。clear_config_cache() 可强制失效。

import os
import threading
import time

# [AI-2026-12-11] YAML 文件名常量保留，仅为兼容外部（如启动脚本/诊断工具）引用，不再读取。
DEFAULT_CONFIG_NAME = "lof_config.yaml"
PRIVATE_CONFIG_NAME = "lof_config_private.yaml"

_FUNDS_CACHE = {'ts': 0.0, 'data': None}
_FUNDS_TTL_S = 30.0
_FUNDS_LOCK = threading.RLock()


def _build_funds_from_db():
    """从 DB 主库组装全量基金配置列表（YAML funds[] 的等价结构）。

    只开一次只读连接、两条查询（基金表 + 各基金最新篮子），避免逐只查询的 N+1。
    任一环节不可用时返回 []（调用方各自兜底），**不抛异常**——daily_updater 按空清单跳过，
    好过整体崩掉。
    """
    try:
        import pathlib
        import sqlite3

        from arbcore.database.db_manager import _resolve_db_path

        db_path = _resolve_db_path()
        if not db_path or not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
            return []
        conn = sqlite3.connect(pathlib.Path(db_path).as_uri() + '?mode=ro', uri=True, timeout=5.0)
    except Exception:
        return []

    try:
        rows = conn.execute(
            "SELECT fund_code, fund_name, category, related_index, pos_ratio, data_source, "
            "trade_etf, trade_future, holding_kind, valuation_method, rate_type, sub_category "
            "FROM unified_fund_list ORDER BY fund_code"
        ).fetchall()

        # 各基金「自己最新日期」的那一组篮子（与 _load_fund_config_from_db 同口径）
        basket_rows = conn.execute(
            "SELECT w.fund_code, w.underlying_symbol, w.weight "
            "FROM fund_basket_weights w "
            "JOIN (SELECT fund_code, MAX(date) AS d FROM fund_basket_weights GROUP BY fund_code) m "
            "  ON m.fund_code = w.fund_code AND m.d = w.date "
            "ORDER BY w.fund_code, w.rowid"
        ).fetchall()
    except Exception:
        return []
    finally:
        conn.close()

    baskets = {}
    for code, sym, weight in basket_rows:
        if sym is None or weight is None:
            continue
        baskets.setdefault(str(code), []).append({'symbol': str(sym), 'weight': float(weight)})

    funds = []
    for (code, name, category, related_index, pos_ratio, data_source,
         trade_etf, trade_future, holding_kind, method, rate_type, sub_category) in rows:
        code = str(code)
        portfolio = baskets.get(code, [])
        m = (method or '').strip()
        if not m:  # 表内为空才按篮子数推导（与 valuation_data_engine.resolve_method 同语义）
            m = 'basket' if len(portfolio) > 1 else ('etf' if len(portfolio) == 1 else '')

        item = {
            'code': code,
            'name': name or '',
            'category': category or '',
            'related_index': related_index or '',
            'data_source': data_source or '',
            'trade_etf': trade_etf or '',
            'trade_future': trade_future or '',
            'holding_kind': holding_kind or '',
            'valuation_method': m,
            'valuation_portfolio': portfolio,
            'hedging_portfolio': [],   # YAML 时代该键恒不存在，保留空数组满足 .get() 调用方
        }
        if rate_type:
            item['rate_type'] = rate_type
        if sub_category:
            item['sub_category'] = sub_category
        if pos_ratio is not None and float(pos_ratio) > 0:
            item['position'] = float(pos_ratio) * 100.0   # YAML position 为百分数
        funds.append(item)
    return funds


def load_config(config_path=None):
    """返回 {'funds': [...]}（**从 DB 组装**，不再读取任何 YAML）。

    Args:
        config_path: **已废弃**，仅为兼容旧调用签名（base_app 传过 self.config_path）。忽略。

    Returns:
        dict: {'funds': [...]}；DB 不可用时 funds 为空列表（不返回 {}，避免调用方 .get 崩）。
    """
    now = time.time()
    with _FUNDS_LOCK:
        if _FUNDS_CACHE['data'] is not None and (now - _FUNDS_CACHE['ts']) < _FUNDS_TTL_S:
            return {'funds': [dict(f) for f in _FUNDS_CACHE['data']]}
    funds = _build_funds_from_db()
    with _FUNDS_LOCK:
        _FUNDS_CACHE['ts'] = time.time()
        _FUNDS_CACHE['data'] = funds
    if not funds:
        print("警告: config_loader 从 DB 组装基金清单为空（主库不可用？）")
    return {'funds': [dict(f) for f in funds]}


def clear_config_cache():
    """清空基金清单缓存（测试/补录基金后立即生效用；生产靠 30s TTL 自动刷新）。"""
    with _FUNDS_LOCK:
        _FUNDS_CACHE['ts'] = 0.0
        _FUNDS_CACHE['data'] = None


def get_fund_codes(config_path=None):
    """获取基金代码列表（来自 DB unified_fund_list）。"""
    return [str(f.get('code', '')) for f in load_config(config_path).get('funds', [])]


def get_config_path():
    """**已废弃**：YAML 已删除，无配置文件路径可返回。

    保留函数仅为不破坏 `from config_loader import get_config_path` 的既有 import；
    调用方若拿它做 os.path.exists 判断会得到空串 ⇒ 走「无配置文件」分支，行为安全。
    """
    return ''
