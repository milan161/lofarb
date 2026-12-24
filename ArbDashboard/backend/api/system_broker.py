import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from datetime import datetime
from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse
from core.bootstrap import popen_script_once as _raw_popen_script_once

def _popen_script_once(cmd, cwd, script_name: str) -> bool:
    return _raw_popen_script_once(cmd, cwd, script_name, on_duplicate=lambda s: system_status.add_milestone('INFO', f'{s} 已在运行，跳过重复启动'))
from core.container import get_container
from services.system_status_service import system_status

logger = logging.getLogger("ArbTest")
router = APIRouter()

LOFTRADER_CHANNEL_BASE = os.environ.get("LOFARB_TRADER_BASE", "http://127.0.0.1:8001")

@router.get("/api/system/accounts")
async def get_accounts():
    """从隐私配置获取交易账号列表供前端渲染，不暴露给Git"""
    try:
        from arbcore.config.account_private import YH_ACCOUNT_LIST
        return {"status": "ok", "data": YH_ACCOUNT_LIST}
    except Exception as e:
        return {"status": "error", "message": str(e), "data": {}}


@router.post("/api/system/accounts")
async def save_accounts(request: Request):
    """保存交易账号列表到 account_private.py"""
    try:
        data = await request.json()
        accounts = data.get("accounts", {})
        
        import os
        import re
        # 定位 account_private.py
        file_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "arbcore", "config", "account_private.py")
        
        if not os.path.exists(file_path):
            return {"status": "error", "message": "account_private.py 不存在"}
            
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
            
        # 构建新的字典字符串
        dict_str = "YH_ACCOUNT_LIST = {\n"
        for k in ["1", "2", "3", "4", "5", "6"]:
            val = accounts.get(k, "")
            label = "备用" if k == "6" else f"周{['一','二','三','四','五'][int(k)-1]}使用"
            dict_str += f'    "{k}": "{val}",  # {label}\n'
        dict_str += "}"
        
        # 使用正则替换
        new_content = re.sub(r'YH_ACCOUNT_LIST\s*=\s*\{[^}]*\}', dict_str, content)
        
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_content)
            
        return {"status": "ok", "message": "账号保存成功，已写入隐私配置"}
    except Exception as e:
        return {"status": "error", "message": f"保存失败: {str(e)}"}


def _notify_trader(channel: str) -> dict:
    """把「点了某通道按键」转发给 8001，让它连自己那份下单通道。

    8001 未启动 / 超时 → 只降级为明确提示，**绝不阻断 8000 自己的行情连接**。
    """
    try:
        import requests
        r = requests.post(
            f"{LOFTRADER_CHANNEL_BASE}/api/system/channel_connect",
            json={"channel": channel}, timeout=30,
        )
        if r.status_code == 200:
            return r.json()
        return {"status": "error", "ready": False,
                "message": f"8001 返回 HTTP {r.status_code}"}
    except Exception as e:
        return {"status": "error", "ready": False,
                "message": f"LOFTrader(8001) 未响应：{e}（下单侧未就绪，行情侧不受影响）"}


def _notify_trader_async(channel: str) -> None:
    """[AI-2026-11-14] fire-and-forget：把「点了 IB」通知 8001，绝不阻塞 8000 响应。

    006_1 已验证的 IB 流程是「点标签 → 变绿 → 等 15–30s 订阅热身」。
    `reconnect_ib` 本身同步跑 3 次试连（每次含 2s sleep），若再**同步** POST
    8001（它自己的 reconnect() 同样阻塞），很容易撞上前端 15s axios 超时，
    把按钮打断 —— 这正是 006_1 里富途端点当年改异步的原因。
    ⇒ 只起 daemon 线程发通知；8001 不在线 / 连不上只记日志，行情侧完全不受影响。
    """
    def _send():
        try:
            r = _notify_trader(channel)
            logger.info("[IB联动] 8001 下单侧: %s", r.get("message", ""))
        except Exception as e:
            logger.info("[IB联动] 8001 下单侧通知失败（行情侧不受影响）: %s", e)

    threading.Thread(target=_send, daemon=True, name=f"notify-trader-{channel}").start()


def _attach_trade_side(payload: dict, channel: str) -> dict:
    """把 8001 下单侧结果并进返回体与里程碑，杜绝「绿灯但下不了单」的假象。

    ⚠️ 刻意**不改** payload['status']：它仍表示 8000 行情侧结果，
       避免破坏 006_1 已验证的 IB 流程（点标签→变绿→等 15–30s 热身）。
       下单侧是否就绪看 trade_side.ready / message / 侧栏里程碑。
    """
    t = _notify_trader(channel)
    ready = bool(t.get("ready"))
    note = (f"[下单侧/{channel}] " + ("就绪" if ready else "未就绪")
            + f"：{t.get('message', '')}")
    payload["trade_side"] = {
        "channel": channel, "ready": ready,
        "status": t.get("status"), "message": t.get("message"),
    }
    payload["message"] = f"{payload.get('message', '')} | {note}"
    system_status.add_milestone("SUCCESS" if ready else "WARNING", note)
    return payload


