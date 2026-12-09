"""回归测试：富途残档 fail-closed（2026-12-09 东哥定）

背景（实测，见 futu_reader._fetch_snapshot_sanity 注释）：
  富途 OpenAPI 对 XOP 这类美股 ETF 的 ORDER_BOOK 会给"残档"——bid/ask 是几小时前
  RTH 收盘那一刻的缓存值（167.65/172.86，价差 3.06%），长时间纹丝不动；
  而同一时刻 get_market_snapshot 的 bid_price/ask_price 都是 0，即富途自己都不认为
  它有有效买一卖一。残档一旦进估值，162411 的折溢价率会从真实的 +0.995%
  偏到 +1.793%（用残档 bid）或 −1.123%（用残档 ask）——两侧都往"不该做"的方向偏，
  危害是"假没机会"导致漏掉平仓，比拿不到价更危险。

判据（三条都已实测排除替代方案）：
  ① ORDER_BOOK 自身 bid/ask —— 残档的就是它，拿它判自己等于没判
  ② ob['svr_recv_time_bid'] —— XOP 实测 00:54:26（早 1 小时）但 ask 侧只有 8 分钟前，
     阈值卡不住
  ③ snapshot['update_time'] —— 延长时段根本不刷新（GLD/SPY/XOP 全是 15:59:xx），
     会把所有标的都误判成残档
  ⇒ 只能用 snapshot 的 bid_price/ask_price，且**必须两条判据并用**（同一天实测到两种形态）：
     形态 A（14:59 北京）：bid=ask=0，ORDER_BOOK 却给 167.65/172.86
     形态 B（17:58 北京）：bid=168.21/ask=171.20 —— bid 是真的（与 overnight 168.20 差 0.006%），
                          但 ask 是垃圾（比 overnight 高 1.78%），价差 1.76%
     判据 ① bid/ask 任一 <= 0        ② 价差 > STALE_SPREAD_MAX_PCT(1.0%)
     18 只标的实测分离度：可信侧最宽 0.77%(XLE)，垃圾侧最窄 1.29%(VGT)

覆盖：
  1) 形态A：snapshot bid/ask 皆 0 → 判残档，旧缓存被 pop，is_stale() True
  1b) 形态B：snapshot 1.76% 价差（XOP 实况）→ 同样判残档
  1c) 真宽盘口：0.77% 价差（XLE 实况）→ 不误伤，正常放行
  1d) 真紧盘口：0.03%（GLD 实况）→ 放行
  2) 只问残档那一只时，判定当刻就要摘缓存（get_price 不许再吐残档价）
  3) 采样循环跳过残档标的，同批正常标的照常取到
  4) 全批残档 → 返回 False 且 msg 可读（供上游区分"残档"与"真没数据"）
  5) 60s 节流：到期前不重复问 snapshot，且结论要续用
  6) 报价恢复 → 标的重新进 prices，is_stale() 转 False
  7) snapshot 接口失败(ret!=0) → 不改变既有结论（fail-closed 方向永远是继续不给价）
  8) get_stale_info 返回裸代码
  9) market_data_service 残档 → source='富途无报价'、bid/ask=None、price=0
 10) market_data_service 残档 → 不计富途熔断失败（否则会把好好的富途熔断掉）
"""
import os
import sys
import time
import unittest

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ARB_SRC = os.path.dirname(os.path.dirname(_BACKEND))  # LOFarb/src
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ARB_SRC)

from arbcore.fetchers.futu_reader import FutuReader
from services.market_data_service import MarketDataService


class FakeSnapDF:
    """模拟 get_market_snapshot 返回的 DataFrame（只需 to_dict('records')）。"""

    def __init__(self, rows):
        self._rows = rows

    def to_dict(self, orient='records'):
        return list(self._rows)


class FakeCtx:
    """假 ctx：只实现 get_market_snapshot，并记录被问过哪些代码。"""

    def __init__(self, snap_map, ret=0):
        self.snap_map = snap_map   # {富途代码: (bid_price, ask_price)}
        self.ret = ret
        self.calls = []

    def get_market_snapshot(self, codes):
        self.calls.append(list(codes))
        if self.ret != 0:
            return self.ret, 'mock error'
        rows = []
        for c in codes:
            bp, ap = self.snap_map.get(c, (1.0, 1.0))
            rows.append({'code': c, 'bid_price': bp, 'ask_price': ap})
        return 0, FakeSnapDF(rows)


