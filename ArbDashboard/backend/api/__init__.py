from fastapi import FastAPI

from api.db_admin import router as db_admin_router
from api.tokyo import router as tokyo_router
from api.penetration import router as penetration_router
from api.etf_silver import router as etf_silver_router
from api.config import router as config_router
from api.dashboard import router as dashboard_router
from api.fund import router as fund_router
from api.commodity import router as commodity_router
from api.system_broker import router as system_broker_router
from api.alerts import router as alerts_router
from api.nifty_rt import router as nifty_rt_router
from api.mcl_rt import router as mcl_rt_router


def register_all_routers(app: FastAPI) -> None:
    app.include_router(db_admin_router)
    app.include_router(tokyo_router)
    app.include_router(penetration_router)
    app.include_router(etf_silver_router)
    app.include_router(config_router)
    app.include_router(dashboard_router)
    app.include_router(fund_router)
    app.include_router(commodity_router)
    app.include_router(system_broker_router)
    app.include_router(alerts_router)
    app.include_router(nifty_rt_router)
    app.include_router(mcl_rt_router)
