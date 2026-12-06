import asyncio
import logging
import os
from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger("ArbTest")
router = APIRouter()

@router.post("/api/sync/arm_intraday")
async def sync_arm_intraday_api(code: str = Body(default=None)):
    """手动触发从 ARM 同步当日分时到本地（关注基金 162411/164701/161116）。
    前端「同步ARM」按钮调用；SCP 在后台线程池执行，不阻塞事件循环。"""
    try:
        from services.intraday.arm_sync_service import sync_arm_intraday_to_local
        fund_codes = [code] if code else None
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, lambda: sync_arm_intraday_to_local(fund_codes))
        return {"status": result.get("status", "error"), "data": result}
    except Exception as e:
        logger.error(f"手动同步 ARM 分时失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/penetration/funds")
async def list_penetration_funds():
    """支持穿透分析的基金列表。

    [AI-2026-11-24] 原实现读 yaml `penetration_rules`（2026-09-05 手写快照，已废）。
    改为「有季报持仓的基金」——穿透只对季报持仓 + DB 合约腿有意义。
    """
    from services.penetration_service import list_penetration_funds as _funds
    return {'funds': _funds()}


@router.get("/api/penetration/{fund_code}/{period}")
async def get_penetration(fund_code: str, period: str):
    """
    获取基金穿透分析数据

    Args:
        fund_code: 基金代码，如 160723
        period: 报告期，如 2026Q2
    """
    from services.penetration_service import calculate_penetration
    result = calculate_penetration(fund_code, period)

    if 'error' in result:
        return JSONResponse(status_code=404, content=result)

    return {"status": "ok", "data": result}

