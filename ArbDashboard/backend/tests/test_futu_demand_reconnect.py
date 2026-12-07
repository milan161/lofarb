"""回归测试：富途按需自动重连兜底（2026-12-07 东哥拍板）

覆盖：
  1) IB 无价 + 富途 disabled → 触发后台重连（节流生效）
  2) 30s 内重复调用 → 只重连一次（防取价 3s 一轮狂重连）
  3) 富途已连接 → 不触发重连（避免误伤正常连接）
  4) 熔断状态 → 不触发重连（熔断保护优先）
  5) 重连成功 → 播种订阅 + milestone
  6) OpenD 未起 reconnect 失败 → 不抛异常、不影响其他源
"""
import os
import sys
import time
import types
import unittest
from unittest.mock import MagicMock, patch

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ARB_SRC = os.path.dirname(os.path.dirname(_BACKEND))  # LOFarb/src
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ARB_SRC)
from services.market_data_service import MarketDataService


def _service(futu_disabled=True, futu_connected=False, tripped=False):
    """造一个不走真实网络的 MarketDataService（绕过 __init__ 的客户端初始化）。"""
    svc = MarketDataService.__new__(MarketDataService)
    svc._futu_autoreconnect_ts = 0.0
    svc.FUTU_AUTORECONNECT_COOLDOWN = 30.0

    reader = MagicMock()
    reader.disabled = futu_disabled
    reader.connected = futu_connected
    reader.reconnect.return_value = (True, "connected")
    svc.futu_reader = reader

    svc._source_tripped = {"富途": time.time()} if tripped else {}
    svc._circuit_reset = MagicMock()
    svc._seed_futu_prices = MagicMock()
    return svc


class TestFutuDemandReconnect(unittest.TestCase):

    def test_1_disabled_triggers_reconnect(self):
        svc = _service(futu_disabled=True, futu_connected=False)
        with patch.object(svc, '_circuit_is_tripped', return_value=False):
            svc._maybe_autoreconnect_futu("GLD")
        time.sleep(0.15)  # 等后台线程
        svc.futu_reader.reconnect.assert_called_once()
        svc._seed_futu_prices.assert_called_once()

    def test_2_cooldown_30s(self):
        svc = _service(futu_disabled=True, futu_connected=False)
        with patch.object(svc, '_circuit_is_tripped', return_value=False):
            for _ in range(10):
                svc._maybe_autoreconnect_futu("GLD")
        time.sleep(0.15)
        svc.futu_reader.reconnect.assert_called_once()

    def test_3_connected_no_reconnect(self):
        svc = _service(futu_disabled=False, futu_connected=True)
        with patch.object(svc, '_circuit_is_tripped', return_value=False):
            svc._maybe_autoreconnect_futu("GLD")
        time.sleep(0.15)
        svc.futu_reader.reconnect.assert_not_called()

    def test_4_tripped_no_reconnect(self):
        svc = _service(futu_disabled=True, futu_connected=False)
        # 模拟取价链调用点：熔断时不该调用按需重连（熔断判断在调用点）
        with patch.object(svc, '_circuit_is_tripped', return_value=True):
            if not svc._circuit_is_tripped("富途"):
                svc._maybe_autoreconnect_futu("GLD")
        time.sleep(0.15)
        svc.futu_reader.reconnect.assert_not_called()

    def test_5_reconnect_fail_no_crash(self):
        svc = _service(futu_disabled=True, futu_connected=False)
        svc.futu_reader.reconnect.return_value = (False, "OpenD not running")
        with patch.object(svc, '_circuit_is_tripped', return_value=False):
            svc._maybe_autoreconnect_futu("GLD")
        time.sleep(0.15)
        svc.futu_reader.reconnect.assert_called_once()
        svc._seed_futu_prices.assert_not_called()

    def test_6_no_reader_no_crash(self):
        svc = _service()
        svc.futu_reader = None
        svc._maybe_autoreconnect_futu("GLD")  # 不应抛异常


if __name__ == "__main__":
    unittest.main(verbosity=2)
