"""IB clientId 分配：默认固定号 + 326(被占用)自动换号。

[2026-12-16 东哥拍板 A 治本] 背景与规则
----------------------------------------------
本机 IB Gateway 的 clientId 全局唯一：同一号只能一条连接，重连时若旧连接
（被强杀的 8000/采集进程）尚未释放，新连接收到 IB Error 326 = "Client id
already in use" ⇒ 永久卡住（MCL 96、GIFT 92 都中过招）。

治本做法（不改价格来源、不改任何估值公式，只改连接身份号）：
  · 默认号保留（96=MCL 展示长连接 / 92=GIFT 短连接），行为与旧版一致；
  · 允许环境变量覆盖（ARB_IB_MCL_CLIENT_ID / ARB_IB_GIFT_CLIENT_ID），便于人工指定；
  · 连接时若收到 326，自动换一个高段随机号重试（1_000_000~1_999_999，
    远离 1/2/87-96 固定号与 1000-9999 的 8000 随机号），连上后记住该号；
  · 换号只发生在"确实被占用"时，正常路径零额外开销、零行为变化。

本模块只分配整数号，不连接 IB、不写库、不启停任何服务。
"""
from __future__ import annotations

import os
import random

# 已知固定占用号（勿分配）：1/8001下单 2/8000行情 87合约 88-90测试 91延迟
# 92 GIFT 93权限 94 8001行情 95 depth 96 MCL
_RESERVED_IDS = frozenset({1, 2, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96})


def base_client_id(env_name: str, default: int) -> int:
    """读默认 clientId：环境变量优先（须为 0~20 亿整数），非法/缺失回退 default。"""
    raw = os.environ.get(env_name, "")
    try:
        val = int(str(raw).strip())
        if 0 <= val <= 2_000_000_000:
            return val
    except (TypeError, ValueError):
        pass
    return default


def alt_client_id(tried=None) -> int:
    """生成一个不冲突的高段随机号，避开所有固定号与 tried 里已试过的号。"""
    tried = tried or set()
    for _ in range(64):
        cid = random.randint(1_000_000, 1_999_999)
        if cid not in _RESERVED_IDS and cid not in tried:
            return cid
    # 极端兜底：随机空间耗尽（实际不可能），给一个确定性高段号
    for cid in range(1_900_000, 1_910_000):
        if cid not in tried:
            return cid
    return 1_999_999


# IB 老式/新式 error 回调里，326 都表示 clientId 已被占用
CLIENT_ID_IN_USE = 326
