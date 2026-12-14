import logging
import os  # noqa: F401 （保留给外部按旧路径拼串的诊断脚本，本模块不再读文件）
from typing import Dict, Set

from arbcore.config.config_loader import load_config
from arbcore.utils import silent_failures

logger = logging.getLogger('services.fund_service')

# ============================================================================
# [AI-2026-12-11 东哥拍板] **lof_config.yaml 已彻底删除**，本模块不再 import yaml。
#   原模块级 `open(_CONFIG_YAML_PATH) + yaml.safe_load()` 改为从 DB 主库组装（load_config 现为
#   DB 组装版，带 30s TTL）。rate_type / sub_category 两列已正式落库并灌值
#   （11 只 spot、42 只 sub_category），与 YAML 时代完全等价。
#
#   变量名 `_YAML_*` / `yaml_cfg` 一律**保留原名**：另有 5 个文件 `from ... import` 它们
#   （close_price_guard / dashboard_aggregator / history_and_meta / http_clients / fund_service），
#   改名会连锁报错。语义上它们现在都是「DB 快照」而非 YAML 快照。
# ============================================================================
yaml_cfg: dict = {'funds': []}

# 兼容常量：fund_service.py 等仍 import 它，但已无对应文件（勿用于 open）
_CONFIG_YAML_PATH = ''

_FUNDS_WITH_SPOT_RATE: Set[str] = set()
_FUNDS_SUB_CATEGORY: Dict[str, str] = {}
# trade_etf / trade_future：DB 已有列（2026-11-26 迁入），此处仅作启动快照兜底
_YAML_TRADE_ETF: Dict[str, str] = {}
_YAML_TRADE_FUTURE: Dict[str, str] = {}
# valuation_portfolio：DB fund_basket_weights 才是权威；此处快照仅作「实时查询失败」兜底
_YAML_VALUATION_PORTFOLIO: Dict[str, list] = {}

_REGISTRY_READY = False


def _load_registry_from_db(force: bool = False) -> None:
    """把 DB 组装的基金清单填进本模块的各个缓存。

    - 幂等：默认只跑一次（_REGISTRY_READY 置位）；force=True 重刷。
    - 失败不抛：清单为空时保持旧值并告警，绝不把在岸价集合清成空（否则 11 只 spot
      基金会静默退化成中间价，属于「宁缺毋假」红线）。
    - 由 _ensure_trade_columns（启动时必经，且已有 DB 连接）force 调一次，双保险。
    """
    global yaml_cfg, _REGISTRY_READY
    if _REGISTRY_READY and not force:
        return
    try:
        cfg = load_config()   # DB 组装，30s TTL
        funds = cfg.get('funds') or []
        if not funds:
            logger.warning("[FX] DB 组装基金清单为空，保留既有缓存不动"
                           "（若首次加载即空，在岸价基金将退化为中间价，请查主库）")
            return

        yaml_cfg = cfg
        _FUNDS_WITH_SPOT_RATE.clear()
        _FUNDS_SUB_CATEGORY.clear()
        _YAML_TRADE_ETF.clear()
        _YAML_TRADE_FUTURE.clear()
        _YAML_VALUATION_PORTFOLIO.clear()
        for item in funds:
            if not isinstance(item, dict):
                continue
            code = str(item.get('code') or '')
            if not code:
                continue
            if item.get('rate_type') == 'spot':
                _FUNDS_WITH_SPOT_RATE.add(code)
            if item.get('sub_category'):
                _FUNDS_SUB_CATEGORY[code] = item['sub_category']
            if item.get('trade_etf'):
                _YAML_TRADE_ETF[code] = item['trade_etf']
            if item.get('trade_future'):
                _YAML_TRADE_FUTURE[code] = item['trade_future']
            if item.get('valuation_portfolio'):
                _YAML_VALUATION_PORTFOLIO[code] = item['valuation_portfolio']
            # [AI-2026-12-11] holding_kind 一并从同一份 DB 快照填，去掉对
            #   fund_service._ensure_trade_columns 启动顺序的依赖（原先只有那条路会填，
            #   任何在 fund_service 初始化之前调用 _holding_kind_of 的路径都会拿到空串）
            if item.get('holding_kind'):
                _DB_HOLDING_KIND[code] = item['holding_kind']
        _REGISTRY_READY = True
        logger.info(f"[FX] 在岸价基金({len(_FUNDS_WITH_SPOT_RATE)}只): {sorted(_FUNDS_WITH_SPOT_RATE)}")
        logger.info(f"[registry] DB 快照就绪: 基金{len(funds)}只 sub_category={len(_FUNDS_SUB_CATEGORY)} "
                    f"trade_etf={len(_YAML_TRADE_ETF)} trade_future={len(_YAML_TRADE_FUTURE)} "
                    f"portfolio={len(_YAML_VALUATION_PORTFOLIO)}")
    except Exception as e:
        logger.warning(f"[registry] 从 DB 组装配置失败（保留旧缓存）: {e}")


