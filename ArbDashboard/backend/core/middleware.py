import logging
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse


def _json_sanitize(_obj):
    """把非有限浮点(NaN/±Inf)递归替换为 None，其余原样返回。"""
    if isinstance(_obj, float):
        if _obj != _obj or _obj == float("inf") or _obj == float("-inf"):
            return None
        return _obj
    if isinstance(_obj, dict):
        return {_k: _json_sanitize(_v) for _k, _v in _obj.items()}
    if isinstance(_obj, (list, tuple)):
        return [_json_sanitize(_v) for _v in _obj]
    return _obj


class SafeJSONResponse(JSONResponse):
    """默认响应类：先清洗非有限浮点，再走标准 JSON 序列化。"""

    def render(self, content) -> bytes:
        return super().render(_json_sanitize(content))


DASHBOARD_DENY_PREFIXES = (
    "/api/db/",
    "/api/private/",
    "/api/ledger/",
    "/api/rule_engine/",
    "/api/config/",
    "/api/system/",
    "/api/sync/",
    "/api/bond/",
    "/api/etf-rotation/",
    "/api/trading/",
    "/api/penetration/",
    "/api/india-holdings/",
    "/api/oil/",
    "/api/india-valuation/",
)

DASHBOARD_DENY_EXACT = {
    "/api/tokyo/repush",
    "/api/fund/sync-freeze",
    "/api/fund/sync-usa-etf",
    "/api/fund/oil-refetch-prices",
    "/api/fund/oil-price-freshness",
}

DASHBOARD_DENY_FUND_SUFFIX = (
    "/basket",
    "/history",
    "/holdings",
    "/holding-periods",
    "/holding-valuation",
    "/holding-realtime",
    "/hedge-exposure",
    "/valuation_meta",
    "/reconcile_static_val",
    "/sync-oil-static",
)


def is_dashboard_denied(path: str, dashboard_mode: bool) -> bool:
    """True = 该路径在 DASHBOARD_MODE 下应被后端拒绝。"""
    if not dashboard_mode:
        return False
    if path in DASHBOARD_DENY_EXACT:
        return True
    for prefix in DASHBOARD_DENY_PREFIXES:
        if path.startswith(prefix):
            return True
    if path.startswith("/api/fund/") and path.endswith(DASHBOARD_DENY_FUND_SUFFIX):
        return True
    return False


def register_middlewares(app: FastAPI, dashboard_mode: bool, logger: logging.Logger) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _dashboard_guard(request: Request, call_next):
        if is_dashboard_denied(request.url.path, dashboard_mode):
            logger.warning(f"[DASHBOARD_GUARD] 拒绝 {request.method} {request.url.path}")
            return JSONResponse(
                status_code=403,
                content={"status": "error", "message": "此端点在云端看板节点（DASHBOARD_MODE）已被禁用"},
            )
        return await call_next(request)
