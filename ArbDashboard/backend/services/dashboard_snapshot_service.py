import asyncio
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from arbcore.utils.market_calendar import is_a_share_session  # [AI-2026-08-16] 交易时段门禁
from arbcore.utils import silent_failures


logger = logging.getLogger(__name__)


# 【AI-2026-07-20 原】分类优先级管理：改为从 app_settings 读取暂停列表
# HIGH_FREQ_CATEGORIES 是系统支持的全部分类（每分类独立 3s 快照循环）
# [AI-2026-09-23] 分类级暂停功能已完整删除（见 docs/013_7），此处仅保留 ALL_CATEGORIES 供快照循环遍历
# [AI-2026-10-11 东哥拍板] 收敛为 LOFarb **实有的 4 类**（原硬编码 7 类含已废弃的
#   QDII亚洲 / 国内LOF / 现金管理 ⇒ 启动日志天天刷「跳过空分类(无成员基金，不起循环)」噪音，
#   东哥要求不再显示）。新增分类时请同步这里。
ALL_CATEGORIES = ["黄金原油", "QDII欧美", "QDII日本", "商品"]


class DashboardSnapshotService:
    """Background dashboard cache.

    API handlers should read this service instead of calculating dashboard data
    inline. If a refresh fails, the last successful snapshot is kept.

    [AI-2026-09-23] 分类级暂停功能已删除：所有"有成员基金"的分类都启动独立快照循环（3s 刷新）；
    空分类（无成员基金）不起循环，避免空载计算与首屏填充噪音。
    """

    def __init__(
        self,
        fund_service,
        market_data_service=None,
        high_interval: float = 3.0,
        normal_interval: float = 30.0,
        idle_interval: float = 60.0,
    ):
        self.fund_service = fund_service
        self.market_data_service = market_data_service
        self.high_interval = high_interval
        self.normal_interval = normal_interval
        # [AI-2026-08-16] 非交易时段(盘后/盘前/周末/节假日)轮询休眠间隔：跳过重算、保留缓存。
        self.idle_interval = idle_interval
        self._lock = threading.RLock()
        self._snapshots: Dict[str, Dict[str, Any]] = {}
        self._last_errors: Dict[str, str] = {}
        self._running = False
        self._tasks: List[asyncio.Task] = []

    def _category_has_funds(self, category: str) -> bool:
        """分类是否在 unified_fund_list 中有成员基金。空分类(如已删空的暂停分类)无需起快照循环。"""
        try:
            dbm = getattr(self.fund_service, 'db', None)
            path = getattr(dbm, 'db_path', None) if dbm else None
            if not path:
                return True  # 拿不到 DB 时保守保留循环，避免误杀有基金分类
            conn = sqlite3.connect(path, timeout=5.0)
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM unified_fund_list WHERE category = ?", (category,)
                ).fetchone()
                return bool(row and row[0] > 0)
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("[SNAPSHOT] 分类基金数探测失败 %s: %s", category, exc)
            return True

    async def start(self):
        if self._running:
            return
        self._running = True

        # [2026-12-08 东哥拍板] 合并缓存 key：全站只跑**一个全量快照循环**。
        # 原实现给 watchlist + 每个分类各起一个 3s 循环，各自调 get_unified_dashboard_data，
        # 同一只基金（如 161226）在同一毫秒被算两遍（VAL-PER-FUND 1.6~18s 日志实证）。
        # 现在只算一份全量（key='_all'），watchlist/category 在 get_snapshot 里**本地过滤**；
        # 前端 filteredTableData 本来就有本地过滤，两层过滤幂等、零重算。
        # 注意：ALL_CATEGORIES 保留供其它模块/健康页引用，但不再起循环。
        logger.info("[SNAPSHOT] 单一全量快照循环启动（watchlist/category 走本地过滤，不再各自重算）")

        # [AI-2026-08-25] 立即后台启动首次刷新（非阻塞 lifespan）：
        # 不阻断 uvicorn listen，前端 wait-backend 秒级通过；同时保证
        # 即使已过 15:00（is_a_share_session=False），首屏也能在 ~几秒内填满。
        async def _initial_refresh():
            try:
                await self.refresh_once('_all', None, None)
            except Exception:
                logger.exception("[SNAPSHOT] 初始全量刷新失败")
        asyncio.create_task(_initial_refresh())

        self._tasks = [
            asyncio.create_task(self._loop('_all', self.high_interval, False, None)),
        ]
        logger.info("Dashboard snapshot service started (single full-snapshot loop)")

    async def stop(self):
        self._running = False
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError as e:
                silent_failures.note('services.dashboard_snapshot_service.stop', e)
        self._tasks.clear()
        logger.info("Dashboard snapshot service stopped")

    async def _loop(self, key: str, interval: float, use_db_watchlist: bool, category: Optional[str]):
        while self._running:
            # [AI-2026-08-16] 交易时段门禁：仅 A 股交易时段(9:30-15:00 交易日,含午休)做实时刷新；
            # 盘后/盘前/周末/节假日跳过重算、保留缓存、长休眠，避免空载实时估值轮询空烧 CPU。
            # [AI-2026-09-11] 但 NAV 库若已落库比快照更新的净值(step4/定时净值更新)，立即重建一次，
            # 否则看板净值日期会停在陈旧值（本次 Bug 根因：盘后 step4 更新了库，快照却不再重算）。
            # [AI-2026-11-29] 扩展：AG0/M0 期货官方收盘结算(futures_daily)比快照更新时也重建——
            # 周末补了期货数据但 NAV 没变，旧探针只认 NAV ⇒ 看板停在错位估值(161226 11-27 事故)。
            if not is_a_share_session():
                try:
                    if self._db_core_newer_than_snapshot(key):
                        await self.refresh_once(key, None, category, use_db_watchlist=use_db_watchlist)
                except Exception as exc:
                    logger.warning("[SNAPSHOT] 盘后快照重建失败 %s: %s", key, exc)
                await asyncio.sleep(self.idle_interval)
                continue
            # 分类级暂停功能已于 2026-09-23 删除：所有"有成员基金"的分类都正常跑快照循环。
            started = time.monotonic()
            try:
                await self.refresh_once(key, None, category, use_db_watchlist=use_db_watchlist)
            except Exception as exc:
                logger.warning("Dashboard snapshot loop failed for %s: %s", key, exc)
            await asyncio.sleep(max(0.2, interval - (time.monotonic() - started)))

    def _source_status(self) -> Dict[str, Any]:
        if not self.market_data_service:
            return {}
        realtime = getattr(self.market_data_service, "realtime_manager", None)
        return {
            "active_sources": self.market_data_service.get_active_source_names(),
            "ib_connected": bool(getattr(getattr(self.market_data_service, "ib_reader", None), "connected", False)),
            "futu_disabled": bool(getattr(getattr(self.market_data_service, "futu_reader", None), "disabled", True)),
            "realtime_symbols": len(getattr(realtime, "symbols", []) or []),
        }

    def _read_watchlist_from_db(self) -> List[str]:
        try:
            return self.fund_service.get_my_watchlist()
        except Exception as exc:
            logger.warning("Failed to read dashboard watchlist: %s", exc)
            return []

    # [AI-2026-09-11] NAV 库新鲜度探针：盘后/周末也能发现 step4 或定时净值更新已落库的新净值，
    # 触发快照重建，避免看板停在陈旧净值日期（本次 Bug 根因）。
    def _latest_db_nav_date(self) -> Optional[str]:
        """返回 unified_fund_history 中最新有效净值日期（ISO 字符串）；失败返回 None。"""
        try:
            dbm = getattr(self.fund_service, "db", None)
            path = getattr(dbm, "db_path", None) if dbm else None
            if not path:
                return None
            conn = sqlite3.connect(path, timeout=5.0)
            try:
                row = conn.execute(
                    "SELECT MAX(date) FROM unified_fund_history WHERE nav IS NOT NULL AND nav > 0"
                ).fetchone()
                return row[0] if row and row[0] else None
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("[SNAPSHOT] NAV 日期探针失败: %s", exc)
            return None

    def _latest_db_futures_dates(self) -> Dict[str, str]:
        """返回 AG0/M0 在 futures_daily 中的最新有结算价日期，分品种；失败返回空 dict。

        [AI-2026-11-29] 161226 周末估值错位事故：补了 AG0 11-27 官方数据后，NAV 没变 ⇒
        旧探针(_db_nav_newer_than_snapshot)判定无需重建，看板停在陈旧快照。
        必须**分品种**比较：全局 MAX(date) 会被已到 11-27 的 CL/ES 等外盘掩盖 AG0/M0 的落后。
        """
        try:
            dbm = getattr(self.fund_service, "db", None)
            path = getattr(dbm, "db_path", None) if dbm else None
            if not path:
                return {}
            conn = sqlite3.connect(path, timeout=5.0)
            try:
                out = {}
                for sym in ("AG0", "M0"):
                    row = conn.execute(
                        "SELECT MAX(date) FROM futures_daily WHERE symbol=? AND settle_price>0",
                        (sym,)
                    ).fetchone()
                    if row and row[0]:
                        out[sym] = str(row[0])
                return out
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("[SNAPSHOT] 期货日期探针失败: %s", exc)
            return {}

    def _db_core_newer_than_snapshot(self, key: str) -> bool:
        """DB 核心数据(NAV 或 AG0/M0 期货结算)是否比当前快照更新（盘后/周末重建判定）。

        [AI-2026-11-29] 原 _db_nav_newer_than_snapshot 只认 NAV：周末仅补 futures_daily 时
        快照不重建，161226 主看板停在错位估值。扩展为 NAV + 期货双探针，任一更新即重建。
        """
        snap = self._snapshots.get(key) or {}
        snap_nav_date = snap.get("max_nav_date")
        db_nav_date = self._latest_db_nav_date()
        if db_nav_date and (not snap_nav_date or str(db_nav_date) > str(snap_nav_date)):
            return True
        db_fut_dates = self._latest_db_futures_dates()
        snap_fut_dates = snap.get("max_futures_dates") or {}
        for sym, db_date in db_fut_dates.items():
            snap_date = snap_fut_dates.get(sym)
            if db_date and (not snap_date or str(db_date) > str(snap_date)):
                return True
        return False

    async def refresh_once(
        self,
        key: str,
        watchlist: Optional[List[str]],
        category: Optional[str],
        use_db_watchlist: bool = False,
    ) -> Dict[str, Any]:
        started = time.monotonic()
        with self._lock:
            first_fill = key not in self._snapshots

        def _compute():
            effective_watchlist = self._read_watchlist_from_db() if use_db_watchlist else watchlist
            return self.fund_service.get_unified_dashboard_data(
                watchlist=effective_watchlist,
                category=category,
            )

        try:
            data = await asyncio.to_thread(_compute)
            compute_ms = int((time.monotonic() - started) * 1000)
            # [AI-2026-09-11] 记录本快照反映的最新净值日期，用于盘后/周末检测 NAV 库是否比快照更新。
            nav_dates = [str(r.get("nav_date")) for r in (data or []) if r.get("nav_date")]
            max_nav_date = max(nav_dates) if nav_dates else None
            # [AI-2026-11-29] 同理记录 AG0/M0 期货结算日期，盘后/周末补期货数据时能触发重建。
            max_futures_dates = self._latest_db_futures_dates()
            snapshot = {
                "data": data,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "stale": False,
                "source_status": self._source_status(),
                "compute_ms": compute_ms,
                "error": None,
                "key": key,
                "max_nav_date": max_nav_date,
                "max_futures_dates": max_futures_dates,
            }
            with self._lock:
                self._snapshots[key] = snapshot
                self._last_errors.pop(key, None)
            if first_fill:
                logger.info("[SNAPSHOT] 首屏填充 key=%s 耗时=%dms 基金数=%d",
                            key, compute_ms, len(data) if isinstance(data, list) else 0)
            return snapshot
        except Exception as exc:
            compute_ms = int((time.monotonic() - started) * 1000)
            with self._lock:
                self._last_errors[key] = str(exc)
                previous = self._snapshots.get(key)
                if previous:
                    stale = dict(previous)
                    stale.update({"stale": True, "error": str(exc), "compute_ms": compute_ms})
                    self._snapshots[key] = stale
                    return stale
            logger.exception("Dashboard snapshot refresh failed for %s", key)
            raise

    def _snapshot_key(self, watchlist: Optional[List[str]], category: Optional[str]) -> str:
        """仅供返回体 key 字段标注来源；快照本体恒为唯一的 '_all'。"""
        if watchlist:
            return "watchlist"
        if category:
            return category
        return "_combined"

    def get_snapshot(self, watchlist: Optional[List[str]] = None, category: Optional[str] = None) -> Dict[str, Any]:
        """[2026-12-08 东哥拍板] 所有 tab 读同一份全量快照，watchlist/category 仅本地过滤。

        原实现按 watchlist + 每个分类各起循环、各存快照，请求时再做「缺失补齐」，
        导致同一基金被重复估值、口径漂移。现全站唯一 '_all' 快照，过滤零成本。
        """
        key = self._snapshot_key(watchlist, category)
        with self._lock:
            snapshot = self._snapshots.get('_all')

        # 冷启动兜底：快照尚未生成时按需同步构建一次全量（失败只记 WARNING，不抛到 API 层）
        if not snapshot:
            try:
                data = self.fund_service.get_unified_dashboard_data()
                if isinstance(data, list) and data:
                    snapshot = {
                        "data": data,
                        "updated_at": datetime.now().isoformat(timespec="seconds"),
                        "stale": False,
                        "source_status": self._source_status(),
                        "compute_ms": 0,
                        "error": None,
                        "key": "_all",
                        "max_nav_date": None,
                        "max_futures_dates": None,
                    }
                    with self._lock:
                        self._snapshots['_all'] = snapshot
                    logger.info("[SNAPSHOT] 按需构建全量快照 基金数=%d", len(data))
                else:
                    logger.warning("[SNAPSHOT] 按需构建全量快照返回空（查后端日志 'get_unified_dashboard_data 失败'）")
            except Exception as exc:
                logger.warning("[SNAPSHOT] 按需构建全量快照失败 %s: %s", key, exc)

        if not snapshot:
            return {
                "data": [],
                "updated_at": None,
                "stale": True,
                "source_status": self._source_status(),
                "compute_ms": 0,
                "error": "dashboard snapshot not ready",
                "key": key,
            }

        rows = snapshot.get("data") or []
        if watchlist:
            allowed = set(watchlist)
            rows = [r for r in rows if r.get("fund_code") in allowed]
        elif category:
            rows = [r for r in rows if r.get("category") == category]

        result = dict(snapshot)
        result["data"] = rows
        result["key"] = key
        return result

    def get_runtime_health(self) -> Dict[str, Any]:
        now = datetime.now()
        with self._lock:
            snapshots = {}
            for key, snap in self._snapshots.items():
                updated_at = snap.get("updated_at")
                age_seconds = None
                if updated_at:
                    try:
                        age_seconds = (now - datetime.fromisoformat(updated_at)).total_seconds()
                    except Exception:
                        age_seconds = None
                snapshots[key] = {
                    "updated_at": updated_at,
                    "age_seconds": age_seconds,
                    "stale": snap.get("stale", False),
                    "compute_ms": snap.get("compute_ms", 0),
                    "rows": len(snap.get("data") or []),
                    "max_nav_date": snap.get("max_nav_date"),
                    "max_futures_dates": snap.get("max_futures_dates"),
                    "error": snap.get("error"),
                }
            return {
                "running": self._running,
                "snapshots": snapshots,
                "last_errors": dict(self._last_errors),
                "source_status": self._source_status(),
            }