@router.post("/api/system/reconnect_ib")
async def reconnect_ib():
    """重连 IB - 使用 reconnect() 方法，试连 3 次"""
    try:
        # [V10.1] 重置熔断器
        get_container().market_data_service._circuit_reset('IB')
        if get_container().market_data_service.ib_reader:
            success, msg = get_container().market_data_service.ib_reader.reconnect()
            if success:
                system_status.add_milestone("SUCCESS", msg)
                _notify_trader_async("ib")   # 只通知，不改返回体 / 不阻塞
                return {"status": "ok", "message": msg}
            else:
                system_status.add_milestone("WARNING", msg)
                return {"status": "error", "message": msg}
        else:
            from arbcore.fetchers.ib_reader import IBReader
            reader = IBReader(db_manager=get_container().db)
            get_container().market_data_service.ib_reader = reader
            success, msg = reader.reconnect()
            if success:
                system_status.add_milestone("SUCCESS", msg)
                _notify_trader_async("ib")   # 只通知，不改返回体 / 不阻塞
                return {"status": "ok", "message": msg}
            else:
                system_status.add_milestone("WARNING", msg)
                return {"status": "error", "message": msg}
    except Exception as e:
        system_status.add_milestone("ERROR", f"IB 重连异常: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/system/reconnect_futu")
async def reconnect_futu():
    """重连富途 - 后台线程异步重连，HTTP 立即返回，避免同步阻塞导致前端超时"""
    try:
        # [V10.1] 重置熔断器
        get_container().market_data_service._circuit_reset('富途')

        def _do_reconnect():
            try:
                if get_container().market_data_service.futu_reader:
                    success, msg = get_container().market_data_service.futu_reader.reconnect()
                else:
                    from arbcore.fetchers.futu_reader import FutuReader
                    reader = FutuReader()
                    get_container().market_data_service.futu_reader = reader
                    success, msg = reader.reconnect()
                if success:
                    system_status.add_milestone("SUCCESS", msg)
                    # [AI-2026-08-20] 连上后主动播种订阅+取盘口，否则连上但 prices 空→按钮"无数据"灰
                    get_container().market_data_service._seed_futu_prices()
                else:
                    system_status.add_milestone("WARNING", msg)
            except Exception as e:
                system_status.add_milestone("ERROR", f"富途重连异常: {e}")

        # [AI-2026-08-20] 异步化：reconnect() 同步阻塞最长 ~17s（3×5s 超时+重试间隔），
        # 会先触发前端 15s axios 超时导致按钮"没反应"。改为后台线程跑，HTTP 立即返回，
        # 连接结果经 status 轮询体现在状态栏，符合富途已有 30s 懒重连设计。
        t = threading.Thread(target=_do_reconnect, daemon=True)
        t.start()
        return {"status": "pending", "message": "富途重连中，请稍候在状态栏查看"}
    except Exception as e:
        system_status.add_milestone("ERROR", f"富途重连异常: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/system/reconnect_tdx")
async def reconnect_tdx():
    """[AI-2026-11-14] 点「通达信」：8000 重连 tdx 行情源 + 联动 8001 的 tqcenter 交易通道。

    行情重连部分取回自备份 main.py.bak-20261114:3468；原实现里
    `_smart_ts.trade_manager._init_tdx()` 在剥离后 _smart_ts 零定义、根本跑不到，
    交易侧改由 8001 的 `/api/system/channel_connect` 承担。
    ⚠️ 8000 仍不含任何下单代码；_init_tdx() 只在 8001 进程内发生。
    """
    return _attach_trade_side(_reconnect_tdx_local(), "tdx")


