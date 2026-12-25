import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from fastapi import FastAPI
from core.bootstrap import is_script_running as _is_script_running, popen_script_once as _raw_popen_script_once

def _popen_script_once(cmd, cwd, script_name: str) -> bool:
    return _raw_popen_script_once(cmd, cwd, script_name, on_duplicate=lambda s: system_status.add_milestone('INFO', f'{s} 已在运行，跳过重复启动'))
from core.container import get_container
from services.system_status_service import system_status

logger = logging.getLogger("ArbTest")


from services.runtime_helpers import (
    refresh_holding_rt_funds as _refresh_holding_rt_funds,
    sync_config_to_db as _sync_config_to_db,
)


def _print_data_source_banners():
    """启动后统一打印各数据源连接状态（清晰的双层提醒标志）并写入里程碑日志"""
    rt = get_container().market_data_service.realtime_manager
    active = rt.active_fetchers if rt else {}

    def _is_fetcher_connected(fetcher) -> bool:
        """检查实时行情 fetcher 是否真正已连接（不为 None、未 disabled）"""
        if fetcher is None:
            return False
        if getattr(fetcher, 'disabled', False):
            return False
        if getattr(fetcher, 'is_connected', True) is False:
            return False
        return True

    # [AI-2026-10-10] guojin/galaxy（QMT 交易客户端）已剥离至 LOFTrader，不再显示其连接状态 banner
    sources = [
        ("tdx",    "通达信",  _is_fetcher_connected(active.get("tdx")),
         "请点击左侧'通达信'按钮启动"),
        ("ib",     "IB 盈透证券",
         get_container().market_data_service.ib_reader is not None and getattr(get_container().market_data_service.ib_reader, 'connected', False),
         "请点击左侧'IB'按钮启动"),
        ("futu",   "富途 OpenD",
         get_container().market_data_service.futu_reader is not None and not getattr(get_container().market_data_service.futu_reader, 'disabled', True),
         "请点击左侧'富途'按钮启动"),
    ]

    for key, label, available, hint in sources:
        if available:
            logger.info(f"{label} 连接正常")
            system_status.add_milestone("SUCCESS", f"{label} 连接正常")
        else:
            # [AI-2026-10-09 东哥拍板] 未连接属**异常态**（连接正常才是 INFO）
            #   ⇒ 升 WARNING + ⚠️ 前缀，避免刷屏时被当成常态静默滑过
            logger.warning(f"⚠️ {label} 待连接")
            system_status.add_milestone("WARNING", f"{label} {hint}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting ArbTest Backend lifespan...")
    # [2026-12-25] Ctrl+C 第一下就全量断 IB（ib_reader/gift/mcl），防 Gateway 残留连接
    try:
        from arbcore.utils.ib_conn_registry import install_exit_handlers as _ib_exit_hooks
        _ib_exit_hooks()
    except Exception as e:
        logger.debug("[ib-registry] 安装退出钩子失败（忽略）: %s", e)
    # [2026-11-28 东哥定] 刷新统一持仓穿透实时估值清单（DB holding_kind 分组）
    try:
        _refresh_holding_rt_funds()
    except Exception as e:
        logger.warning(f"[holding_rt] 启动刷新失败(忽略): {e}")
    # [2026-08-27] 启动即后台判断历史分时是否就绪（本地不采，ARM/AMD 采后回传）
    # [2026-12-04 东哥定] 改为一次性历史就绪判断：本地已有非今天分钟行 → 设FLAG永不再连ARM；
    #   只有本地完全没有历史才补一次。当天曲线纯本机3s tick，交易时段零 ssh。
    try:
        from services.intraday.arm_sync_service import ensure_history_ready
        threading.Thread(target=ensure_history_ready, daemon=True).start()
    except Exception as e:
        logger.warning(f"启动 ARM 历史就绪判断线程启动失败(忽略): {e}")
    try:
        # 1. [核心策略] 启动即运行一次 011 数据更新（异步，不需要通达信）
        # 011只读取历史数据并写入数据库，与通达信实时行情不冲突
        async def run_011_first():
            if sys.platform != "win32":
                logger.info("📊 [Cloud] 云端部署环境，静默跳过 011 本地数据更新任务")
                system_status.add_milestone("INFO", "云端部署，跳过本地数据同步")
                # [AI-2026-08-25] ARM 启动时从 YAML 同步基金列表到 DB，保证独立性
                try:
                    _sync_config_to_db()
                    logger.info("✅ [Cloud] YAML→DB 基金列表同步完成")
                except Exception as e:
                    logger.error(f"❌ [Cloud] YAML→DB 同步失败: {e}")
                return

            # [AI-2026-10-11 东哥拍板] 非交易日（周末/法定假期）**不起 011 子进程**。
            # 背景：启动即跑 011 是「后端一重启就拉一次数据」的入口，但它原先**不看交易日**；
            #   而 daily_updater.run() 的默认分支原会在周末跑一套轻量采集 ⇒ 周日重启后端
            #   就会空跑 + 触发「VPS 今日无数据」噪音。
            #   daily_updater.run() 侧已加同样的交易日门控（双保险）；这里提前拦掉，
            #   连子进程与日志文件都不产生。判据与 daily_updater 同口径
            #   （arbcore.utils.market_calendar.is_trading_day，日历不可用时退回周末判断）。
            try:
                from arbcore.utils.market_calendar import is_trading_day as _is_td_011
                _now_011 = datetime.now()
                try:
                    _td_011 = _is_td_011('A_SHARE', _now_011.date())
                except Exception:
                    _td_011 = _now_011.weekday() < 5
                if not _td_011:
                    logger.info(f"📅 [{_now_011.strftime('%Y-%m-%d')}] 非A股交易日，跳过启动时 011 数据更新")
                    system_status.add_milestone("INFO", "非交易日，跳过 011 数据更新")
                    return
            except Exception as _e_011:
                logger.warning(f"011 交易日门控不可用({_e_011})，按原样启动")

            logger.info("📊 启动时自动运行 011 数据更新任务...")
            system_status.add_milestone("INFO", "启动时自动运行 011 数据更新")
            print("daily_updater 即将启动...")
            # [AI-2026-06-28] 修复：daily_updater.py 在 scheduler/ 下，不在 arbcore/scripts/
            scripts_dir = os.path.normpath(os.path.join(get_container().backend_dir, "scheduler"))
            script_path = os.path.join(scripts_dir, "daily_updater.py")
            
            # [V4.1] 尝试多种 Python 路径 — 统一使用 ArbDashboard/.venv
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
            
            if python_exe and os.path.exists(script_path):
                try:
                    if _popen_script_once([python_exe, script_path], scripts_dir, "daily_updater.py"):
                        logger.info("011 任务已在后台启动 (daily_updater)")
                        system_status.add_milestone("SUCCESS", "011 数据更新任务已启动")
                except Exception as e:
                    logger.error(f"011 任务启动失败: {e}")
                    system_status.add_milestone("ERROR", f"011 任务启动失败: {e}")
            else:
                logger.info(f"ℹ️ 未检测到 011 脚本，跳过自动更新")
                system_status.add_milestone("INFO", "未检测到 011 脚本，跳过自动更新")
        
        asyncio.create_task(run_011_first())

        # [AI-2026-10-10] 分时数据依赖 ARM milestone 已移除（纯噪声，无功能影响）
        # 3. 启动实时行情引擎（延迟10秒，等 011 任务先跑起来）
        # 011 需要 1-2 分钟，通达信可以稍后启动
        await get_container().dashboard_snapshot_service.start()
        system_status.add_milestone("SUCCESS", "Dashboard 快照服务已启动")

        async def start_mds_later():
            await asyncio.sleep(10)
            try:
                get_container().market_data_service.realtime_manager.start()
                logger.info("实时行情引擎已在后台启动")
                system_status.add_milestone("SUCCESS", "实时行情引擎已启动")

                # [AI-2026-08-02] 云端看板：无头环境无前端触发订阅，启动即播种全部基金代码，使实时行情流动
                # [AI-2026-09-22] 美股订阅清单统一走 MarketDataService._get_futu_symbols() 单一出口，
                # 不再在此本地重复实现。旧写法两处都踩坑：
                #   ① 读 data_source_config.ib_config.whitelist —— 该行是 2026-06-11 旧架构的遗留副本
                #      （写入路径 get_container().config_service.update_ib_symbols 已于 2026-06-12 删除，值冻结在
                #       2026-06-10 的 6 只），权威早已迁至 yaml ib_core_symbols；
                #   ② 篮子 SQL 把列名写成 symbol（库实为 underlying_symbol）→ 恒抛异常被 except 吞掉。
                #   两者叠加 ⇒ 云端长期只订到 6 只，缺 SLV/XBI/VGT/XLY/KWEB，IB 真出问题切不过去。
                if os.environ.get('ARB_DASHBOARD_MODE', '0') == '1':
                    try:
                        import sqlite3
                        _con = sqlite3.connect(get_container().root_db_path)
                        _lof = [r[0] for r in _con.execute("SELECT fund_code FROM unified_fund_list")]
                        _con.close()
                        _us = get_container().market_data_service._get_futu_symbols()
                        get_container().market_data_service.realtime_manager.subscribe(_lof)
                        if get_container().market_data_service.futu_reader and not getattr(get_container().market_data_service.futu_reader, 'disabled', True):
                            get_container().market_data_service.futu_reader.get_prices(_us)
                        logger.info(f"[get_container().dashboard_mode] 已播种实时订阅: A股{len(_lof)}只, 美股ETF{len(_us)}只")
                    except Exception as e:
                        logger.warning(f"[get_container().dashboard_mode] 实时订阅播种失败: {e}")
            except Exception as e:
                logger.error(f"实时行情引擎启动失败: {e}")
                system_status.add_milestone("ERROR", f"实时行情引擎启动失败: {e}")

            # 延迟获取各数据源连接状态，确保所有异步初始化已完成
            await asyncio.sleep(2)
            _print_data_source_banners()
            
            # [2026-12-20 东哥拍板] 启动门禁 /startup 已取代手点券商按钮：客户端先起，
            # market_data_service 的 IB/富途守护线程本地/云端都常驻，自动连接 + 断线自愈。
            system_status.add_milestone("INFO", "💡 启动门禁 /startup 检查客户端与数据；IB/富途/银河QMT 起好后程序自动连接")

            # [2026-12-20] 云端一次性主动重连IB保留（本地由守护线程探端口自动连，不再手点侧栏按钮）。
            if os.environ.get('ARB_DASHBOARD_MODE', '0') == '1':
                try:
                    if get_container().market_data_service.ib_reader:
                        success, msg = get_container().market_data_service.ib_reader.reconnect()
                        if success:
                            logger.info(f"✅ IB Gateway 自动连接成功")
                            system_status.add_milestone("SUCCESS", "IB Gateway 自动连接成功")
                        else:
                            logger.info(f"ℹ️ IB Gateway 自动连接跳过: {msg}")
                            system_status.add_milestone("INFO", f"IB Gateway 未检测到: {msg}")
                except Exception as e:
                    logger.warning(f"IB 自动连接异常: {e}")
        
        asyncio.create_task(start_mds_later())

        # [AI-2026-10-09 东哥拍板] SignalDetector 已废弃删除（2026-08-22），
        #   下方 `signal_detector = None` 恒为 None ⇒ 这段 if/else 是**永假的死分支**，
        #   每启必刷两条「未加载」噪音（其中一条还塞进用户可见的 System Milestone）。
        #   策略引擎现由 LOFTrader(:8001) 的 rule_engine 独占（避免双进程双下单）。
        #   ⇒ 整段删除，不再打这两条日志。

        # 5. 定义脚本路径和 Python 查找的公共函数
        def _get_scripts_dir():
            # [AI-2026-06-28] daily_updater.py 在 scheduler/ 下
            return os.path.normpath(os.path.join(get_container().backend_dir, "scheduler"))
        def _find_python():
            # [AI-2026-08-17] 跨平台稳健版：优先复用当前进程解释器（main.py 已被 .venv 护栏锁定，
            # sys.executable 必为装齐 apscheduler/ibapi/xtquant 依赖的 venv python），Windows/Linux/macOS 通用，零路径猜测。
            if getattr(sys, 'executable', None) and os.path.exists(sys.executable):
                return sys.executable
            # 兜底（极少触发）：跨平台查找 venv / 系统 python
            import shutil
            for sub in ("Scripts", "bin"):
                cand = os.path.normpath(os.path.join(get_container().backend_dir, "..", ".venv", sub, "python.exe" if os.name == 'nt' else "python"))
                if os.path.exists(cand):
                    return cand
            for cmd in ("python3", "python"):
                found = shutil.which(cmd)
                if found:
                    return found
            return None
        def _run_daily_updater(args_list):
            sd = _get_scripts_dir()
            sp = os.path.join(sd, "daily_updater.py")
            pe = _find_python()
            if pe and os.path.exists(sp):
                return _popen_script_once([pe, sp] + args_list, sd, "daily_updater.py")
            return False

        # 6. [V9.0] 09:18 清晨自动刷新 Woody/汇率/VPS（就绪探测 + 重试，拿到当天真实数据才算完成）
        # [AI-2026-08-02] 触发时刻可配：ARB_MORNING_REFRESH_AT="HH:MM"。
        # [AI-2026-12-16 东哥拍板] 本机默认 09:25 → **09:18**（要开盘前拿到当天 woody/汇率，主看板显示实时估值）；
        #   ARM 侧用 Environment=ARB_MORNING_REFRESH_AT=09:25 覆盖，保持 09:25 不变（本轮不推 ARM 代码）。
        # [2026-12-19 东哥拍板 A] 开机时间不确定：启动后**先立即探测一次**（不再先空睡 60s）；
        #   已过点且未就绪 → 2 秒内就触发 --refresh-morning，晚开机（09:25/10:00）不必再多等 1 分钟。
        # 🔴 关键：woody API / 官方中间价各有发布时窗，到 09:18 未必都已就绪，单次触发可能抓空；
        #   老逻辑「触发即标记完成」会锁死到 18:00。故改为**就绪探测 + 重试**：
        #   每 60s 检查当天 woody(fund_daily_factors) + 中间价(exchange_rate.usd_cny_mid) 是否真落库；
        #   没拿到就重跑 --refresh-morning（清标记重抓，进程锁防并发），拿到真实当天数据才标记完成；
        #   45 分钟仍拿不到 → 告警放弃。宁缺毋假：**绝不回退上一交易日中间价、绝不造假行**（东哥 12-16 铁律）。
        _mr_at = os.environ.get('ARB_MORNING_REFRESH_AT', '09:18')
        try:
            _MR_H, _MR_M = (int(x) for x in _mr_at.split(':'))
        except Exception:
            logger.warning(f"⚠️ [清晨刷新] ARB_MORNING_REFRESH_AT='{_mr_at}' 格式错误，回退 09:18")
            _MR_H, _MR_M = 9, 18

        def _morning_data_ready(today: str) -> tuple:
            """当天 woody 因子 + 官方中间价是否都已落库（只认真实当天数据，不回退旧值）。"""
            try:
                _con = sqlite3.connect(get_container().root_db_path, timeout=5)
                try:
                    _woody_n = _con.execute(
                        "SELECT COUNT(*) FROM fund_daily_factors WHERE date=?", (today,)).fetchone()[0]
                    _fx_row = _con.execute(
                        "SELECT usd_cny_mid FROM exchange_rate WHERE date=?", (today,)).fetchone()
                finally:
                    _con.close()
                _fx_v = _fx_row[0] if _fx_row else None
                _ok = (_woody_n > 0) and (_fx_v is not None and float(_fx_v) > 0)
                return _ok, f"woody={_woody_n}行 usd_cny_mid={_fx_v}"
            except Exception as _e:
                return False, f"就绪探测异常({_e})"

        async def morning_refresh_scheduler():
            _first_try = None  # 本轮首次触发时刻（45min 超时保护）
            _boot_probe = True  # [2026-12-19 A] 启动后先立即探测一次（原实现先空睡 60s）
            while True:
                await asyncio.sleep(2 if _boot_probe else 60)
                _boot_probe = False
                now = datetime.now()
                # [AI-2026-10-12 东哥拍板] 仅周日跳过，周六放行——VPS crontab 每天跑，
                # 周五美股数据必须周六清晨收（daily_updater 门控会走 _weekend_vps_pull_only）。
                if now.weekday() == 6:
                    get_container().morning_refreshed_today = False
                    _first_try = None
                    continue
                today = now.strftime("%Y-%m-%d")
                if get_container().morning_refreshed_today and today != get_container().morning_refresh_time:
                    get_container().morning_refreshed_today = False  # 新的一天
                    _first_try = None
                if get_container().morning_refreshed_today:
                    continue
                if not (now.hour >= _MR_H and (now.hour > _MR_H or now.minute >= _MR_M)):
                    continue
                # 就绪探测（丢线程，避免 async 内同步 DB 阻塞事件循环）
                _ok, _detail = await asyncio.to_thread(_morning_data_ready, today)
                if _ok:
                    get_container().morning_refreshed_today = True
                    get_container().morning_refresh_time = today
                    logger.info(f"✅ [清晨刷新] 当天 woody/汇率已就绪（{_detail}），完成 @ {now.strftime('%H:%M:%S')}")
                    system_status.add_milestone("SUCCESS", f"⏰ 清晨数据就绪（{_detail}）")
                    _first_try = None
                    continue
                # 未就绪：已有 daily_updater 在跑则等下一轮，避免并发堆积
                if _is_script_running("daily_updater.py"):
                    continue
                if _first_try is None:
                    _first_try = now
                    logger.info(f"⏰ [清晨刷新] 到点启动（当天数据未就绪：{_detail}）@ {_MR_H:02d}:{_MR_M:02d}")
                    system_status.add_milestone("INFO", f"⏰ {_MR_H:02d}:{_MR_M:02d} 自动清晨数据刷新（当天数据未就绪，重试中）")
                if (now - _first_try).total_seconds() > 45 * 60:
                    get_container().morning_refreshed_today = True
                    get_container().morning_refresh_time = today
                    logger.warning(f"⚠️ [清晨刷新] 重试 45 分钟仍未拿到当天 woody/汇率（{_detail}），放弃（不回退旧值、不造假行）")
                    system_status.add_milestone("WARNING", "清晨刷新 45 分钟未拿到当天 woody/汇率，已放弃")
                    _first_try = None
                    continue
                if _run_daily_updater(["--refresh-morning"]):
                    _round = int((now - _first_try).total_seconds() // 60) + 1
                    logger.info(f"✅ [清晨刷新] 已启动 --refresh-morning（第 {_round} 轮，{_detail}）")

        # [AI-2026-08-02] 总开关：设 ARB_NO_DAILY_UPDATER=1 可完全不注册清晨刷新定时器。
        # 用途：某个部署副本不需要自己触发 daily_updater（例如纯展示副本、或由外部 cron 统一调度）。
        # 注意：ARM 已配通东京 VPS 后，清晨刷新是其静态因子的唯一自动更新入口，
        #      在 ARM 上开启此开关会让静态数据重新变死，请谨慎。
        if os.environ.get('ARB_NO_DAILY_UPDATER', '0') == '1':
            logger.info("⏸️ [清晨刷新] 已被 ARB_NO_DAILY_UPDATER=1 禁用，定时器未注册")
        else:
            asyncio.create_task(morning_refresh_scheduler())
            logger.info(f"⏰ [清晨刷新] 定时器已注册 ({_MR_H:02d}:{_MR_M:02d} 自动刷新 Woody/汇率/VPS)")

        # 7. [V9.0] 净值定时更新：下午 18:00 / 19:30 / 21:00 自动补跑 step4
        _nav_slot_done = set()
        
        async def nav_update_scheduler():
            run_at = ["18:00", "19:30", "21:00"]
            while True:
                await asyncio.sleep(300)
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                # [2026-12-06 东哥定·周末净值空窗修复] 原周末 continue 直接不发 --nav-only，
                #   是三道周末停摆的第一道。现配合 daily_updater._weekend_vps_pull_only()
                #   已加入 step4_fetch_lof_market()（LOF净值采集）一起放行：
                #   · 周六 18/19:30/21:00 触发 → 门控周六路径 → 周末补拉含 step4 → QDII T+1 净值补上；
                #   · 周日触发 → 门控 `now.weekday()!=5 return` 直接停跑，无害（周六已补一次足够）。
                #   QDII 东财补位自带「每基金每天≤1次 + 21:00 时点」限频，不会频繁打外站。
                if today != get_container().nav_scheduled_today_date:
                    get_container().nav_scheduled_today_date = today
                    _nav_slot_done.clear()
                    get_container().nav_last_updated = {"time": None, "date": None}
                hm = now.strftime("%H:%M")
                for slot in run_at:
                    if slot not in _nav_slot_done and hm >= slot:
                        _nav_slot_done.add(slot)
                        logger.info(f"⏰ [自动净值更新] 触发定时 {slot} 净值更新...")
                        system_status.add_milestone("INFO", f"⏰ 定时净值更新 ({slot})")
                        if _run_daily_updater(["--nav-only"]):
                            get_container().nav_last_updated["time"] = now.strftime("%H:%M")
                            get_container().nav_last_updated["date"] = today
                            logger.info(f"✅ [自动净值更新] 定时 {slot} 已启动 --nav-only")
                        elif _is_script_running("daily_updater.py"):
                            # [AI-2026-11-11] 同「清晨刷新」：防重跳过不是失败，别打 WARNING。
                            logger.info("ℹ️ [自动净值更新] daily_updater 已在运行，跳过重复启动（非失败）")
                        else:
                            logger.warning("⚠️ [自动净值更新] 启动失败")
        
        asyncio.create_task(nav_update_scheduler())
        logger.info("⏰ [自动净值更新] 定时器已注册 (18:00 / 19:30 / 21:00)")

        # 7.2 [2026-12-16 东哥拍板] QDII日本 HSV 下午拉回（本机专用）。
        #
        # 背景：东京 15:30 JST 收盘 = 北京 14:30，当天底层 ETF 收盘价下午即定格；
        #   ARM `japan-eod-refresh.timer`（Mon..Fri 15:20）采价 + 重算 HSV 落 ARM 库。
        #   但本机 `step13_oil_data_sync` 只在「收盘后/清晨刷新/周末补拉」三处触发，
        #   下午没有入口 ⇒ ARM 15:20 算完，本机要等次日清晨才见到当天 HSV。
        #   原油不受影响（美股 04:00 才收盘，本来就该隔夜），日本是唯一「当天下午能出」的品类。
        #
        # 本调度器 15:40（ARM 15:20 之后留 20 分钟）调 pull_oil_static_from_arm 拉回，
        #   使本机持仓穿透页当天下午即显示 T 日 HSV。
        # 🔴 仅本机注册（ARM 自身即权威源，无需拉自己；且 ARM 上跑会 ssh 到自己失败）。
        # 🔴 必须 to_thread：pull_oil_static_from_arm 内含同步 ssh 子进程（20s 超时），
        #   直接 await 会卡死单 worker 事件循环（与 /sync-oil-static 同款事故）。
        try:
            # ARM 判定与 holding_service._is_arm_runtime 同源（ARM 上该路径存在）：
            # ARM 自身即 hsv 权威源，不需拉自己；且 ARM 上 ssh arm 会失败。
            if not os.path.exists("/home/ubuntu/arbtest/database"):
                _jp_pull_done = set()

                async def _japan_hsv_pull_loop():
                    """Mon..Fri 15:40 后拉回 ARM 算好的日本四只 HSV（当日幂等，只跑一次）。"""
                    while True:
                        await asyncio.sleep(300)
                        _now = datetime.now()
                        if _now.weekday() >= 5:
                            continue
                        _today = _now.strftime("%Y-%m-%d")
                        # 跨天清理：标记里只要不含今天，说明是新的一天 → 清空重来
                        if _today not in _jp_pull_done:
                            _jp_pull_done.clear()
                        else:
                            continue  # 今天已拉过
                        if _now.strftime("%H:%M") < "15:40":
                            continue
                        # 到点：拉一次（无论成败都只跑一次，避免高频打 ARM；失败靠次日清晨兜底）
                        _jp_pull_done.add(_today)
                        try:
                            logger.info("⏰ [日本HSV下午拉回] 到点 15:40，从 ARM 拉取日本四只 holding_static_val ...")
                            _r = await asyncio.to_thread(
                                get_container().holding_service.pull_oil_static_from_arm)
                            logger.info("✅ [日本HSV下午拉回] %s", _r.get("message", _r))
                            system_status.add_milestone("SUCCESS", "⏰ 日本HSV下午拉回完成")
                        except Exception as _e:  # noqa: BLE001
                            logger.warning("⚠️ [日本HSV下午拉回] 失败（次日清晨兜底）: %s", _e)

                asyncio.create_task(_japan_hsv_pull_loop())
                logger.info("⏰ [日本HSV下午拉回] 定时器已注册（工作日 15:40，本机专用）")
            else:
                logger.info("ℹ️ [日本HSV下午拉回] ARM 运行时跳过（自身即权威源）")
        except Exception as _e:  # noqa: BLE001
            logger.warning("⚠️ [日本HSV下午拉回] 注册失败（不影响主流程）: %s", _e)

        # 7.5 [2026-10-08 移除] 原「收盘后数据流水线定时（15:35 自动 daily-close → export → upload）」。
        #   东哥确认该功能已取消、不再需要（deploy/H5web/daily_close_pipeline.py 已不存在）⇒ 整段删除：
        #   此前它 15:35 因脚本缺失每天静默告警，且引用的还是 deploy/ 迁移前的旧布局路径（src/deploy/…）。
        #   注：_popen_script_once / _find_python 仍被上方净值更新等处复用，定义保留。

    except Exception as e:
        logger.error(f"❌ Failed during backend startup: {e}")
        system_status.add_milestone("ERROR", f"系统启动自检异常: {e}")

    # 4.6 [2026-10-09 东哥拍板 · 冻结机制已整体取消] 原「实时估值冻结调度器」（每日 15:00 后
    # 把 rt_val/rt_premium 快照到 database/rt_freeze.json）整段删除：程序估值与时间无关，
    # 行情展示走数据驱动（有真实盘口→显示，无数据→"等待数据"），禁止 15:00 快照覆盖 live 值。
    # rt_freeze.json / rt_cache.json 停止写入（历史文件保留）；rt_frozen 字段恒不写入。
    #
    # 🔴 [2026-12-15 东哥拍板 · 恢复 15:00 冻结，但口径改为「看板显示值」] 与原 4.6 被删机制
    #   不同：拍的是 get_unified_dashboard_data 在盘后收敛**之前**算出的 rt_val（看板 15:00
    #   那一刻显示值）落 dashboard_1500_snapshot 表；不是分钟采样表、不是 rt_freeze.json。
    #   下方 4.6b 是**兜底**：15:00±30s 内即使无人打开看板，也主动触发一次全量重算来拍快照。
    try:
        from datetime import datetime as _dt15
        from services.dashboard_1500_snapshot import in_capture_window as _in_snap_window
        from services.fund.cache_store import _dashboard_cache as _dash_cache15

        async def _dashboard_1500_snapshot_loop():
            """每 10s 检查：命中 15:00±30s 且当日无快照 → to_thread 全量重算看板拍快照。

            🔴 必须 to_thread：get_unified_dashboard_data 是同步重活（数只基金并行估值
            1~10s），直接放事件循环会卡死所有接口（记忆里 9-30 事故）。
            🔴 必须 invalidate 5s 缓存：否则命中缓存不会走到拍快照的代码段。
            """
            _done = set()   # 当日已成功拍 → 不再重复（跨天自动失效）
            while True:
                await asyncio.sleep(10)
                _n = _dt15.now()
                if not _in_snap_window(_n):
                    continue
                _today = _n.strftime('%Y-%m-%d')
                if _today in _done:
                    continue
                try:
                    from services.dashboard_1500_snapshot import has_snapshot as _has_snap
                    if _has_snap(get_container().db, _today):
                        _done.add(_today)   # 请求触发已拍到，兜底无需再动
                        continue
                except Exception:
                    pass  # 读不到当无快照处理，让重算去建表/拍
                def _force_capture():
                    _dash_cache15.invalidate()  # 强刷，确保走到拍快照代码段
                    return get_container().fund_service.get_unified_dashboard_data()
                try:
                    await asyncio.to_thread(_force_capture)
                    _done.add(_today)
                    logger.info("[1500快照] 兜底定时触发完成（15:00±30s 全量重算拍快照）")
                except Exception as _e:
                    logger.warning(f"[1500快照] 兜底定时重算失败（下个10s重试）: {_e}")

        asyncio.create_task(_dashboard_1500_snapshot_loop())
        logger.info("[1500快照] 15:00 兜底定时调度器已启动（每10s检查，命中窗口拍看板显示值）")
    except Exception as e:
        logger.warning(f"⚠️ [1500快照] 兜底定时调度器启动失败（请求触发仍可用）: {e}")

    # 4.7 [2026-08-20] 盘后收盘价兜底调度器：时间 ≥15:00 且今天 price 为 NULL 时，
    # 调 daily_updater 写今天官方收盘。解决主看板盘后显示"昨天收盘"的问题，无需等 15:35 流水线。
    # [AI-2026-08-20] 修复：① 原插入位置破坏旧 4.6 冻结调度器的 try/except 结构（SyntaxError）；
    # ② 原实现同步调 _DU()._step4_fetch_prices() 在 asyncio 事件循环内阻塞数分钟（腾讯K线
    # 每只 12s 超时 × 数十只），导致 uvicorn 全接口超时。改为 _popen_script_once 异步子进程
    # 启动 daily_updater --daily-close（与 15:35 流水线同款，不阻塞事件循环）。
    # [AI-2026-10-09] _dt import 下移至此（原属 4.6 冻结块，冻结已取消但下方循环仍用 _dt.now()）。
    try:
        from datetime import datetime as _dt
        # [AI-2026-10-03 东哥点名修复] 复用 A股交易日历（chinese_calendar + _HOLIDAYS_2026 兜底）。
        # 仅用于下方盘后兜底循环的「非交易日」门控；取不到时降级 None（退回仅周末过滤），
        # 绝不影响其他功能。与 daily_updater.py 同口径（arbcore.utils.market_calendar）。
        try:
            from arbcore.utils.market_calendar import is_trading_day as _is_cn_trading_day
        except Exception as _e:
            _is_cn_trading_day = None
            logger.warning(f"[AFTER_HOURS] A股交易日历不可用，退回仅周末过滤: {_e}")

        def _count_today_close_prices(_db, _date):
            """[AI-2026-09-02] 同步 DB 查询，只供 asyncio.to_thread 调用。
            绝不能在 asyncio 事件循环（MainThread）里直接连 SQLite —— 一旦等锁，
            整个 uvicorn 全接口超时（loop-watchdog 抓到的 60s 卡死即由此而来）。

            [AI-2026-10-09 方案B·东哥拍板] 返回 (covered, expected) 覆盖率判据：
            - covered = unified_fund_list 中今日已写官方收盘价(price非空)的只数；
            - expected = unified_fund_list 只数 − 其中「真·无日K线」跳过名单只数。
            原判据「今日任意 price 非空行数 > 0 即完成」会被 159985/161226 期货镜像行
            （盘后 16:36 落库）提前满足 → 其余 34 只缺价也永不重试（2026-10-09 事故根因之一）。
            改按名单覆盖率判定：2 条镜像行凑不齐 36 只覆盖 ⇒ 照样触发补写；
            真·无K线基金从 expected 中剔除，避免凑不齐导致盘后无限重拉。"""
            _conn = get_container().db._get_conn()
            try:
                _list_codes = {str(r[0]) for r in _conn.execute(
                    "SELECT fund_code FROM unified_fund_list").fetchall() if r[0]}
                _covered = _conn.execute(
                    "SELECT COUNT(*) FROM unified_fund_history WHERE date=? AND price IS NOT NULL"
                    " AND fund_code IN (SELECT fund_code FROM unified_fund_list)",
                    (_date,)).fetchone()[0]
            finally:
                _conn.close()
            _denied = 0
            try:
                import json as _json
                _dl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        '..', '..', 'arbcore', 'config', 'no_kline_funds.json')
                if os.path.exists(_dl_path):
                    with open(_dl_path, 'r', encoding='utf-8') as _f:
                        _denied = len(set(_json.load(_f).keys()) & _list_codes)
            except Exception:
                _denied = 0  # 名单读不了按 0 算（等价于全量覆盖判定，宁可多重试也不误判完成）
            return _covered, max(len(_list_codes) - _denied, 0)

        async def _after_hours_close_price_loop():
            """[AI-2026-08-20] 盘后收盘价兜底：15:00后每天自动写今天官方收盘。
            使用DB检查保证幂等（重启/崩溃不重复写）；子进程异步执行不阻塞事件循环。

            [AI-2026-10-11 方案A·东哥拍板] 两条节流：
              ① 轮询间隔 30s → **300s**（盘后收盘价不需要 30s 级敏捷度）；
              ② 新增进程内 `_ah_done` 记忆：**一旦拉齐当天就不再查 DB**（跨天自动失效）。
            效果：DB 查询从「一天约 2880 次」降到「拉齐前每 5 分钟 1 次、拉齐后 0 次」。
            """
            _ah_done = set()   # [方案A] 已完成日期（进程内）；进程重启后重查一次，无害
            while True:
                await asyncio.sleep(300)   # [AI-2026-10-11 方案A] 30s → 300s
                _n = _dt.now()
                if _n.weekday() in (5, 6) or _n.hour < 15:
                    continue
                # [AI-2026-10-03 东哥点名修复] A股法定假期（国庆/春节等）全市场无场内价 ⇒ 下方
                # 「今天 price 非空行数 > 0」判据恒为 0 ⇒ 每 30s 冷启动一次 daily_updater
                # --daily-close、永不退出（10-01 实测耗尽全部 1080 个槽位/天、单日日志放大 60 倍）。
                # 与 daily_updater.py 同口径复用 is_trading_day('A_SHARE')。
                if _is_cn_trading_day is not None and not _is_cn_trading_day('A_SHARE', _n.date()):
                    continue
                # 幂等检查：DB中今天是否已有收盘价？
                _today = _n.strftime('%Y-%m-%d')
                if _today in _ah_done:      # [方案A] 当天已拉齐 → 不再查 DB、不再起子进程
                    continue
                try:
                    # [AI-2026-09-02] DB 查询放线程，避免阻塞事件循环
                    # [AI-2026-10-09 方案B] 返回 (covered, expected) 覆盖率二元组
                    _covered, _expected = await asyncio.to_thread(_count_today_close_prices, get_container().db, _today)
                except Exception as _e:
                    logger.error(f"[AFTER_HOURS] DB检查失败: {_e}")
                    continue
                if _expected > 0 and _covered >= _expected:
                    _ah_done.add(_today)    # [方案A] 已拉齐 → 记入，当天不再查
                    continue  # 覆盖率已齐（余下均为真·无日K线），跳过
                # 未齐（含镜像行冒充场景）→ 异步子进程触发写入（不阻塞 uvicorn 事件循环）
                try:
                    # [AI-2026-09-24 修 bug] 原实现硬编码 Windows 路径 ".venv/Scripts/python.exe"，
                    # 在 ARM(Linux) 上每 30s 抛 FileNotFoundError → daily_updater --daily-close 从未跑起来
                    # → _step_oil_recalc 唯一触发点失效。改用同作用域既有的跨平台 _find_python()。
                    _pe = _find_python()
                    _sd = os.path.normpath(os.path.join(get_container().backend_dir, "scheduler"))
                    _du_py = os.path.join(_sd, "daily_updater.py")
                    if not (_pe and os.path.exists(_du_py)):
                        logger.warning(f"[AFTER_HOURS] 未找到 Python 或脚本，跳过本轮: pe={_pe} script={_du_py}")
                        continue
                    if _popen_script_once([_pe, _du_py, "--daily-close"], _sd, "daily_updater.py"):
                        logger.info(f"[AFTER_HOURS] 盘后收盘价兜底已异步启动 daily_updater --daily-close ({_today} 覆盖 {_covered}/{_expected})")
                    else:
                        logger.warning(f"[AFTER_HOURS] 盘后收盘价兜底启动被拒（可能已在运行）({_today})")
                except Exception as _e:
                    logger.error(f"[AFTER_HOURS] 启动盘后收盘价任务失败: {_e}")

        asyncio.create_task(_after_hours_close_price_loop())
        logger.info("[AFTER_HOURS] 盘后收盘价兜底调度器已启动（每日 15:00 后异步子进程写入，asyncio 零依赖）")
        system_status.add_milestone("SUCCESS", "盘后收盘价兜底调度器已启动")

    except Exception as e:
        logger.warning(f"⚠️ [AFTER_HOURS] 盘后收盘价兜底调度器启动失败: {e}")

    # [AI-2026-08-25] 事件循环卡死自曝 watchdog（纯诊断，零业务逻辑）
    # 背景：IB/银河QMT 手动重连后 ~25s 事件循环被同步调用堵死（HTTP 全超时），进程随后无声崩溃。
    # 卡死 >15s 时自动把全线程栈写入 logs/watchdog_stall_*.txt，供定位阻塞行号。严禁删除——抓到根因前这是唯一现场取证手段。
    try:
        from services.loop_watchdog import loop_watchdog
        loop_watchdog.start(asyncio.get_running_loop(), logger, get_container().logs_dir)
    except Exception as e:
        logger.warning(f"⚠️ [loop-watchdog] 启动失败（不影响业务）: {e}")

    yield

    # [AI-2026-08-03] 各调度器已改为 asyncio 任务（随进程退出自动回收），无需显式 shutdown
    # [AI-2026-10-09] 原冻结调度器已随冻结机制整体取消（见上方 4.6 注释）
    logger.info("🛠️ Shutting down ArbTest Backend...")
    # [2026-12-25] 先全量断开 IB（ib_reader/gift/mcl 统一登记），防 Ctrl+C 残留连接
    try:
        from arbcore.utils.ib_conn_registry import disconnect_all as _ib_disc_all
        _ib_disc_all("lifespan-shutdown")
    except Exception as e:
        logger.debug("[ib-registry] lifespan 断开异常（忽略）: %s", e)
    await get_container().dashboard_snapshot_service.stop()
    # [AI-2026-10-09] 本地分时采样已移除，无 sampler_service 可 stop（分时由 ARM 采集 → arm_sync_service 同步）
    # [AI-2026-10-09] auto_trade_runner / signal_detector 两个恒 None 死变量已删（见上方 import 块注释）
    get_container().market_data_service.realtime_manager.stop()
    # [AI-2026-07-13] 先 stop_polling() 再 disconnect()，防止 polling 线程抢重连
    if get_container().market_data_service and get_container().market_data_service.ib_reader:
        get_container().market_data_service.ib_reader.stop_polling()
        get_container().market_data_service.ib_reader.disconnect_from_ib()

