# -*- coding: utf-8 -*-
"""ETF轮动页估值/溢价来源测试（2026-12-11 东哥拍板）

- rt_val：一律读主看板同源值，不自算老公式
  （老公式 rt_val=nav*(1-pos)+us_price*fx/hedge，hedge 又从美股昨收反推，
  A股时段分子分母同源抵消 → rt_val≈nav 假估值）。
- rt_premium：[2026-12-11 临时] 改「现价/估值−1」现算，与主看板屏幕（Dashboard.vue:481
  用 realtime_price 现算）逐字一致，不复用后端卖一口径的 rt_premium 字段。
  两页口径统一待东哥后续详细讨论后再改回来。
- [2026-12-12] 盘口价/T-1净值/实时估值只读主看板后台快照（不在接口内重算 52 只）；
  hedge/position 一次批量读 DB 真值，不再现场推演；缺价原因透传给前端显示「休」。
"""
import os
import sys
import sqlite3
import tempfile
import unittest

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_ROOT_DIR = os.path.abspath(os.path.join(_BACKEND_DIR, "..", "..", ".."))
for p in (_ROOT_DIR, _BACKEND_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from services.etf_rotation_service import ETFRotationService


class FakeDB:
    """最小 DB 替身：etf_rotation_list + unified_fund_history + fund_daily_factors + usa_etf_daily_prices"""
    def __init__(self, path):
        self.path = path
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE IF NOT EXISTS etf_rotation_list (group_id INT, lof_code TEXT, lof_name TEXT, etf_code TEXT, etf_name TEXT, track_index TEXT)")
        c.execute("INSERT INTO etf_rotation_list VALUES (1,'162411','华宝油气','513350','富国','XOP')")
        c.execute("INSERT INTO etf_rotation_list VALUES (1,'162411','华宝油气','159518','嘉实','XOP')")
        c.execute("CREATE TABLE IF NOT EXISTS unified_fund_history (fund_code TEXT, date TEXT, price REAL, nav REAL)")
        for code in ('513350', '159518', '162411'):
            c.execute("INSERT INTO unified_fund_history VALUES (?,?,?,?)", (code, '2026-12-09', 1.2, 1.1936))
        c.execute("CREATE TABLE IF NOT EXISTS fund_daily_factors (fund_code TEXT, date TEXT, nav REAL, position REAL, hedge REAL)")
        c.execute("INSERT INTO fund_daily_factors VALUES ('513350','2026-12-09',1.1936,1.0,955.25)")
        c.execute("INSERT INTO fund_daily_factors VALUES ('159518','2026-12-09',1.1381,1.0,1001.84)")
        c.execute("INSERT INTO fund_daily_factors VALUES ('162411','2026-12-09',0.8838,0.95,1358.0)")
        # 当日行 hedge/nav 待算为空：必须跳过，取上一交易日真值行（12-10 场景）
        c.execute("INSERT INTO fund_daily_factors VALUES ('162411','2026-12-10',NULL,0.95,NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS usa_etf_daily_prices (symbol TEXT, date TEXT, price REAL, netvalue REAL)")
        c.execute("INSERT INTO usa_etf_daily_prices VALUES ('XOP','2026-12-09',169.62,169.62)")
        c.commit()
        c.close()

    def _get_conn(self):
        return sqlite3.connect(self.path)


class FakeFundService:
    """主看板替身：返回已算好的 rt_val/rt_premium（模拟 513350 真实值 1.1504）"""
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def get_unified_dashboard_data(self, watchlist=None):
        self.calls += 1
        if watchlist is None:
            return self.rows
        return [r for r in self.rows if r.get('fund_code') in set(watchlist)]


class FakeSnapshotService:
    """[2026-12-12] 后台快照替身：本接口只读它，绝不再触发同步全量估值"""
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def get_snapshot(self, watchlist=None, category=None):
        self.calls += 1
        return {'data': self.rows, 'stale': False, 'updated_at': '2026-12-12T09:00:00'}


class FakeMarket:
    def __init__(self):
        self.calls = 0

    def get_realtime_quote(self, code):
        self.calls += 1
        return {'price': 1.181, 'ask': [1.182]}


class TestETFRotationValuation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="etfrot_")
        self.db = FakeDB(os.path.join(self.tmp, "m.db"))

    def _service(self, dash_rows):
        self.fund_service = FakeFundService(dash_rows)
        self.snapshot_service = FakeSnapshotService(dash_rows)
        self.market = FakeMarket()
        return ETFRotationService(
            self.db, market_data_service=self.market,
            fund_service=self.fund_service,
            dashboard_snapshot_service=self.snapshot_service)

    def test_01_估值取主看板同源值_溢价现价口径(self):
        """rt_val=主看板值；rt_premium=现价/估值−1（与主看板屏幕一致，非后端卖一口径字段）"""
        svc = self._service([
            {'fund_code': '513350', 'rt_val': 1.1294, 'rt_premium': 4.657,
             'realtime_price': 1.181, 'price': 1.181},
            {'fund_code': '159518', 'rt_val': 1.0769, 'rt_premium': 4.002,
             'realtime_price': 1.12, 'price': 1.12},
            {'fund_code': '162411', 'rt_val': 0.8412, 'rt_premium': 2.592,
             'realtime_price': 0.862, 'price': 0.862},
        ])
        out = svc.get_rotation_prices()
        f = out['funds']
        self.assertAlmostEqual(f['513350']['rt_val'], 1.1294, places=4,
                               msg=f"rt_val 应取主看板 1.1294，实得 {f['513350']['rt_val']}")
        # 现价口径：1.181/1.1294−1=4.569%（不是主看板后端卖一字段 4.657%）
        self.assertAlmostEqual(f['513350']['rt_premium'], round((1.181/1.1294-1)*100, 3), places=3)
        self.assertNotAlmostEqual(f['513350']['rt_premium'], 4.657, places=2,
                                  msg="不得透传后端卖一口径 rt_premium")
        self.assertAlmostEqual(f['162411']['rt_premium'], round((0.862/0.8412-1)*100, 3), places=3)
        self.assertEqual(f['513350']['val_src'], 'dashboard')
        self.assertAlmostEqual(f['159518']['rt_val'], 1.0769, places=4)

    def test_02_主看板缺失时fail_closed(self):
        """估值或现价缺失 → rt_premium=None，绝不回退老公式/盘口值"""
        # 有估值无现价 → None（现价口径算不出）；不注入 market_data_service 避免兜底价
        _rows = [{'fund_code': '513350', 'rt_val': 1.1504, 'rt_premium': 2.66,
                  'realtime_price': None, 'price': None}]
        svc = ETFRotationService(
            self.db, market_data_service=None,
            fund_service=FakeFundService(_rows),
            dashboard_snapshot_service=FakeSnapshotService(_rows))
        out = svc.get_rotation_prices()['funds']
        self.assertIsNone(out['513350']['rt_premium'],
                          "现价缺失时 rt_premium 必须留 None，不得臆造")
        # 主看板字段 rt_premium 有值也不能直接透传（本页不认卖一口径）
        svc2 = self._service([{'fund_code': '513350', 'rt_val': None, 'rt_premium': 2.66,
                               'realtime_price': 1.181, 'price': 1.181}])
        out2 = svc2.get_rotation_prices()['funds']
        self.assertIsNone(out2['513350']['rt_premium'],
                          "估值缺失时不得透传后端卖一字段")
        # 159518 主看板完全没返回 → rt_val/rt_premium 都留空，不臆造
        self.assertIsNone(out['159518']['rt_val'])
        self.assertIsNone(out['159518']['rt_premium'])
        self.assertIsNone(out['159518']['val_src'])

    def test_03_hedge与position读DB真值(self):
        """数量匹配用：ETF position=1.0（非旧 0.95），hedge 取 DB 真值 955.25"""
        svc = self._service([{'fund_code': '513350', 'rt_val': 1.1504, 'rt_premium': 2.66}])
        out = svc.get_rotation_prices()['funds']
        self.assertAlmostEqual(out['513350']['position'], 1.0, places=3)
        self.assertAlmostEqual(out['513350']['hedge'], 955.25, places=2)
        self.assertAlmostEqual(out['159518']['hedge'], 1001.84, places=2)
        # LOF 仍 0.95；12-10 空 hedge 行必须跳过，取 12-09 真值 1358
        self.assertAlmostEqual(out['162411']['position'], 0.95, places=3)
        self.assertAlmostEqual(out['162411']['hedge'], 1358.0, places=2)

    def test_04_无fund_service时估值留空不崩(self):
        """未注入主看板（异常装配）→ 不崩、估值留空，禁回退老公式"""
        svc = ETFRotationService(self.db, market_data_service=FakeMarket(), fund_service=None)
        out = svc.get_rotation_prices()['funds']
        self.assertIsNone(out['513350']['rt_val'])
        self.assertIsNone(out['513350']['rt_premium'])

    def test_05_只读后台快照_不现场重算不逐只取行情(self):
        """[2026-12-12] 3s 轮询不得触发全量估值重算，也不得逐只打行情源；缺价原因透传。"""
        rows = [{'fund_code': '162411', 'price': 0.862, 'realtime_price': 0.862,
                 'nav': 0.868, 'rt_val': None, 'rt_premium': None,
                 'rt_status': 'a_closed', 'rt_status_text': 'A股休市'}]
        svc = self._service(rows)
        out = svc.get_rotation_prices()['funds']
        self.assertEqual(self.snapshot_service.calls, 1)
        self.assertEqual(self.fund_service.calls, 0, "只读快照，不得再走同步全量估值")
        self.assertEqual(self.market.calls, 0, "盘口价读主看板，不得逐只现场取行情")
        self.assertAlmostEqual(out['162411']['price'], 0.862, places=3)
        self.assertAlmostEqual(out['162411']['nav'], 0.868, places=3)
        self.assertEqual(out['162411']['rt_status'], 'a_closed')
        self.assertEqual(out['162411']['rt_status_text'], 'A股休市')
        self.assertIsNone(out['162411']['rt_val'], "周末估值缺失必须留空，前端显示「休」")


if __name__ == '__main__':
    unittest.main()