def _reconnect_tdx_local():
    """8000 行情侧重连通达信 fetcher（同步，沿用原实现语义）。"""
    try:
        if not get_container().market_data_service.realtime_manager:
            system_status.add_milestone("WARNING", "实时行情管理器未启动")
            return {"status": "error", "message": "实时行情管理器未启动"}
        rm = get_container().market_data_service.realtime_manager
        tdx = rm.active_fetchers.get('tdx')
        if tdx:
            success, msg = tdx.reconnect()
            if success:
                system_status.add_milestone("SUCCESS", f"通达信行情 {msg}")
                return {"status": "ok", "message": msg}
            system_status.add_milestone("WARNING", f"通达信行情 {msg}")
            return {"status": "error", "message": msg}
        # V10.0 启动时跳过了客户端源，需要新创建实例并注册
        from arbcore.fetchers.realtime.tdx import TdxRealtimeFetcher
        tdx = TdxRealtimeFetcher()
        success, msg = tdx.reconnect()
        if success:
            rm.active_fetchers['tdx'] = tdx
            if rm.symbols:
                tdx.subscribe(rm.symbols)
            system_status.add_milestone("SUCCESS", f"通达信行情 {msg}")
            return {"status": "ok", "message": msg}
        system_status.add_milestone("WARNING", f"通达信行情 {msg}")
        return {"status": "error", "message": msg}
    except Exception as e:
        system_status.add_milestone("ERROR", f"通达信行情重连异常: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/system/reconnect_galaxy")
async def reconnect_galaxy():
    """[AI-2026-11-14] 点「银河QMT」：8000 注册行情侧引用 + 联动 8001 下单侧探测。"""
    return _attach_trade_side(_reconnect_galaxy_local(), "galaxy")


def _reconnect_galaxy_local():
    """银河QMT仅用于下单，不参与行情轮询（8000 侧，原逻辑未改）"""
    try:
        if not get_container().market_data_service.realtime_manager:
            system_status.add_milestone("WARNING", "实时行情管理器未启动")
            return {"status": "error", "message": "实时行情管理器未启动"}
        rm = get_container().market_data_service.realtime_manager
        galaxy = rm.active_fetchers.get('galaxy')
        if galaxy:
            # 已有实例，重新连接
            success, msg = galaxy.reconnect()
        else:
            # [AI-2026-06-29] 首次创建：仅注册到active_fetchers供按钮状态和下单使用，不订阅行情
            from arbcore.fetchers.realtime.galaxy import GalaxyQmtFetcher
            galaxy = GalaxyQmtFetcher()
            rm.active_fetchers['galaxy'] = galaxy
            success, msg = galaxy.reconnect()
        if success:
            # [AI-2026-11-14] 剥离后 8000 侧已无交易内核（lazy_trader_instance 占位变量已删），
            # 原来的 inject_drivers(...) 是死代码 —— 点了只把标签点亮，实际下不了单。
            # 已移除；下单侧由 8001 的 /api/system/channel_connect 接管。
            logger.info("[银河QMT] 8000 行情侧注册完成；下单侧结果见 trade_side")
            system_status.add_milestone("SUCCESS", "银河QMT下单通道正常 (不参与行情)")
            return {"status": "ok", "message": "银河QMT下单通道正常"}
        else:
            system_status.add_milestone("WARNING", msg)
            return {"status": "error", "message": msg}
    except Exception as e:
        logger.warning(f"[银河QMT] 连接失败: {e}")
        system_status.add_milestone("WARNING", f"银河QMT下单通道连接失败: {e}")
        return {"status": "error", "message": f"银河QMT连接失败: {e}"}


@router.post("/api/system/reconnect_guojin")
async def reconnect_guojin():
    """[AI-2026-11-14] 点「国金QMT」：8000 重连行情 fetcher + 联动 8001 按需连 xtquant 下单通道。"""
    return _attach_trade_side(_reconnect_guojin_local(), "guojin")


def _reconnect_guojin_local():
    """重连国金QMT - 使用 reconnect() 方法，试连 3 次（8000 行情侧，原逻辑未改）"""
    try:
        if get_container().market_data_service.realtime_manager:
            rm = get_container().market_data_service.realtime_manager
            guojin = rm.active_fetchers.get('guojin')
            if guojin:
                success, msg = guojin.reconnect()
            else:
                # 懒创建：首次点击时创建实例并注册到管理器
                from arbcore.fetchers.realtime.guojin import GuojinQmtFetcher
                guojin = GuojinQmtFetcher()
                rm.active_fetchers['guojin'] = guojin
                success, msg = guojin.reconnect()
            if success:
                # [AI-2026-06-29] 重连后重新订阅所有已跟踪标的
                if rm.symbols:
                    guojin.subscribe(rm.symbols)
                system_status.add_milestone("SUCCESS", msg)
                return {"status": "ok", "message": msg}
            else:
                system_status.add_milestone("WARNING", msg)
                return {"status": "error", "message": msg}
        else:
            system_status.add_milestone("WARNING", "实时行情管理器未启动")
            return {"status": "error", "message": "实时行情管理器未启动"}
    except Exception as e:
        system_status.add_milestone("ERROR", f"国金QMT重连异常: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/system/reconnect_engine")
