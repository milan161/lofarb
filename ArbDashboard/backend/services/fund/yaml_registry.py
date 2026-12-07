import logging
import os
from typing import Dict, Set
import yaml
from arbcore.utils import silent_failures

logger = logging.getLogger('services.fund_service')

# [V11.0] 加载 lof_config.yaml 获取基金配置（rate_type 等字段不在数据库中的）
yaml_cfg = {}
_CONFIG_YAML_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', '..', 'arbcore', 'config', 'lof_config.yaml'))
_FUNDS_WITH_SPOT_RATE: Set[str] = set()
_FUNDS_SUB_CATEGORY: Dict[str, str] = {}
# [AI-2026-07-20] YAML 中的 trade_etf（用于实时估值，如 SPY/QQQ，区别于 related_index .INX/.NDX）
_YAML_TRADE_ETF: Dict[str, str] = {}
# [AI-2026-07-20] YAML 中的 trade_future（纯期货/期货校准对冲标的，如 NK/MNQ/MES/MGC）
_YAML_TRADE_FUTURE: Dict[str, str] = {}
# [AI-2026-07-20] YAML 中的 valuation_portfolio（数据库 unified_fund_list 没有此列）
_YAML_VALUATION_PORTFOLIO: Dict[str, list] = {}

# ============================================================================
# [2026-11-26 东哥定] trade_etf / trade_future 迁入数据库（unified_fund_list），
#   **DB 权威、YAML 仅退化兜底**，杜绝「同一字段两个真实数据源」。
#   背景：这两列 DB 里一直没有（旧注释「数据库无这些列」即来源），代码被迫读
#   lof_config.yaml，于是 YAML 与 DB 各存一份真相，改一处另一处不动。
#   做法：不改 db_manager.py 建表 DDL（共享内核红线），沿用 _ensure_open_premium
#   的运行时 ALTER 先例；启动时幂等补列 + 把 YAML 值灌进**空列**，此后一律读 DB。
# ============================================================================
_DB_TRADE_ETF: Dict[str, str] = {}
_DB_TRADE_FUTURE: Dict[str, str] = {}
_TRADE_COLS_READY = False