# ============================================================================
# [2026-11-26 东哥定] trade_etf / trade_future 迁入数据库（unified_fund_list），
#   **DB 权威**，杜绝「同一字段两个真实数据源」。
#   做法：不改 db_manager.py 建表 DDL（共享内核红线），沿用 _ensure_open_premium
#   的运行时 ALTER 先例；启动时幂等补列，此后一律读 DB。
# ============================================================================
_DB_TRADE_ETF: Dict[str, str] = {}
_DB_TRADE_FUTURE: Dict[str, str] = {}
_TRADE_COLS_READY = False


def _ensure_trade_columns(db):
    """幂等：unified_fund_list 补 trade_etf/trade_future 两列，并把快照值灌进空列。

    - 只 ALTER ADD COLUMN，绝不改 db_manager.py 的 CREATE DDL。
    - 灌值仅在列为空/NULL 时写入，**绝不覆盖 DB 已有非空值** ⇒ 可反复执行。
    - 成功后把全量读进模块级缓存，_trade_etf_of/_trade_future_of 后续走内存。
    - 异常只告警不抛：配置读失败不该让行情/估值服务起不来。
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

        # 首次灌值：快照 → DB 空列（不覆盖既有非空值，故可重跑）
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
            logger.info(f"[trade_cols] 首次从快照灌入 {seeded} 个 trade 字段（只填空列）")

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
        # [AI-2026-12-11] 顺便用同一次启动机会把 rate_type/sub_category 快照刷到最新
        #   （模块导入时若主库瞬时不可用会留空，这里补一次，确保 11 只 spot 不退化）
        try:
            _load_registry_from_db(force=True)
        except Exception as e:
            silent_failures.note('services.fund.yaml_registry._load_registry_from_db', e)


# ============================================================================
# [2026-11-28 东哥定] holding_kind = 基金「持仓穿透」种类（oil / india / …），DB 权威。
#   用途：持仓穿透统一入口表按基金种类路由详情页、展示「基金种类」列。
# ============================================================================
_DB_HOLDING_KIND: Dict[str, str] = {}
_HOLDING_KIND_READY = False
_HOLDING_KIND_SEED = {
    "501018": "oil", "160723": "oil", "161129": "oil",  # 三原油
    "164824": "india",                                   # 工银印度
    # [2026-12-13 东哥拍板] QDII日本两只 LOF 进持仓穿透（底层 1320/1346 日本ETF单腿折算）
    "159866": "japan", "513880": "japan",
}


def _ensure_holding_kind_column(db):
    """兼容入口：holding_kind 已在 _ensure_trade_columns 同一连接内补列/灌值/读缓存。

    保留此函数仅为不破坏既有调用点；此处只触发合并函数。
    """
    _ensure_trade_columns(db)


def _holding_kind_of(code) -> str:
    return _DB_HOLDING_KIND.get(str(code or ''), '')


def _trade_etf_of(code) -> str:
    """对冲 ETF 标的：**DB 优先**，启动快照兜底。"""
    c = str(code or '')
    return _DB_TRADE_ETF.get(c, '') or _YAML_TRADE_ETF.get(c, '')


def _trade_future_of(code) -> str:
    """对冲期货标的：**DB 优先**，启动快照兜底。"""
    c = str(code or '')
    return _DB_TRADE_FUTURE.get(c, '') or _YAML_TRADE_FUTURE.get(c, '')


# 模块导入即尝试一次（load_config 内部已兜底，失败只返回空清单，不抛）
_load_registry_from_db()
