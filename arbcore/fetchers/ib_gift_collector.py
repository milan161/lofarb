# -*- coding: utf-8 -*-
"""[2026-12-25] 兼容垫片：Nifty 采集实现已迁至 `ib_nifty_collector.py`（命名统一，弃用 Gift 叫法）。

C 类 `services/market_data_service.py` 的 import 路径（`start_gift_collector`）禁改，
故保留本文件名与入口别名；新代码一律用 `arbcore.fetchers.ib_nifty_collector`。
表名 `gift_nifty_quotes` 为历史遗留（语义=Nifty 延迟快照），改名需迁 ARM 两侧库，暂不动。
"""
from arbcore.fetchers.ib_nifty_collector import (  # noqa: F401
    SOURCE,
    active_contract_month,
    build_contract,
    collect_once,
    get_snapshot,
    is_session_open_bj,
    push_nifty_quotes_to_arm,
    resolve_db,
    start_nifty_collector,
    stop_nifty_collector,
    write_minute_row,
)

# C 类 market_data_service 仍按旧名调用（禁改），保留别名
start_gift_collector = start_nifty_collector
stop_gift_collector = stop_nifty_collector
push_gift_quotes_to_arm = push_nifty_quotes_to_arm