def _ensure_trade_columns(db):
    """幂等：unified_fund_list 补 trade_etf/trade_future 两列，并把 YAML 值灌进空列。

    - 只 ALTER ADD COLUMN，绝不改 db_manager.py 的 CREATE DDL。
    - 灌值仅在列为空/NULL 时写入，**绝不覆盖 DB 已有非空值** ⇒ 可反复执行。
    - 成功后把全量读进模块级缓存，_trade_etf_of/_trade_future_of 后续走内存。
    - 异常只告警不抛：配置读失败不该让行情/估值服务起不来（自动降级回读 YAML）。
    """
    global _TRADE_COLS_READY, _HOLDING_KIND_READY
    if _TRADE_COLS_READY:
        return
    conn = None
    try:
        conn = db._get_conn()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(unified_fund_list)")}
        added = False
        for col in ("trade_etf", "trade_future"):
            if col not in cols:
                conn.execute(f"ALTER TABLE unified_fund_list ADD COLUMN {col} TEXT DEFAULT ''")
                added = True
        if added:
            conn.commit()
            logger.info("[trade_cols] unified_fund_list 已补列 trade_etf/trade_future")

        # 首次灌值：YAML → DB 空列（不覆盖既有非空值，故可重跑）
        seeded = 0
        for code, val in list(_YAML_TRADE_ETF.items()):
            cur = conn.execute(
                "UPDATE unified_fund_list SET trade_etf=? "
                "WHERE fund_code=? AND (trade_etf IS NULL OR TRIM(trade_etf)='')",
                (val, str(code)))
            seeded += cur.rowcount or 0
        for code, val in list(_YAML_TRADE_FUTURE.items()):
            cur = conn.execute(
                "UPDATE unified_fund_list SET trade_future=? "
                "WHERE fund_code=? AND (trade_future IS NULL OR TRIM(trade_future)='')",
                (val, str(code)))
            seeded += cur.rowcount or 0
        if seeded:
            conn.commit()
            logger.info(f"[trade_cols] 首次从 YAML 灌入 {seeded} 个 trade 字段（只填空列）")

        _DB_TRADE_ETF.clear()
        _DB_TRADE_FUTURE.clear()
        for code, te, tf in conn.execute(
                "SELECT fund_code, COALESCE(trade_etf,''), COALESCE(trade_future,'') "
                "FROM unified_fund_list"):
            c = str(code or '')
            if te and str(te).strip():
                _DB_TRADE_ETF[c] = str(te).strip()
            if tf and str(tf).strip():
                _DB_TRADE_FUTURE[c] = str(tf).strip()
        _TRADE_COLS_READY = True
        logger.info(f"[trade_cols] DB 权威缓存就绪: trade_etf={len(_DB_TRADE_ETF)} "
                    f"trade_future={len(_DB_TRADE_FUTURE)}")

        # [2026-11-28 东哥定] holding_kind 补列并入同一连接/事务：
        #   原先两个函数各开一次连接相邻执行，前一个未 close ⇒ 后一个 ALTER 撞 database is locked
        #   ⇒ holding_kind 缓存没填、dashboard 带不出字段。合并不再加 retry，消除根因。
        cols = {r[1] for r in conn.execute("PRAGMA table_info(unified_fund_list)")}
        if "holding_kind" not in cols:
            conn.execute("ALTER TABLE unified_fund_list ADD COLUMN holding_kind TEXT DEFAULT ''")
            conn.commit()
            logger.info("[holding_kind] unified_fund_list 已补列")
        for code, kind in _HOLDING_KIND_SEED.items():
            conn.execute(
                "UPDATE unified_fund_list SET holding_kind=? "
                "WHERE fund_code=? AND (holding_kind IS NULL OR TRIM(holding_kind)='')",
                (kind, code))
        conn.commit()
        _DB_HOLDING_KIND.clear()
        for code, kind in conn.execute(
                "SELECT fund_code, COALESCE(holding_kind,'') FROM unified_fund_list"):
            if kind and str(kind).strip():
                _DB_HOLDING_KIND[str(code)] = str(kind).strip()
        _HOLDING_KIND_READY = True
        logger.info(f"[holding_kind] DB 权威缓存就绪: {len(_DB_HOLDING_KIND)} 只（共用 trade_cols 连接）")
    except Exception as e:
        logger.warning(f"[trade_cols/holding_kind] 补列/灌值失败（降级）: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as e:
                silent_failures.note('services.fund.yaml_registry._ensure_trade_columns', e)


# ============================================================================
# [2026-11-28 东哥定] holding_kind = 基金「持仓穿透」种类（oil / india / …），DB 权威。
#   用途：持仓穿透统一入口表按基金种类路由详情页、展示「基金种类」列。
#   做法沿用 _ensure_trade_columns：启动时幂等补列 + 只填空列（不覆盖 DB 已有值），
#   读进模块级缓存；dashboard 行以 item['holding_kind'] 带出，不进 SQL 列表
#   （万一 ARM 旧库还没列也不会 SELECT 失败，自动降级为空串）。
# ============================================================================
_DB_HOLDING_KIND: Dict[str, str] = {}
_HOLDING_KIND_READY = False
_HOLDING_KIND_SEED = {
    "501018": "oil", "160723": "oil", "161129": "oil",  # 三原油
    "164824": "india",                                   # 工银印度
}


def _ensure_holding_kind_column(db):
    """兼容入口：holding_kind 已在 _ensure_trade_columns 同一连接内补列/灌值/读缓存。

    保留此函数仅为不破坏既有调用点；真正的补列已并入 _ensure_trade_columns（共用连接，
    根治两个函数各开连接相邻执行导致的 database is locked）。此处只触发合并函数。
    """
    _ensure_trade_columns(db)


def _holding_kind_of(code) -> str:
    return _DB_HOLDING_KIND.get(str(code or ''), '')


def _trade_etf_of(code) -> str:
    """对冲 ETF 标的：**DB 优先，YAML 兜底**（DB 未补列/该行为空时仍可工作）。"""
    c = str(code or '')
    return _DB_TRADE_ETF.get(c, '') or _YAML_TRADE_ETF.get(c, '')


def _trade_future_of(code) -> str:
    """对冲期货标的：**DB 优先，YAML 兜底**。"""
    c = str(code or '')
    return _DB_TRADE_FUTURE.get(c, '') or _YAML_TRADE_FUTURE.get(c, '')


try:
    with open(_CONFIG_YAML_PATH, 'r', encoding='utf-8') as f:
        yaml_cfg = yaml.safe_load(f)
        fund_list = yaml_cfg.get('funds', []) if isinstance(yaml_cfg, dict) else yaml_cfg or []
        for item in fund_list:
            if isinstance(item, dict):
                code = item.get('code', '')
                if item.get('rate_type') == 'spot':
                    _FUNDS_WITH_SPOT_RATE.add(code)
                if 'sub_category' in item:
                    _FUNDS_SUB_CATEGORY[code] = item['sub_category']
                # [AI-2026-07-20] 缓存 trade_etf / trade_future / valuation_portfolio（数据库无这些列）
                if item.get('trade_etf'):
                    _YAML_TRADE_ETF[code] = item['trade_etf']
                if item.get('trade_future'):
                    _YAML_TRADE_FUTURE[code] = item['trade_future']
                if item.get('valuation_portfolio'):
                    _YAML_VALUATION_PORTFOLIO[code] = item['valuation_portfolio']
    logger.info(f"[FX] 在岸价基金({len(_FUNDS_WITH_SPOT_RATE)}只): {_FUNDS_WITH_SPOT_RATE}")
except Exception as e:
    logger.warning(f"[FX] 读取lof_config.yaml获取rate_type/sub_category失败: {e}")

