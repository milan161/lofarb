# -*- coding: utf-8 -*-
# arbcore/analysis/common.py - 聚合层共享工具
# [AI-2026-08-05] 新增：从 lof_config.yaml 载入单只基金配置、按代码前缀解析汇率、取篮子权重。
import os
import re
import pathlib
import sqlite3
from typing import Dict, Any, List, Optional

from arbcore.config.config_loader import load_config  # noqa: F401 （YAML 已删，load_config 现为 DB 组装）

# [AI-2026-10-07] 欧元基金（德/法 QDII）：静态用中间价 eur_cny_mid，实时用在岸价 eur_cny_spot。
# 与日元(jpy_cny_mid/jpy_cny_spot)口径完全对称。513800 东证属日本(TOPIX)走日元，不在列内。
EUR_FUND_CODES = {'513030', '159561', '513080'}


def load_fund_config(code: str) -> Dict[str, Any]:
    """载入单只基金配置 dict：**DB 主库优先，YAML 仅作最后兜底**。

    [AI-2026-12-11 东哥拍板] **纯 DB，YAML 兜底已随 lof_config.yaml 一并删除**（原先的
    load_config() 兜底本身也已改成读 DB，留着只是重复查询同一张表）。
    背景：py-spy 火焰图实测本函数曾占 8000 进程 **51.5% CPU** —— 原实现每次调用都
    `load_config()` → `yaml.safe_load()` 解析整个 54KB/2633 行文件，而 analyze_realtime /
    get_valuation_meta 按"每只基金每次估值"各调一次 ⇒ 52 只全量一轮白烧 10.7s（一轮共 21.6s）。
    且与铁律"DB 唯一权威"冲突：YAML 命中就返回、DB 根本不被查询。
    现为单只直查（实测 3.7ms），52 只全部可组装、零 KeyError。
    """
    db_cfg = _load_fund_config_from_db(code)
    if db_cfg is not None:
        return db_cfg
    raise KeyError(f'基金 {code} 不在 DB 主库 unified_fund_list（YAML 已于 2026-12-11 删除）')


def _load_fund_config_from_db(code: str) -> Optional[Dict[str, Any]]:
    """按 DB 主库直读三表组装基金配置（DB 唯一权威，YAML 仅镜像）。

    [AI-2026-12-08] 直读 unified_fund_list + fund_basket_weights。
    [AI-2026-12-11] 补读 unified_fund_list.valuation_method 列：原实现只按篮子数量推导
      （>1→basket / 1→etf / 0→空串），导致 30 只 index 类（纳指/标普500 ETF）被误降为空串
      交 category_fallback（实测 YAML 为 'index'）。现以表内值为准，空值才回退推导，
      与 valuation_data_engine.resolve_method 同语义。
    - position 用 pos_ratio×100（YAML position 单位为百分数）；DB 缺失字段一律不填，禁默认值。
    - 只读 mode=ro 打开主库，不经 DatabaseManager（无建库副作用，主库路径统一走 _resolve_db_path）。
    """
    from arbcore.database.db_manager import _resolve_db_path

    db_path = _resolve_db_path()
    if not db_path or not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return None
    try:
        conn = sqlite3.connect(pathlib.Path(db_path).as_uri() + '?mode=ro', uri=True, timeout=5.0)
    except Exception:
        return None
    try:
        row = conn.execute(
            "SELECT fund_name, category, related_index, pos_ratio, data_source, "
            "trade_etf, trade_future, holding_kind, valuation_method, rate_type, sub_category "
            "FROM unified_fund_list WHERE fund_code=?", (str(code),)
        ).fetchone()
        if not row:
            return None
        (name, category, related_index, pos_ratio, data_source,
         trade_etf, trade_future, holding_kind, db_method, rate_type, sub_category) = row

        basket = conn.execute(
            "SELECT underlying_symbol, weight FROM fund_basket_weights "
            "WHERE fund_code=? AND date=(SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?) "
            "ORDER BY rowid", (str(code), str(code))
        ).fetchall()
        portfolio = [{'symbol': str(s), 'weight': float(w)} for s, w in basket if w is not None]
        # [AI-2026-12-11] 表内 valuation_method 优先（index 类靠它，不能靠篮子数推导）；空值才推导。
        method = (db_method or '').strip()
        if not method:
            method = 'basket' if len(portfolio) > 1 else ('etf' if len(portfolio) == 1 else '')

        cfg: Dict[str, Any] = {
            'code': str(code),
            'name': name or '',
            'category': category or '',
            'related_index': related_index or '',
            'data_source': data_source or '',
            'trade_etf': trade_etf or '',
            'trade_future': trade_future or '',
            'holding_kind': holding_kind or '',
            'valuation_method': method,
            'valuation_portfolio': portfolio,
        }
        # [AI-2026-12-11] YAML 删除后，rate_type / sub_category 正式落库并提供给调用方
        if rate_type:
            cfg['rate_type'] = rate_type
        if sub_category:
            cfg['sub_category'] = sub_category
        if pos_ratio is not None and float(pos_ratio) > 0:
            cfg['position'] = float(pos_ratio) * 100.0
        return cfg
    finally:
        conn.close()


def is_lof(code: str) -> bool:
    """学 woody PalmmicroStock.IsLOF: 代码 16*/50* 开头=LOF, 其余=ETF。"""
    c = re.sub(r'^(SH|SZ|BJ)', '', str(code).upper())
    return c[:2] in ('16', '50')


def resolve_fx(db, code: str, choice: str = 'auto', fund_config: Optional[Dict[str, Any]] = None) -> Optional[float]:
    """返回当前(最新)汇率值。choice: auto / mid / spot / base。

    auto 口径（与 calc_woody.py 一致）：LOF(16*/50*)→中间价，非 LOF(15*/51* ETF)→在岸价；
    QDII日本用 jpy_cny 系列。base 由调用方从 base_data 取基准汇率（本函数返回 None）。
    """
    if choice == 'base':
        return None
    cat = (fund_config or {}).get('category', '')
    base_col = ('eur_cny_mid' if code in EUR_FUND_CODES
                else 'jpy_cny_mid' if cat == 'QDII日本'
                else 'usd_cny_mid')
    if choice == 'auto':
        col = base_col if is_lof(code) else base_col.replace('_mid', '_spot')
    elif choice == 'mid':
        col = base_col
    elif choice == 'spot':
        col = base_col.replace('_mid', '_spot')
    else:
        col = base_col
    conn = db._get_conn()
    try:
        row = conn.execute(f"SELECT {col} FROM exchange_rate ORDER BY date DESC LIMIT 1").fetchone()
        return float(row[0]) if row and row[0] is not None else None
    finally:
        conn.close()


def load_basket_weights(db, code: str) -> List[Dict[str, Any]]:
    """取该基金最新日期的篮子权重 [{'symbol': str, 'weight': float}, ...]。"""
    conn = db._get_conn()
    try:
        rows = conn.execute(
            "SELECT underlying_symbol, weight FROM fund_basket_weights "
            "WHERE fund_code=? AND date=(SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?)",
            (code, code),
        ).fetchall()
        return [{'symbol': s, 'weight': float(w)} for s, w in rows]
    finally:
        conn.close()
