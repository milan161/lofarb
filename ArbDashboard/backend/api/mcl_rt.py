# -*- coding: utf-8 -*-
"""[2026-12-25 东哥定] MCL 实时 3s 内存快照（唯一 MCL 连接在 8000，clientId=96）。

8001 实盘监控经 8001 侧 `services.ib_mcl_quote.get_levels`（HTTP 客户端模式）读这里；
8001 不再自连 MCL（旧双进程抢 96 → 326 的根因）。分钟行入库由 ib_mcl_quote 守护线程
写 `mcl_quotes`（与 Nifty 的 gift_nifty_quotes 同职责）。
"""
from fastapi import APIRouter

router = APIRouter(tags=["mcl"])


@router.get("/api/market/mcl/rt")
def mcl_rt(contract: str = ""):
    try:
        from services.ib_mcl_quote import get_snapshot
        return get_snapshot(contract or None)
    except Exception as e:
        return {"ok": False, "reason": f"内部错误: {e}"}
