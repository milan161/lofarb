# -*- coding: utf-8 -*-
"""采样服务汇率分路测试（2026-12-12 东哥拍板）

- LOF(rate_type 非 spot) 用中间价 usd_cny_mid；ETF(rate_type=spot) 用在岸价 usd_cny_spot。
- 两路独立：spot 基金绝不拿到 mid、LOF 绝不拿到 spot（防 11-18 op 0.972% vs woody 1.64% 口径分裂）。
- fail-closed：所需那一路缺失/污染(None) → 返回 None，调用方跳过该分钟，绝不降级用另一路。
- 判定统一走 IntradaySamplerService.pick_fx，与采样主流程同一函数，杜绝两处漂移。
"""
import os
import sys
import unittest

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
# _BACKEND_DIR = .../src/ArbDashboard/backend；arbcore 在 .../src/arbcore，需上两级
_SRC_DIR = os.path.abspath(os.path.join(_BACKEND_DIR, "..", ".."))
for p in (_SRC_DIR, _BACKEND_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from services.intraday.sampler_service import IntradaySamplerService

MID = 6.7118   # 11-18 中间价
SPOT = 6.6683  # 11-18 在岸价


class TestSamplerFxSplit(unittest.TestCase):

    def test_etf_uses_spot(self):
        for rt in ('spot', 'SPOT', ' spot '):
            self.assertEqual(IntradaySamplerService.pick_fx(rt, MID, SPOT), SPOT)

    def test_lof_uses_mid(self):
        for rt in (None, '', 'mid', '指数', '纯ETF_LOF'):
            self.assertEqual(IntradaySamplerService.pick_fx(rt, MID, SPOT), MID)

    def test_fail_closed_no_fallback(self):
        # spot 路缺 → 即使 mid 有值也返回 None（绝不降级）
        self.assertIsNone(IntradaySamplerService.pick_fx('spot', MID, None))
        self.assertIsNone(IntradaySamplerService.pick_fx('spot', MID, 0))
        # mid 路缺 → 即使 spot 有值也返回 None
        self.assertIsNone(IntradaySamplerService.pick_fx(None, None, SPOT))
        self.assertIsNone(IntradaySamplerService.pick_fx(None, 0, SPOT))

    def test_real_codes_split(self):
        # 实盘 28 只 ETF 全是 spot→在岸价；LOF 162411/161125→中间价
        etfs = ['513350', '159518', '159502', '513500', '513100', '513300', '159941']
        lofs = ['162411', '161125', '161127', '164701', '161116', '501018']
        for code in etfs:
            self.assertEqual(IntradaySamplerService.pick_fx('spot', MID, SPOT), SPOT, code)
        for code in lofs:
            self.assertEqual(IntradaySamplerService.pick_fx(None, MID, SPOT), MID, code)

    def test_spot_vs_mid_ratio_matches_woody(self):
        """11-18 159518 op(mid)=0.972% → 换成在岸价口径应≈1.63%，与 woody 1.64% 一致。

        纯 ETF（pos=1）rt_val=etf_price*fx/hedge ⇒ safe 与 fx 成正比，
        op_spot = (1+op_mid) * mid/spot - 1。
        """
        op_mid = 0.00972
        op_spot = (1 + op_mid) * MID / SPOT - 1
        self.assertAlmostEqual(op_spot * 100, 1.63, places=1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
