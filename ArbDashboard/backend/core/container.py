import os
import threading
import time
from typing import Any, Dict, List, Optional


class AppContainer:
    """集中持有数据库连接、业务服务实例及原 main.py 全局运行状态，避免路由拆分后出现循环依赖。"""

    def __init__(
        self,
        *,
        backend_dir: str,
        project_root: str,
        repo_root: str,
        logs_dir: str,
        dashboard_mode: bool,
        root_db_path: str,
        tran_db_path: str,
        db: Any,
        tran_db: Any,
        config_service: Any,
        market_data_service: Any,
        fund_service: Any,
        holding_service: Any,
        dashboard_snapshot_service: Any,
        config_manager_service: Any,
        ledger_service: Any,
        etf_rotation_service: Any,
        start_time: Optional[float] = None,
    ):
        self.backend_dir = backend_dir
        self.project_root = project_root
        self.repo_root = repo_root
        self.logs_dir = logs_dir
        self.dashboard_mode = dashboard_mode
        self.root_db_path = root_db_path
        self.tran_db_path = tran_db_path
        self.start_time = start_time if start_time is not None else time.time()

        self.db = db
        self.tran_db = tran_db
        self.config_service = config_service
        self.market_data_service = market_data_service
        self.fund_service = fund_service
        self.holding_service = holding_service
        self.dashboard_snapshot_service = dashboard_snapshot_service
        self.config_manager_service = config_manager_service
        self.ledger_service = ledger_service
        self.etf_rotation_service = etf_rotation_service

        # 原 main.py 模块级可变状态
        self.nav_last_updated: Dict[str, Any] = {"time": None, "date": None}
        self.nav_scheduled_today_date: str = ""
        self.morning_refreshed_today: bool = False
        self.morning_refresh_time: Optional[str] = None
        self.h5_report_cache: Dict[str, Any] = {"ts": 0.0, "data": None}
        self.h5_report_lock = threading.Lock()
        self.oil_rt_last_good: Dict[str, Any] = {}
        self.holding_rt_funds: set = set()
        self.cl_cache: Dict[str, Any] = {"ts": 0.0, "data": None}
        self.cl_cache_lock = threading.Lock()


_container: Optional[AppContainer] = None


def set_container(container: AppContainer) -> None:
    global _container
    _container = container


def get_container() -> AppContainer:
    if _container is None:
        raise RuntimeError("AppContainer 尚未初始化")
    return _container
