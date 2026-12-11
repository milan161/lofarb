import logging
import time
import os
from typing import List, Dict, Optional, Any
from .base import BaseRealtimeFetcher
from .guojin import GuojinQmtFetcher
from .galaxy import GalaxyQmtFetcher
from .sina import SinaRealtimeFetcher
from .tdx import TdxRealtimeFetcher
from .tencent import TencentRealtimeFetcher
from arbcore.utils import silent_failures

logger = logging.getLogger(__name__)

# 数据源连接重试配置
MAX_CONNECT_RETRIES = 3          # 最大重试次数（含首次）
CONNECT_RETRY_DELAY = 3          # 重试间隔（秒）
# 需要启动客户端的消息提示映射
CLIENT_STARTUP_HINTS = {
    "tdx":    "⚠️ 通达信客户端未运行（已检测{retries}次均失败），请前往主面板启动通达信交易终端",
    "guojin": "⚠️ 国金QMT（xtquant）未运行（已检测{retries}次均失败），请前往主面板启动国金极速交易终端",
    "galaxy": "⚠️ 银河QMT客户端未运行（已检测{retries}次均失败），请前往主面板启动银河QMT并加载v4.0脚本",
}

def _load_realtime_priority() -> List[str]:
    """[AI-2026-12-11] 实时行情源优先级：改读 DB `data_source_config`（module='realtime_market'）。

    原实现读 lof_config.yaml 的 `realtime_source_priority`，YAML 已于 2026-12-11 删除。
    DB 该表本来就有等价数据（出问题前实测：tencent=1 / sina=2 / tdx=3 / guojin=4 且 is_active=0），
    与 YAML 的值一致 —— 只是原先两处各存一份真相，改一处另一处不动。
    取 is_active=1 的源、按 priority 升序；表不可用/为空时返回 []，由调用方落默认值。
    """
    try:
        import pathlib
        import sqlite3

        from arbcore.database.db_manager import _resolve_db_path

        db_path = _resolve_db_path()
        if not db_path:
            return []
        conn = sqlite3.connect(pathlib.Path(db_path).as_uri() + '?mode=ro', uri=True, timeout=5.0)
        try:
            rows = conn.execute(
                "SELECT source_name FROM data_source_config "
                "WHERE module='realtime_market' AND COALESCE(is_active,0)=1 "
                "ORDER BY COALESCE(priority, 999), source_name"
            ).fetchall()
        finally:
            conn.close()
        return [str(r[0]).strip() for r in rows if r and r[0] and str(r[0]).strip()]
    except Exception:
        return []

