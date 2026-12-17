import os
import sys
import time
import logging
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from core.bootstrap import (
    require_project_venv as _require_project_venv,
    enforce_single_instance as _enforce_single_instance,
    setup_logging_and_paths,
    kill_port_owner as _core_kill_port_owner,
    is_script_running as _is_script_running,
    popen_script_once as _popen_script_once,
)
from core.container import AppContainer, set_container
from core.middleware import (
    _json_sanitize,
    SafeJSONResponse as _SafeJSONResponse,
    DASHBOARD_DENY_PREFIXES as _DASHBOARD_DENY_PREFIXES,
    DASHBOARD_DENY_EXACT as _DASHBOARD_DENY_EXACT,
    DASHBOARD_DENY_FUND_SUFFIX as _DASHBOARD_DENY_FUND_SUFFIX,
    is_dashboard_denied as _core_is_dashboard_denied,
    register_middlewares,
)

_require_project_venv(__file__)
_enforce_single_instance()

START_TIME = time.time()
_boot_ctx = setup_logging_and_paths(os.path.dirname(os.path.abspath(__file__)))
backend_dir = _boot_ctx["backend_dir"]
workspace_root = _boot_ctx["workspace_root"]
project_root = _boot_ctx["project_root"]
repo_root = _boot_ctx["repo_root"]
logs_dir = _boot_ctx["logs_dir"]
logger = _boot_ctx["logger"]

lof_is_running = False
DASHBOARD_MODE = os.environ.get("ARB_DASHBOARD_MODE", "0") == "1"
if DASHBOARD_MODE and sys.platform == "win32":
    logger.warning(
        "⚠️ [DASHBOARD_MODE] 检测到 ARB_DASHBOARD_MODE=1 且运行在 Windows 本机。"
        "此模式仅供 ARM 云端展示副本使用：会跳过 Woody 因子/汇率中间价等本地采集、改读 VPS 落库数据；"
        "本地部署请 unset 该变量或设为 0，否则看板将长期无数据。"
    )

logger.info("[V10.0] 跳过 TQ 全局初始化（通达信待用户手动连接）")

from arbcore.database.db_manager import _resolve_db_path, check_master_db, DatabaseManager

root_db_path = _resolve_db_path()
tran_db_path = os.path.join(os.path.dirname(root_db_path), "arb_tran.db")
logger.info(f"📂 Using database at {root_db_path}")

_db_ok, _db_problems = check_master_db(root_db_path)
if _db_ok:
    logger.info(f"✅ [DB-GUARD] 主库自检通过: {root_db_path}")
else:
    for _p in _db_problems:
        logger.critical(f"🚨 [DB-GUARD] 主库自检失败: {_p}")
    logger.critical(f"🚨 [DB-GUARD] 解析路径: {root_db_path}")
    logger.critical("🚨 [DB-GUARD] 排查方向：ARB_MASTER_DB 环境变量 / _shared 布局 / 是否发生目录搬迁")
    if os.environ.get("ARB_DB_GUARD", "").strip().lower() == "warn":
        logger.critical("⚠️ [DB-GUARD] ARB_DB_GUARD=warn → 仅告警并继续启动（可能连到空库/错库，后果自负）")
    else:
        raise RuntimeError("主库自检失败，拒绝启动：" + "；".join(_db_problems))

logger.info(f"📁 Project root: {project_root}")

from services.fund_service import FundService, _get_ag0_future_quote, _get_m0_future_quote
from services.config_service import ConfigService
from services.market_data_service import MarketDataService
from services.system_status_service import system_status
from services.dashboard_snapshot_service import DashboardSnapshotService
from services.config_manager_service import ConfigManagerService
from services.etf_rotation_service import ETFRotationService
from services.holding_service import HoldingService

logger.info("Core modules imported successfully")

db = DatabaseManager(db_path=root_db_path, include_trading=False)
if DASHBOARD_MODE:
    tran_db = DatabaseManager(db_path=":memory:", include_trading=True)
    logger.info("🛡️ [DASHBOARD_MODE] 交易库已禁用：改用内存库，不落盘、不创建 arb_tran.db")
else:
    tran_db = DatabaseManager(db_path=tran_db_path, include_trading=True)

