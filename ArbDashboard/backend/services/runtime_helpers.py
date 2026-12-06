import logging
from core.container import get_container

logger = logging.getLogger("ArbTest")

OIL_RT_FUNDS = ["160723", "161129", "501018"]
_OIL_RT_LAST_GOOD: dict[str, dict[str, float]] = {}
_OIL_RT_MAX_JUMP = 0.05
HOLDING_RT_FUNDS: dict[str, list[str]] = {"oil": [], "india": []}


def refresh_holding_rt_funds(holding_service=None):
    """从 DB holding_kind 刷新分组清单（DB 权威）。支持显式注入 holding_service 以便单测。"""
    try:
        svc = holding_service if holding_service is not None else get_container().holding_service
        codes = svc.holding_fund_codes()
        kinds = {}
        conn = svc._get_conn()
        try:
            for c, k in conn.execute(
                "SELECT fund_code, holding_kind FROM unified_fund_list "
                "WHERE holding_kind IS NOT NULL AND TRIM(holding_kind)<>''"
            ):
                kinds[str(c)] = str(k).strip()
        finally:
            conn.close()
        grouped = {"oil": [], "india": []}
        for c in codes:
            grouped.setdefault(kinds.get(c, ""), []).append(c)
        HOLDING_RT_FUNDS.clear()
        HOLDING_RT_FUNDS.update(grouped)
        logger.info(f"[holding_rt] 分组清单就绪: {HOLDING_RT_FUNDS}")
    except Exception as e:
        logger.warning(f"[holding_rt] 分组清单刷新失败（降级空组）: {e}")


def holding_kind_of_fund(code: str) -> str:
    """该基金的实时估值口径分组（oil/india/''），未命中返回空串（走原油默认）。"""
    for kind, codes in HOLDING_RT_FUNDS.items():
        if str(code) in codes:
            return kind
    return ""


def sync_config_to_db(config_manager_service=None, db=None):
    """同步 YAML 配置到主库 unified_fund_list。支持显式注入依赖以便单测。"""
    try:
        if config_manager_service is None or db is None:
            c = get_container()
            config_manager_service = config_manager_service or c.config_manager_service
            db = db or c.db
        cfg = config_manager_service.load_config()
        db.sync_unified_fund_list(cfg.get("funds", []))
    except Exception as e:
        logger.error(f"[配置同步] YAML→数据库失败: {e}")