class RealtimeMarketManager:
    """
    实时行情管理器。
    负责协调多个数据源，实现优先级排序和自动降级。
    """

    def __init__(self, db_manager=None, priority_list: List[str] = None):
        # 可用的 Fetcher 映射
        self.fetcher_classes = {
            "guojin": GuojinQmtFetcher,
            "galaxy": GalaxyQmtFetcher,
            "tdx": TdxRealtimeFetcher,
            "sina": SinaRealtimeFetcher,
            "tencent": TencentRealtimeFetcher
        }

        self.db_manager = db_manager
        self.priority_list = priority_list
        self.active_fetchers: Dict[str, BaseRealtimeFetcher] = {}
        self.symbols = []
        self._on_update_callback = None
        self.system_status = None # 允许注入

    def start(self):
        """按照优先级启动数据源，直到至少有一个成功"""
        # 尝试通过 sys.modules 寻找已存在的 system_status (单例)
        if not self.system_status:
            try:
                import sys
                for name, mod in sys.modules.items():
                    if 'system_status_service' in name and hasattr(mod, 'system_status'):
                        self.system_status = mod.system_status
                        break
            except BaseException as e:
                silent_failures.note('arbcore.fetchers.realtime.manager.start', e)

        # 从数据库加载完整配置
        full_config = []
        if self.db_manager:
            full_config = self.db_manager.get_data_source_config("realtime_market")

        if not full_config:
            # [AI-2026-11-29 东哥定] A股实时行情优先级：腾讯 → 新浪 → 通达信，国金退出实时链。
            # 与 data_source_config 种子（db_manager.py）及 lof_config.yaml 三处同源；
            # DB 清空/新库时 fallback 也必须是这个顺序，禁止回退到 tdx/guojin 优先。
            priority_names = self.priority_list or _load_realtime_priority() or ["tencent", "sina", "tdx"]
            full_config = [{"source_name": name, "config_json": "{}"} for name in priority_names]
            self.priority_list = priority_names
        else:
            self.priority_list = [item['source_name'] for item in full_config]

        logger.info(f"🚀 行情引擎启动，准备挂载数据源...")
        if self.system_status: self.system_status.add_milestone("INFO", "行情引擎启动，开始挂载数据源...")
        
        # [Master-Slave架构] 检查主交易程序 (LOFarb) 是否正在运行
        import socket
        lof_is_running = False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.1)
            # 5000 是 LOF02_fetch_trade_data.py 的主端口
            if sock.connect_ex(("127.0.0.1", 5000)) == 0:
                lof_is_running = True
                
        if lof_is_running:
            msg = "⚠️ [主从架构] 检测到主交易程序(LOFarb)正在运行！当前为只读监控模式(Slave)，主动禁用通达信(tdx)行情，避免多开冲突崩溃。"
            logger.warning(msg)
            if self.system_status: self.system_status.add_milestone("WARNING", msg)
            if "tdx" in self.priority_list:
                self.priority_list.remove("tdx")
            full_config = [item for item in full_config if item['source_name'] != 'tdx']
        
        import json
        source_name_map = {
            "tdx": "通达信",
            "guojin": "国金QMT",
            "galaxy": "银河QMT",
            "sina": "新浪财经",
            "tencent": "腾讯财经"
        }

        # [AI-2026-08-20 东哥口径] 客户端类数据源（tdx/guojin/galaxy）：本地模式启动
        # 一律不实例化不连接——用户不用的客户端不占任何资源；点击侧边按键才按需实例化+连接。
        # 云端无人值守（ARB_DASHBOARD_MODE=1）保留自动实例化+连接（见下方 client_source_keys 分支）。
        client_source_keys = {"tdx", "guojin", "galaxy"}
        is_cloud = os.environ.get('ARB_DASHBOARD_MODE', '0') == '1'

        for item in full_config:
            source_name_key = item['source_name']
            source_name_cn = source_name_map.get(source_name_key, source_name_key)

            if source_name_key in client_source_keys and not is_cloud:
                # [AI-2026-10-10] guojin/galaxy 已剥离至 LOFTrader，仅对 tdx 打印本地模式日志
                if source_name_key == "tdx":
                    logger.info(f"⏳ {source_name_cn} 本地模式：不自动实例化/连接，等待用户点击侧边按键")
                continue

            config_dict = {}
            try:
                config_dict = json.loads(item.get('config_json', '{}'))
            except BaseException as e:
                silent_failures.note('arbcore.fetchers.realtime.manager.start', e)

            if source_name_key in self.fetcher_classes:
                try:
                    if source_name_key == "galaxy":
                        fetcher = self.fetcher_classes[source_name_key](
                            host=config_dict.get('host', '127.0.0.1'),
                            port=config_dict.get('port', 8888)
                        )
                    else:
                        fetcher = self.fetcher_classes[source_name_key]()
                except Exception as e:
                    msg = f"实例化 {source_name_cn} 失败: {e}"
                    logger.error(msg)
                    if self.system_status: self.system_status.add_milestone("ERROR", msg)
                    continue

                # [V10.0] 客户端类数据源：仅云端走到这里（本地已 continue 跳过）。
                # 云端：客户端已运行则自动连上并注册 active_fetchers（按钮自动变绿）；未运行则跳过待手动。
                if source_name_key in client_source_keys:
                    try:
                        if fetcher.connect():
                            fetcher.set_on_update(self._on_internal_update)
                            self.active_fetchers[source_name_key] = fetcher
                            if self.symbols:
                                fetcher.subscribe(self.symbols)
                            msg = f"✅ {source_name_cn} 云端启动探测成功（客户端已运行，已自动挂载）"
                            logger.info(msg)
                            if self.system_status: self.system_status.add_milestone("SUCCESS", msg)
                        else:
                            msg = f"⏳ {source_name_cn} 客户端未运行，跳过（可点击页面按钮手动启动）"
                            logger.info(msg)
                            if self.system_status: self.system_status.add_milestone("INFO", msg)
                    except Exception as e:
                        msg = f"⏳ {source_name_cn} 云端启动连接失败: {e}（可点击页面按钮手动启动）"
                        logger.info(msg)
                    continue

                # 纯 API 源（sina/tencent）正常自动连接
                connected = False
                for attempt in range(1, MAX_CONNECT_RETRIES + 1):
                    if fetcher.connect():
                        connected = True
                        break
                    if attempt < MAX_CONNECT_RETRIES:
                        logger.warning(f"⏳ {source_name_cn} 连接失败 (第{attempt}次)，{CONNECT_RETRY_DELAY}秒后第{attempt+1}次重试...")
                        time.sleep(CONNECT_RETRY_DELAY)

                if connected:
                    fetcher.set_on_update(self._on_internal_update)
                    self.active_fetchers[source_name_key] = fetcher
                    msg = f"数据源已成功挂载: {source_name_cn}"
                    logger.info(f"{'='*50}\n{msg}\n{'='*50}")
                    if self.system_status: self.system_status.add_milestone("SUCCESS", msg)
                    if self.symbols:
                        fetcher.subscribe(self.symbols)
                else:
                    # 需要启动客户端的数据源给出明确提示；纯API源（sina/tencent）只报连接失败
                    if source_name_key in client_source_keys:
                        hint = CLIENT_STARTUP_HINTS.get(source_name_key, "⚠️ {source} 客户端未运行（已检测{retries}次均失败）")
                        user_msg = hint.format(retries=MAX_CONNECT_RETRIES)
                    else:
                        user_msg = f"数据源连接失败: {source_name_cn}"
                    logger.warning(user_msg)
                    if self.system_status: self.system_status.add_milestone("WARNING", user_msg)
        
        # 如果没有任何主源成功，尝试启动新浪备用源
        if not self.active_fetchers and "sina" in self.priority_list:
            sina = SinaRealtimeFetcher()
            if sina.connect():
                sina.set_on_update(self._on_internal_update)
                self.active_fetchers["sina"] = sina
                if self.symbols:
                    sina.subscribe(self.symbols)
                logger.warning(f"{'='*50}\n所有极速源失效，已启动【新浪轮询】备用源\n{'='*50}")

    def subscribe(self, symbols: List[str]):
        self.symbols = list(set(self.symbols + symbols))
        for name, fetcher in self.active_fetchers.items():
            # [Y方案 2026-09-03] galaxy 仅下单通道，绝不订阅行情（避免与交易冲突、NKY 等被误发 QMT）
            if name == 'galaxy':
                continue
            fetcher.subscribe(symbols)

    def set_on_update(self, callback):
        self._on_update_callback = callback

    def _on_internal_update(self, symbol, quote):
        if self._on_update_callback:
            self._on_update_callback(symbol, quote)

    def get_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """按照优先级从活跃源中获取行情，异常熔断保护"""
        # [AI-2026-11-29 东哥定] 腾讯 → 新浪 → 通达信（国金退出实时链）；与 start() 默认及 DB 配置一致
        for source_name in (self.priority_list or ["tencent", "sina", "tdx"]):
            if source_name in self.active_fetchers:
                try:
                    quote = self.active_fetchers[source_name].get_quote(symbol)
                    if quote and quote.get('price', 0) > 0:
                        return quote
                except Exception as e:
                    logger.warning(f"数据源 {source_name} 获取行情异常 ({symbol}): {e}, 降级至下一数据源")
                    continue
        return None

    def stop(self):
        for fetcher in self.active_fetchers.values():
            fetcher.disconnect()
        self.active_fetchers.clear()
