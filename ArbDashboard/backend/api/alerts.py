# -*- coding: utf-8 -*-
"""[AI-2026-12-13] 8000 提醒中心 API：本机 + ARM 合并视图，供右下角弹窗轮询。

端点（全部同步 def ⇒ FastAPI 线程池，不阻塞事件循环，红线 15）：
  GET  /api/ops_alerts?limit=30         合并提醒清单 + 汇总
  POST /api/ops_alerts/{id}/ack         单条已读
  POST /api/ops_alerts/ack_all          全部已读
  POST /api/ops_alerts/refresh          强制重拉 ARM（绕过 120s 缓存）
"""
from fastapi import APIRouter, Query

from services import ops_alert_service

router = APIRouter()


@router.get("/api/ops_alerts")
def get_ops_alerts(limit: int = Query(30, ge=1, le=200)):
    try:
        return {"ok": True, **ops_alert_service.merged(limit=limit)}
    except Exception as e:  # 提醒中心故障绝不影响主页面
        return {"ok": False, "alerts": [], "summary": {"error": 0, "warn": 0, "info": 0,
                                                       "total": 0}, "message": str(e)}


@router.post("/api/ops_alerts/refresh")
def refresh_ops_alerts(limit: int = Query(30, ge=1, le=200)):
    try:
        ops_alert_service.fetch_arm_alerts(force=True)
        return {"ok": True, **ops_alert_service.merged(limit=limit)}
    except Exception as e:
        return {"ok": False, "alerts": [], "message": str(e)}


@router.post("/api/ops_alerts/ack_all")
def ack_all_ops_alerts():
    try:
        n = ops_alert_service.ack_all()
        return {"ok": True, "acked": n}
    except Exception as e:
        return {"ok": False, "message": str(e)}


@router.post("/api/ops_alerts/{alert_id}/ack")
def ack_ops_alert(alert_id: int):
    try:
        return {"ok": ops_alert_service.ack(alert_id)}
    except Exception as e:
        return {"ok": False, "message": str(e)}