async def reconnect_engine():
    res = get_container().market_data_service.restart_realtime_engine()
    return res


@router.post("/api/system/trigger/{task}")
async def trigger_task(task: str):
    import subprocess
    # [AI-2026-06-28] 修复净值补采500错误：daily_updater.py 实际在 scheduler/ 下，不在 arbcore/scripts/
    scripts_dir = os.path.normpath(os.path.join(get_container().backend_dir, "scheduler"))
    # [AI-2026-10-07] 修正：搬入 src/ 后 backend_dir=<repo>/src/ArbDashboard/backend，
    #   仓库根是上溯 3 层（原 "..","..","LOFarb" 会算成 <repo>/src/LOFarb，不存在）。
    #   注：该变量当前未被引用（历史遗留），保留但改对，避免将来误用。
    lofarb_dir = os.path.normpath(os.path.join(get_container().backend_dir, "..", "..", ".."))
    task_map = {
        "011": os.path.join(scripts_dir, "daily_updater.py"),
        "012": [os.path.join(scripts_dir, "daily_updater.py"), "--static-valuation"],
        "nav": [os.path.join(scripts_dir, "daily_updater.py"), "--nav-only"],
        "morning": [os.path.join(scripts_dir, "daily_updater.py"), "--refresh-morning"]
    }
    if task not in task_map:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid task"})

    task_entry = task_map[task]
    if isinstance(task_entry, list):
        script_path = task_entry[0]
        extra_args = task_entry[1:]
    else:
        script_path = task_entry
        extra_args = []
    
    # [V4.1] 尝试多种 Python 路径
    python_exe_candidates = [
        os.path.normpath(os.path.join(get_container().backend_dir, "..", ".venv", "Scripts", "python.exe")),  # ArbDashboard/.venv (正确)
        r"C:\Users\milan\AppData\Local\Programs\Python\Python311\python.exe",  # 系统 Python311
        "python",  # PATH
    ]
    
    python_exe = None
    for candidate in python_exe_candidates:
        if os.path.exists(candidate):
            python_exe = candidate
            logger.info(f"✅ 找到 Python: {python_exe}")
            break
    
    if not python_exe:
        error_msg = "未找到可用的 Python 解释器"
        system_status.add_milestone("ERROR", error_msg)
        logger.error(f"❌ {error_msg}")
        return JSONResponse(status_code=500, content={"status": "error", "message": error_msg})
    
    try:
        logger.info(f"🚀 启动任务 {task}: {script_path}")
        logger.info(f"🐍 Python: {python_exe}")
        
        # [V4.1] 验证路径有效性
        script_dir = os.path.dirname(script_path)
        if not os.path.exists(script_dir):
            error_msg = f"脚本目录不存在: {script_dir}"
            system_status.add_milestone("ERROR", error_msg)
            logger.error(f"❌ {error_msg}")
            return JSONResponse(status_code=500, content={"status": "error", "message": error_msg})
        
        if not os.path.exists(script_path):
            error_msg = f"脚本文件不存在: {script_path}"
            system_status.add_milestone("ERROR", error_msg)
            logger.error(f"❌ {error_msg}")
            return JSONResponse(status_code=500, content={"status": "error", "message": error_msg})
        
        cmd = [python_exe, script_path] + extra_args
        launched = _popen_script_once(cmd, script_dir, os.path.basename(script_path))
        if not launched:
            return {"status": "ok", "message": f"Task {task} already running"}
        system_status.add_milestone("INFO", f"后台任务 {task} 已手动启动")
        logger.info(f"✅ 手动触发任务 {task}: {' '.join(cmd)}")
        if task == "nav":
            pass
            get_container().nav_last_updated["time"] = datetime.now().strftime("%H:%M")
            get_container().nav_last_updated["date"] = datetime.now().strftime("%Y-%m-%d")
        return {"status": "ok", "message": f"Task {task} started in background"}
    except Exception as e:
        error_msg = f"后台任务启动失败: {e}"
        system_status.add_milestone("ERROR", error_msg)
        logger.error(f"❌ {error_msg}")
        return JSONResponse(status_code=500, content={"status": "error", "message": error_msg})