def make_reader(snap_map, book_map=None, ret=0):
    """造一个不联网的 FutuReader。

    book_map: {富途代码: (bid, ask)}，模拟 ORDER_BOOK 的返回值（残档标的就是在这里给错价）。
    """
    r = FutuReader()          # __init__ 不连网（V10.0 起不启动后台连接线程）
    r.ctx = FakeCtx(snap_map, ret=ret)
    r.disabled = False
    r.connected = True
    book_map = book_map or {}

    def _fake_ob(futu_code, max_levels=10):
        b, a = book_map.get(futu_code, (None, None))
        if not b or not a:
            return (None, None, 0, 0, [], [])
        return (b, a, 100.0, 200.0, [[b, 100.0]], [[a, 200.0]])

    r._fetch_order_book = _fake_ob
    return r


def make_service(futu_reader):
    """绕过 __init__ 造一个无网络的服务实例。"""
    svc = MarketDataService.__new__(MarketDataService)
    svc._source_failures = {}
    svc._source_tripped = {}
    svc._futu_warn_cooldown = {}
    svc.futu_reader = futu_reader
    svc.ib_reader = None
    return svc


class TestFutuStaleGate(unittest.TestCase):

    # ---------- futu_reader 层 ----------

    def test_1_stale_judged_and_purged(self):
        """snapshot bid/ask 皆 0 → 判残档，且旧缓存被摘掉（任何读 self.prices 的调用方都看不到）。"""
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0), 'US.GLD': (343.71, 343.82)},
            book_map={'US.XOP': (167.65, 172.86), 'US.GLD': (343.71, 343.86)},
        )
        r.prices['XOP'] = {'bid': 167.65, 'ask': 172.86, 'last': 0.0}  # 先塞一份"历史残档"

        ok, msg, prices = r.get_prices(['XOP', 'GLD'])

        self.assertNotIn('XOP', prices, '残档标的不许留在 prices 里')
        self.assertIn('GLD', prices, '正常标的必须照常取到')
        self.assertAlmostEqual(prices['GLD']['bid'], 343.71, places=2)
        self.assertTrue(r.is_stale('XOP'), 'is_stale(XOP) 应为 True')
        self.assertFalse(r.is_stale('GLD'), 'is_stale(GLD) 应为 False')
        self.assertTrue(ok, '同批有正常标的时整体算成功')

    def test_1b_form_b_wide_spread_judged_stale(self):
        """形态B：snapshot 有 bid/ask 但价差 1.76%（XOP 17:58 实况）→ 同样判残档。

        这条是真正的陷阱：bid 侧 168.21 与 overnight_price 168.20 只差 0.006%，
        看着完全正常；只有 ask 侧 171.20 是垃圾。若只判"皆 0"，这一整段会被放行。
        """
        r = make_reader(
            snap_map={'US.XOP': (168.21, 171.20)},   # 价差 1.76%
            book_map={'US.XOP': (168.21, 171.20)},
        )
        ok, msg, prices = r.get_prices(['XOP'])

        self.assertNotIn('XOP', prices, '价差 1.76% 的盘口必须判残档')
        self.assertTrue(r.is_stale('XOP'))
        self.assertIn('残档', msg)

    def test_1c_real_wide_book_not_hurt(self):
        """真宽盘口不误伤：XLE 实况 62.47/62.95 = 0.77%（可信侧最宽）必须放行。"""
        r = make_reader(
            snap_map={'US.XLE': (62.47, 62.95)},
            book_map={'US.XLE': (62.47, 62.95)},
        )
        ok, msg, prices = r.get_prices(['XLE'])

        self.assertIn('XLE', prices, '0.77% 是真盘口，不许误拦')
        self.assertFalse(r.is_stale('XLE'))
        self.assertTrue(ok)

    def test_1d_tight_book_passes(self):
        """真紧盘口：GLD 实况 346.32/346.42 = 0.03% 必须放行。"""
        r = make_reader(
            snap_map={'US.GLD': (346.32, 346.42)},
            book_map={'US.GLD': (346.32, 346.42)},
        )
        ok, msg, prices = r.get_prices(['GLD'])
        self.assertIn('GLD', prices)
        self.assertFalse(r.is_stale('GLD'))

    def test_2_stale_purged_even_if_caller_only_asks_xop(self):
        """只问 XOP 一只时，判定当刻就要把缓存摘掉，不能留着让 get_price 读到。"""
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0)},
            book_map={'US.XOP': (167.65, 172.86)},
        )
        r.prices['XOP'] = {'bid': 167.65, 'ask': 172.86, 'last': 0.0}

        ok, msg, prices = r.get_prices(['XOP'])

        self.assertFalse(ok, '全批残档应返回失败（但原因是残档，不是故障）')
        self.assertIn('残档', msg, f'msg 应可读出"残档"语义，实际 {msg!r}')
        self.assertNotIn('XOP', r.prices)
        self.assertEqual(r.get_price('XOP'), 0.0, 'get_price 不许再吐残档价')

    def test_3_throttle_no_repeat_snapshot(self):
        """STALE_CHECK_INTERVAL 内不重复问 snapshot（省接口额度）。"""
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0), 'US.GLD': (343.71, 343.82)},
            book_map={'US.XOP': (167.65, 172.86), 'US.GLD': (343.71, 343.86)},
        )
        r.get_prices(['XOP', 'GLD'])
        n_first = len(r.ctx.calls)
        r.get_prices(['XOP', 'GLD'])
        r.get_prices(['XOP', 'GLD'])
        self.assertEqual(len(r.ctx.calls), n_first,
                         f'节流期内不应再问 snapshot（首轮 {n_first} 次，之后涨到 {len(r.ctx.calls)} 次）')
        # 结论要在节流期内存续：XOP 依然被挡在外面，而不是因为"没重新校验"就放行
        self.assertNotIn('XOP', r.prices, '节流期内必须继续用上次结论挡住残档')
        self.assertTrue(r.is_stale('XOP'))

    def test_4_recovery_rejoins(self):
        """报价恢复（snapshot 又有值）→ 标的重新进 prices，is_stale 转 False。"""
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0)},
            book_map={'US.XOP': (167.65, 172.86)},
        )
        r.get_prices(['XOP'])
        self.assertTrue(r.is_stale('XOP'))

        # 模拟 60s 后富途恢复报价
        r.ctx.snap_map['US.XOP'] = (169.56, 169.80)
        r._stale_check_ts['US.XOP'] = 0.0
        ok, msg, prices = r.get_prices(['XOP'])

        self.assertFalse(r.is_stale('XOP'), '恢复后 is_stale 必须转 False')
        self.assertIn('XOP', prices, '恢复后应重新进 prices')
        self.assertTrue(ok)

    def test_5_snapshot_failure_keeps_verdict(self):
        """snapshot 接口本身失败 → 不改变既有结论（已判残档的继续不给价，fail-closed）。"""
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0)},
            book_map={'US.XOP': (167.65, 172.86)},
        )
        r.get_prices(['XOP'])
        self.assertTrue(r.is_stale('XOP'))

        r.ctx.ret = -1              # 接口开始报错
        r._stale_check_ts['US.XOP'] = 0.0
        r.get_prices(['XOP'])

        self.assertTrue(r.is_stale('XOP'), '校验失败不该把已判残档的标的放出来')
        self.assertNotIn('XOP', r.prices)

    def test_6_get_stale_info_shape(self):
        """get_stale_info 供界面/上游标注"富途无报价"，返回裸代码。"""
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0), 'US.GLD': (343.71, 343.82)},
            book_map={'US.XOP': (167.65, 172.86), 'US.GLD': (343.71, 343.86)},
        )
        r.get_prices(['XOP', 'GLD'])
        info = r.get_stale_info()
        self.assertIn('XOP', info, f'应以裸代码为 key，实际 {list(info)}')
        self.assertNotIn('GLD', info)
        self.assertIn('since', info['XOP'])
        self.assertGreaterEqual(info['XOP']['secs'], 0)

    # ---------- 估值层 / 采样层：不许退化成 T-1 基准价 ----------

    def test_9_calculate_detail_refuses_stale_basket(self):
        """篮子成分残档 ⇒ calculate_detail 返回 None（不出 rt_val / 折溢价率）。

        这是最关键的一道闸：若放行，assemble_dynamic_components 会把缺失的实时价
        **退化成 T-1 基准价**（valuation_data_engine.py:176-180），算出一个
        折溢价率跟着 LOF 价格平移的"冻结但看着合理"的假数字。
        """
        import arbcore.analysis  # noqa: F401  先走一遍包初始化，避开 dynamic_valuation 的反向循环导入
        from arbcore.calculators.dynamic_valuation import DynamicValuationCalculator

        calc = DynamicValuationCalculator.__new__(DynamicValuationCalculator)
        calc.db = None
        calc._base_data_cache = {}
        calc._cache_timestamp = {}

        base = {
            'date': '2026-12-08',
            'nav': 1.0000,
            'exchange_rate': 7.1000,
            'position': 0.95,
            'hedge': None,
            'XOP': 169.66,
            'XOP_mkt': 169.66,
            '_basket': [{'symbol': 'XOP', 'weight': 95.0}],
        }
        calc.get_base_data = lambda code: dict(base)
        fund = {
            'code': '162411',
            'current_price': 1.050,
            'valuation_portfolio': [{'symbol': 'XOP', 'weight': 95.0}],
            'valuation_method': 'basket',
            'category': 'QDII美国',
        }

        # 残档：富途明确说没报价
        stale_q = {'XOP': {'bid': 0, 'ask': 0, 'price': 0, 'source': '富途无报价', 'stale': True}}
        self.assertIsNone(calc.calculate_detail(fund, 7.10, stale_q),
                          '残档标的进篮子时必须整只基金拒算')

        # 正常报价：必须照常出估值
        live_q = {'XOP': {'bid': 169.50, 'ask': 169.60, 'price': 169.50, 'source': '富途'}}
        res = calc.calculate_detail(fund, 7.10, live_q)
        self.assertIsNotNone(res, '正常报价时不该被拦')
        self.assertGreater(res['rt_val'], 0)

    def test_10_sampler_skips_stale_fund(self):
        """采样层：篮子里有残档成分 ⇒ _basket_stale_symbols 报出来，调用方据此跳过本分钟。"""
        from services.intraday.sampler_service import IntradaySamplerService

        class FakeFR:
            def __init__(self, stale):
                self._stale = stale

            def is_stale(self, sym):
                return str(sym).lstrip('^') in self._stale

        svc = IntradaySamplerService.__new__(IntradaySamplerService)
        svc.market_data = type('M', (), {'futu_reader': FakeFR({'XOP'})})()

        hit = svc._basket_stale_symbols([{'symbol': '^XOP', 'weight': 95.0}])
        self.assertEqual(hit, ['XOP'], '带 ^ 前缀也要认出来')

        miss = svc._basket_stale_symbols([{'symbol': 'GLD', 'weight': 95.0}])
        self.assertEqual(miss, [], '正常成分不该被误报')

        # futu_reader 没有 is_stale（老版本）→ 安静退回旧行为，不抛异常
        svc.market_data = type('M', (), {'futu_reader': object()})()
        self.assertEqual(svc._basket_stale_symbols([{'symbol': 'XOP', 'weight': 95.0}]), [])

    # ---------- market_data_service 层 ----------

    def test_7_stale_quote_result_shape(self):
        """残档时返回"无报价"占位：price/bid/ask 全 0 ⇒ 算不出折溢价率；stale 标记语义。

        注意 bid/ask 用 0 而不是 None：全仓多处 `q.get('bid', 0) > 0`，
        key 存在而值为 None 时默认值不生效，会抛 TypeError。
        """
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0)},
            book_map={'US.XOP': (167.65, 172.86)},
        )
        r.get_prices(['XOP'])
        svc = make_service(r)

        q = svc._stale_quote_result('XOP')
        self.assertIsNotNone(q, '残档标的应返回占位结果')
        self.assertEqual(q['source'], '富途无报价')
        self.assertTrue(q['stale'])
        self.assertEqual(q['price'], 0)
        self.assertEqual(q['bid'], 0, 'bid 必须是 0，不能是残档价')
        self.assertEqual(q['ask'], 0, 'ask 必须是 0，不能是残档价')
        # 断言不会抛 TypeError（全仓 `q.get('bid', 0) > 0` 那种写法）
        self.assertFalse(q.get('bid', 0) > 0)

        self.assertIsNone(svc._stale_quote_result('GLD'), '正常标的不该被拦')

    def test_8_stale_not_counted_as_circuit_failure(self):
        """残档走不到 _circuit_record_failure —— 否则会把好好的富途熔断掉，
        连带 GLD/SPY 这些正常标的的取价一起打死。"""
        r = make_reader(
            snap_map={'US.XOP': (0.0, 0.0)},
            book_map={'US.XOP': (167.65, 172.86)},
        )
        r.get_prices(['XOP'])
        svc = make_service(r)

        q = svc._get_realtime_quote_impl('XOP')

        self.assertIsNotNone(q, '应返回占位结果而不是 None')
        self.assertEqual(q['source'], '富途无报价')
        self.assertNotIn('富途', svc._source_failures,
                         '残档不该计入富途失败次数')
        self.assertNotIn('富途', svc._source_tripped,
                         '残档不该把富途熔断')


if __name__ == '__main__':
    unittest.main(verbosity=2)
