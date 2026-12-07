"""回归测试：富途不再熔断（2026-12-07 东哥拍板）

背景：日志 `🔴 [熔断] 富途 连续失败 2 次，已自动禁用` 后紧接 `🟢 恢复`，
禁用↔恢复抖动制造取价空窗，导致 SmartMonitor 拿不到 GLD 触发 fail-safe。
富途是 IB 无价时唯一兜底源，删掉它的熔断；IB 熔断保持不变。

覆盖：
  1) 富途连续失败远超阈值 → 不 tripped、不计数
  2) 富途 is_tripped 恒 False（即便历史残留 tripped_at 也忽略）
  3) IB 连续失败达阈值 → 仍正常熔断（未误伤）
  4) IB tripped 在冷却期内 → 仍返回 True
  5) 富途 record_success 仍安全（清残留状态，不抛异常）
"""
import os
import sys
import time
import unittest

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ARB_SRC = os.path.dirname(os.path.dirname(_BACKEND))  # LOFarb/src
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ARB_SRC)
from services.market_data_service import MarketDataService


def _service():
    """绕过 __init__ 造一个无网络的服务实例。"""
    svc = MarketDataService.__new__(MarketDataService)
    svc._source_failures = {}
    svc._source_tripped = {}
    return svc


class TestFutuNoCircuit(unittest.TestCase):

    def test_1_futu_failures_never_trip(self):
        svc = _service()
        for _ in range(10):  # 远超 threshold=2
            svc._circuit_record_failure('富途')
        self.assertNotIn('富途', svc._source_tripped, '富途不应被熔断')
        self.assertNotIn('富途', svc._source_failures, '富途不应累计失败计数')

    def test_2_futu_is_tripped_always_false(self):
        svc = _service()
        svc._source_tripped['富途'] = time.time()  # 即便有历史残留
        self.assertFalse(svc._circuit_is_tripped('富途'), '富途 is_tripped 恒 False')

    def test_3_ib_still_trips(self):
        svc = _service()
        for _ in range(svc.CIRCUIT_BREAKER_THRESHOLD):
            svc._circuit_record_failure('IB')
        self.assertIn('IB', svc._source_tripped, 'IB 熔断必须保留')
        self.assertTrue(svc._circuit_is_tripped('IB'))

    def test_4_ib_trip_in_cooldown_true(self):
        svc = _service()
        svc._source_tripped['IB'] = time.time()  # 刚熔断，冷却期内
        self.assertTrue(svc._circuit_is_tripped('IB'))

    def test_5_futu_success_safe(self):
        svc = _service()
        svc._source_failures['富途'] = 5
        svc._source_tripped['富途'] = time.time()
        svc._circuit_record_success('富途')  # 不应抛异常，且清残留
        self.assertNotIn('富途', svc._source_tripped)


if __name__ == "__main__":
    unittest.main(verbosity=2)
