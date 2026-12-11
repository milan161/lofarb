import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class ConfigManagerService:
    """基金配置读取（**DB 唯一权威**）。

    [AI-2026-12-11 东哥拍板] lof_config.yaml 已彻底删除，本服务不再读写任何 YAML：
      · load_config / get_fund_config → 复用 arbcore.config.config_loader.load_config()
        （现为 DB 主库组装版，含 30s TTL 缓存）
      · upsert / delete / export / import 四个写入口 → **明确停用**并返回失败 + 说明。
        它们原先唯一的前端调用方是 `views/_deprecated/Data.vue` 与 `Settings.vue`
        （均已废弃、路由不再挂载），8000 无任何活跃页面在用。
        改基金应直接维护 DB：unified_fund_list（元数据） + fund_basket_weights（篮子），
        或用 arbcore/database/seed_fund_meta.py 重灌 —— 这才是「DB 唯一权威」的入口。
    """

    _DISABLED_MSG = ("写 YAML 的入口已停用（lof_config.yaml 于 2026-12-11 删除）。"
                     "请直接维护 DB：unified_fund_list / fund_basket_weights，"
                     "或运行 arbcore/database/seed_fund_meta.py 重灌。")

    def __init__(self, project_root):
        # config_path 仅为兼容属性保留，无实际文件
        self.config_path = ''

    def load_config(self) -> Dict[str, Any]:
        from arbcore.config.config_loader import load_config as _load
        try:
            cfg = _load()
            if not isinstance(cfg, dict):
                return {"funds": []}
            return cfg
        except Exception as e:
            logger.error(f"[config] 从 DB 组装基金配置失败: {e}")
            return {"funds": []}

    def save_config(self, config: Dict[str, Any]) -> bool:
        logger.warning(f"[config] save_config 已停用：{self._DISABLED_MSG}")
        return False

    def get_fund_config(self, code: str) -> Optional[Dict[str, Any]]:
        for f in self.load_config().get('funds', []):
            if str(f.get('code')) == str(code):
                return f
        return None

    def upsert_fund_config(self, fund_data: Dict[str, Any]) -> bool:
        logger.warning(f"[config] upsert_fund_config({(fund_data or {}).get('code')}) 已停用："
                       f"{self._DISABLED_MSG}")
        return False

    def delete_fund_config(self, code: str) -> bool:
        logger.warning(f"[config] delete_fund_config({code}) 已停用：{self._DISABLED_MSG}")
        return False

    def export_config(self) -> str:
        raise RuntimeError(self._DISABLED_MSG)

    def import_config(self, yaml_content: str) -> bool:
        raise RuntimeError(self._DISABLED_MSG)
