# -*- coding: utf-8 -*-
# arbcore/analysis/common.py - 聚合层共享工具
# [AI-2026-08-05] 新增：从 lof_config.yaml 载入单只基金配置、按代码前缀解析汇率、取篮子权重。
import os
import re
import pathlib
import sqlite3
from typing import Dict, Any, List, Optional

from arbcore.config.config_loader import load_config, get_config_path

# [AI-2026-10-07] 欧元基金（德/法 QDII）：静态用中间价 eur_cny_mid，实时用在岸价 eur_cny_spot。
# 与日元(jpy_cny_mid/jpy_cny_spot)口径完全对称。513800 东证属日本(TOPIX)走日元，不在列内。
EUR_FUND_CODES = {'513030', '159561', '513080'}


def load_fund_config(code: str) -> Dict[str, Any]:
    """从 lof_config.yaml 载入单只基金的完整配置 dict。私有配置优先（与 config_loader 一致）。

    [AI-2026-12-08 东哥拍板] DB 权威兜底：YAML 查不到时（镜像滞后/配置段已删），
    改从 DB 主库三表组装等价配置。触发背景：161129 的 YAML 段 12-07 被删（DB 才是权威），
    但 analyze_realtime / static_analysis 仍走本函数 → KeyError。
    """
    cfg = load_config()
    for fd in cfg.get('funds', []):
        if str(fd.get('code')) == str(code):
            return dict(fd)
    db_cfg = _load_fund_config_from_db(code)
    if db_cfg is not None:
        return db_cfg
    raise KeyError(f'基金 {code} 不在 lof_config.yaml 且 DB 主库无此基金')


def _load_fund_config_from_db(code: str) -> Optional[Dict[str, Any]]:
    """YAML 无该基金时，按 DB 主库直读三表组装等价配置（DB 唯一权威，YAML 仅镜像）。

    [AI-2026-12-08] 直读 unified_fund_list + fund_basket_weights：
    - valuation_method 由最新篮子数量推导（>1 → basket / 1 → etf / 0 → 空串交 category_fallback），
      与 valuation_data_engine.resolve_method 同语义；DB 无该列，禁编造。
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
            "trade_etf, trade_future, holding_kind "
            "FROM unified_fund_list WHERE fund_code=?", (str(code),)
        ).fetchone()
        if not row:
            return None
        name, category, related_index, pos_ratio, data_source, trade_etf, trade_future, holding_kind = row

        basket = conn.execute(
            "SELECT underlying_symbol, weight FROM fund_basket_weights "
            "WHERE fund_code=? AND date=(SELECT MAX(date) FROM fund_basket_weights WHERE fund_code=?) "
            "ORDER BY rowid", (str(code), str(code))
        ).fetchall()
        portfolio = [{'symbol': str(s), 'weight': float(w)} for s, w in basket if w is not None]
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
