# -*- coding: utf-8 -*-
import os
import sys
import logging
from datetime import datetime
import io

# 强制 sys.stdout 使用 UTF-8 (解决 Windows 控制台输出 emoji 时报错)
if sys.stdout.encoding.lower() != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

# 🚀 强制全局禁用系统代理
os.environ['NO_PROXY'] = '*'

# 明确路径管理：获取 arbcore 所在的目录
# 当前文件: .../arbcore/base_app.py
CORE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(CORE_DIR)

# 项目唯一日志根：仓库外（与 database 物理隔离同思路，避免 src 下被重建 logs）；
# 全项目统一复用此常量，避免各处自算深度。
PROJECT_LOGS_DIR = os.path.join(os.path.dirname(ROOT_DIR), "logs")

# 将项目根目录添加到 sys.path
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# 导入公共基座
from arbcore.database.db_manager import DatabaseManager
from arbcore.config.config_loader import load_config

def setup_logging(name, log_dir, log_file_prefix="app"):
    """
    统一日志配置
    """
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f"{log_file_prefix}_{datetime.now().strftime('%Y%m%d')}.log")

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        force=True,
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8-sig'),
            logging.StreamHandler(sys.stdout)
        ]
    )
    # 降低第三方库日志噪音
    logging.getLogger('urllib3').setLevel(logging.WARNING)
    logging.getLogger('requests').setLevel(logging.WARNING)
    
    return logging.getLogger(name)

class BaseApp:
    """
    工业级应用基类 (Industrial Grade V2.2)
    """
    def __init__(self, name, config_name="lof_config.yaml", app_dir=None, log_dir=None):
        # 如果没有传 app_dir，则尝试自动发现（当前脚本所在的目录）
        if app_dir is None:
            # 找到调用者的目录
            import inspect
            frame = inspect.stack()[1]
            module = inspect.getmodule(frame[0])
            if module and hasattr(module, '__file__'):
                app_dir = os.path.dirname(os.path.abspath(module.__file__))
            else:
                app_dir = os.getcwd()

        self.app_dir = app_dir
        if log_dir is None:
            log_dir = PROJECT_LOGS_DIR
        self.logger = setup_logging(name, log_dir, log_file_prefix=name)
        
        self.db = DatabaseManager()
        
        # [AI-2026-12-11 东哥拍板] lof_config.yaml 已删除，配置一律从 DB 主库组装
        #   ⇒ 不再探测配置文件路径（原先找不到文件会 fallback 到应用目录打 warning）。
        self.config_path = ''
        self.config = self._load_config()
        self.logger.info(f"🚀 {name} 启动，应用目录: {self.app_dir}，配置来源: DB 主库（YAML 已废）")

    def _load_config(self):
        """从 DB 组装基金配置。

        [AI-2026-12-11] 原实现「文件不存在 ⇒ 返回 {}」，YAML 删除后会静默返回空配置，
        导致 daily_updater 的 self.config.get('funds') 恒为空、**所有步骤空跑**（不报错，最难查）。
        现改为无论文件是否存在都调 load_config()（DB 组装版），只在结果为空时告警。
        """
        try:
            cfg = load_config()
            if not isinstance(cfg, dict) or not cfg.get('funds'):
                self.logger.warning(
                    "⚠️ 从 DB 组装基金配置为空（unified_fund_list 无数据？主库不可用？），"
                    "依赖 self.config['funds'] 的步骤将空跑")
            return cfg if isinstance(cfg, dict) else {}
        except Exception as e:
            self.logger.error(f"加载配置失败: {e}")
            raise