config_service = ConfigService(db)
trading_service = None
_nav_last_updated = {"time": None, "date": None}
_nav_scheduled_today_date = ""
_morning_refreshed_today = False
_morning_refresh_time = None
market_data_service = MarketDataService(db)
# [2026-12-15 东哥定·方案A] 8000 展示进程：IB 无价时用富途兜底【仅显示】，不看下单。
# 物理隔离：8001 下单进程走自己的 runtime.py，不置此标志 ⇒ 下单链 fail-closed 一行未动。
market_data_service.display_futu_fallback = True
fund_service = FundService(db, market_data_service=market_data_service, config_service=config_service)
holding_service = HoldingService(db, market_data_service=market_data_service)
dashboard_snapshot_service = DashboardSnapshotService(
    fund_service,
    market_data_service=market_data_service,
)
config_manager_service = ConfigManagerService(project_root)
etf_rotation_service = ETFRotationService(
    db, market_data_service=market_data_service, fund_service=fund_service,
    dashboard_snapshot_service=dashboard_snapshot_service)  # [2026-12-12] 只读后台快照，不在接口内重算全量估值

container = AppContainer(
    backend_dir=backend_dir,
    project_root=project_root,
    repo_root=repo_root,
    logs_dir=logs_dir,
    dashboard_mode=DASHBOARD_MODE,
    root_db_path=root_db_path,
    tran_db_path=tran_db_path,
    db=db,
    tran_db=tran_db,
    config_service=config_service,
    market_data_service=market_data_service,
    fund_service=fund_service,
    holding_service=holding_service,
    dashboard_snapshot_service=dashboard_snapshot_service,
    config_manager_service=config_manager_service,
    etf_rotation_service=etf_rotation_service,
    start_time=START_TIME,
)
set_container(container)

from scheduler.runtime_tasks import lifespan, _print_data_source_banners

_docs_kwargs = ({"docs_url": None, "redoc_url": None, "openapi_url": None}
                if DASHBOARD_MODE else {})
app = FastAPI(
    title="ArbTest API",
    version="1.0.0",
    lifespan=lifespan,
    default_response_class=_SafeJSONResponse,
    **_docs_kwargs,
)


def _is_dashboard_denied(path: str) -> bool:
    return _core_is_dashboard_denied(path, DASHBOARD_MODE)


register_middlewares(app, DASHBOARD_MODE, logger)

from api import register_all_routers
register_all_routers(app)

# 兼容历史外部引用重导出
from services.runtime_helpers import sync_config_to_db as _sync_config_to_db
from services.runtime_helpers import refresh_holding_rt_funds as _refresh_holding_rt_funds
from api.system_broker import _notify_trader, _notify_trader_async, _attach_trade_side

NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0, pragma: no-cache"}

class NoCacheStaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers.update(NO_CACHE_HEADERS)
        return response

# 优先查找上一级目录的 frontend/dist
frontend_dist_path = os.path.join(workspace_root, "frontend", "dist")

if os.path.exists(frontend_dist_path):
    assets_dir = os.path.join(frontend_dist_path, "assets")
    if os.path.exists(assets_dir):
        logger.info(f"Detected frontend dist at {frontend_dist_path}, mounting static files.")
        app.mount("/assets", NoCacheStaticFiles(directory=assets_dir), name="assets")
    # SPA Fallback: 用 middleware 代替 catch-all 路由，避免拦截 /api/* 请求
    from starlette.middleware.base import BaseHTTPMiddleware
    class SPAMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            if response.status_code == 404:
                path = request.url.path
                # 静态资源和 API 不做 fallback
                if path.startswith("/api/") or path.startswith("/assets/"):
                    return response
                return FileResponse(os.path.join(frontend_dist_path, "index.html"), headers=NO_CACHE_HEADERS)
            return response
    app.add_middleware(SPAMiddleware)



def kill_port_owner(port: int):
    _core_kill_port_owner(port, logger)


if __name__ == "__main__":
    kill_port_owner(8000)
    _bind_host = (os.environ.get("ARBDASH_BIND_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    uvicorn.run(app, host=_bind_host, port=8000, log_level="info", access_log=False)