@router.get("/api/system/nav-status")
async def get_nav_status():
    """返回净值最后更新时间，供前端展示提醒"""
    pass
    today = datetime.now().strftime("%Y-%m-%d")
    today_updated = get_container().nav_last_updated.get("date") == today
    # [2026-12-07 东哥定] IB 行情未订阅状态（未买订阅 → XOP 等零 tick 属预期，看板顶部栏常驻提示）
    try:
        from arbcore.fetchers.ib_reader import IB_QUOTE_UNAVAILABLE
        ib_quote = dict(IB_QUOTE_UNAVAILABLE)
    except Exception:
        ib_quote = {"active": False, "symbols": [], "since": ""}
    return {
        "status": "ok",
        "data": {
            "last_updated_time": get_container().nav_last_updated.get("time"),
            "last_updated_date": get_container().nav_last_updated.get("date"),
            "today_updated": today_updated,
            "ib_quote_unavailable": ib_quote
        }
    }


@router.get("/api/system/data-status")
async def get_data_status():
    """返回今日各项数据同步状态（供前端展示）"""
    pass
    today = datetime.now().strftime("%Y-%m-%d")
    sources = {
        "woody_lof_batch": "Woody因子",
        "official_exchange_rate": "官方汇率",
        "futures_data": "期货结算价",
        "jsl_shares_data": "场内份额",
    }
    status = {}
    for key, label in sources.items():
        synced = get_container().db.is_access_synced_today(today, source=key)
        status[key] = {"label": label, "synced": synced}
    status["nav"] = {"label": "基金净值", "synced": False}
    status["morning"] = {"label": "清晨数据", "synced": get_container().morning_refreshed_today}
    # 统计
    morning_ok = all(status[k]["synced"] for k in sources)
    return {
        "status": "ok",
        "data": {
            "sources": status,
            "morning_ready": get_container().morning_refreshed_today,
            "all_morning_done": morning_ok,
            "today": today
        }
    }


# ════════════════════════════════════════════════════════════════════════════
# [2026-12-19 东哥拍板] 启动门禁（开机健康检查）
# ════════════════════════════════════════════════════════════════════════════
# 开机后浏览器先打开 /startup（不是主看板）：逐项列出「开盘前必须就绪的客户端/数据」，
# 全绿才让点「进入主看板」；未就绪默认等待（不误导），另给「跳过等待」（周末调试用）。
# 判据实现全部在 services/startup_readiness.py（实时查库 + 端口/进程/管道探活）。
@router.get("/api/system/startup-readiness")
def get_startup_readiness():
    """启动门禁清单（同步 def：内部有端口探活/查库，FastAPI 自动丢线程池不堵事件循环）。"""
    try:
        from services import startup_readiness
        return {"status": "ok", "data": startup_readiness.collect(get_container())}
    except Exception as e:
        logger.warning(f"startup-readiness 失败: {e}")
        return {"status": "error", "message": str(e), "data": None}


@router.get("/api/system/hrv-nav-check")
def get_hrv_nav_check():
    """[2026-12-24 东哥定] HRV vs 官方NAV 日误差校验（8000 持仓穿透表同源口径：
    HRV@CL2702 / HRV@CL+BZ真实月；10 分钟缓存）。8001 右下角提醒与启动门禁共用。"""
    try:
        from services import startup_readiness
        return {"status": "ok", "data": startup_readiness.collect_hrv_nav(get_container())}
    except Exception as e:
        logger.warning(f"hrv-nav-check 失败: {e}")
        return {"status": "error", "message": str(e), "data": None}


@router.post("/api/system/startup-action")
async def startup_action(request: Request):
    """门禁页两个手动按钮：action = morning（重跑清晨刷新）| pull_arm（立即从 ARM 拉 hsv/冻结价）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    action = str(body.get("action", "")).strip().lower()

    if action == "morning":
        # 复用既有手动任务入口（daily_updater --refresh-morning，进程锁防并发）
        return await trigger_task("morning")

    if action == "pull_arm":
        if os.path.exists("/home/ubuntu/arbtest/database"):
            return {"status": "ok", "message": "ARM 端自身即 hsv 权威，无需从 ARM 拉取"}
        hs = get_container().holding_service
        out = {}
        try:
            out["holding_static"] = await asyncio.to_thread(hs.pull_oil_static_from_arm)
        except Exception as e:  # noqa: BLE001
            out["holding_static"] = {"status": "error", "message": str(e)}
        try:
            out["futures_freeze"] = await asyncio.to_thread(hs.sync_futures_freeze_from_arm)
        except Exception as e:  # noqa: BLE001
            out["futures_freeze"] = {"status": "error", "message": str(e)}
        ok = all((v or {}).get("status") == "ok" for v in out.values())
        return {"status": "ok" if ok else "error",
                "message": "已从 ARM 拉取 hsv/冻结价" if ok else "拉取有失败项，见 data",
                "data": out}

    return JSONResponse(status_code=400,
                        content={"status": "error", "message": f"未知 action: {action!r}"})

