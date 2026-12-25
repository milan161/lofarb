# -*- coding: utf-8 -*-
"""[2026-12-25 东哥定] Nifty 延迟流 3s 内存快照（全系统唯一 Nifty 连接在本进程，clientId=92）。

8001 实盘监控盘口表+曲线读这里（经 8001 /api/arb_radar/nifty_quote 薄客户端转发）。
只读内存，不读库不写库；分钟行入库由 ib_nifty_collector 守护线程负责（与本接口无关）。
"""
from fastapi import APIRouter

router = APIRouter(tags=["nifty"])


@router.get("/api/market/nifty/rt")
def nifty_rt():
    try:
        from arbcore.fetchers.ib_nifty_collector import get_snapshot
        return get_snapshot()
    except Exception as e:
        return {"ok": False, "reason": f"内部错误: {e}"}
