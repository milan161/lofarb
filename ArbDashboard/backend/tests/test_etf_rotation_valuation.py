# -*- coding: utf-8 -*-
"""ETF轮动页估值/溢价来源测试（2026-12-11 东哥拍板）

- rt_val：一律读主看板同源值，不自算老公式
  （老公式 rt_val=nav*(1-pos)+us_price*fx/hedge，hedge 又从美股昨收反推，
  A股时段分子分母同源抵消 → rt_val≈nav 假估值）。
- rt_premium：[2026-12-12 东哥拍板] 直接读主看板快照 rt_premium（砸单开·在岸价），
  本服务不再现算「现价/估值−1」。撤销 12-11 临时方案，与主看板后端字段同源同值、
  与回测 op/woody 三处口径统一；快照无该字段 → None fail-closed。
- [2026-12-12] 盘口价/T-1净值/实时估值只读主看板后台快照（不在接口内重算 52 只）；
  hedge/position 一次批量读 DB 真值，不再现场推演；缺价原因透传给前端显示「休」。
"""
import os
import sys
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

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

    def test_01_估值与溢价均直读主看板快照(self):
        """rt_val 与 rt_premium 都取主看板同源值，本服务不再现算现价口径"""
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
        # [12-12] 直读快照 rt_premium（砸单开·在岸价），不再用 1.181/1.1294−1=4.569 现价口径
        self.assertAlmostEqual(f['513350']['rt_premium'], 4.657, places=3)
        self.assertAlmostEqual(f['162411']['rt_premium'], 2.592, places=3)
        self.assertAlmostEqual(f['159518']['rt_premium'], 4.002, places=3)
        self.assertEqual(f['513350']['val_src'], 'dashboard')
        self.assertAlmostEqual(f['159518']['rt_val'], 1.0769, places=4)

    def test_02_主看板缺失时fail_closed(self):
        """快照无 rt_premium/rt_val → 各自留 None；有值则直读，绝不回退现价公式臆造"""
        # [12-12] 快照有 rt_premium 但现价缺失 → 仍直读 rt_premium（不再依赖现价）
        _rows = [{'fund_code': '513350', 'rt_val': 1.1504, 'rt_premium': 2.66,
                  'realtime_price': None, 'price': None}]
        svc = ETFRotationService(
            self.db, market_data_service=None,
            fund_service=FakeFundService(_rows),
            dashboard_snapshot_service=FakeSnapshotService(_rows))
        out = svc.get_rotation_prices()['funds']
        self.assertAlmostEqual(out['513350']['rt_premium'], 2.66, places=3,
                               msg="快照有值即直读，不依赖现价")
        # 快照 rt_premium 缺失（None）→ 留 None，不回退现价公式 1.181/估值
        svc2 = self._service([{'fund_code': '513350', 'rt_val': None, 'rt_premium': None,
                               'realtime_price': 1.181, 'price': 1.181}])
        out2 = svc2.get_rotation_prices()['funds']
        self.assertIsNone(out2['513350']['rt_premium'],
                          "快照溢价缺失时不得用现价公式臆造")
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

    def test_06_历史分析溢价率用T_1净值_非当日净值(self):
        """[2026-12-12 东哥抓老BUG] 历史分析「溢价率」= T收盘价÷前一交易日净值−1，
        与主看板「基金详情-历史误差」一致。旧实现错用当日净值（12-10 513350 显示 +3.40%，
        正确 +1.46%）；「T-1净值」列也错填当日 nav。另覆盖：本行 nav 未公布(12-11)、
        周末空行(12-06) 都不能取错基准。"""
        path = self.db.path
        c = sqlite3.connect(path)
        # 追加历史行：12-10 有价+净值，12-11 有价无净值（最新未公布），12-06 周末空行
        c.execute("INSERT INTO unified_fund_history VALUES ('513350','2026-12-08',1.211,1.1908)")
        c.execute("INSERT INTO unified_fund_history VALUES ('513350','2026-12-10',1.211,1.1712)")
        c.execute("INSERT INTO unified_fund_history VALUES ('513350','2026-12-11',1.181,NULL)")
        c.execute("INSERT INTO unified_fund_history VALUES ('513350','2026-12-06',NULL,NULL)")
        c.commit()
        c.close()

        svc = ETFRotationService(self.db)
        hist = svc.get_group_history(1)
        by_day = {d['date']: {f['fund_code']: f for f in d['funds']} for d in hist}

        f1010 = by_day['2026-12-10']['513350']
        self.assertAlmostEqual(f1010['nav'], 1.1936, places=4,
                               msg="「T-1净值」列须为前一交易日(12-09)净值，不是本行当日 1.1712")
        self.assertAlmostEqual(f1010['premium'], 1.458, places=2,
                               msg="1.211/1.1936−1 = +1.46%，旧错误算法得 +3.40%")

        f1109 = by_day['2026-12-09']['513350']
        self.assertAlmostEqual(f1109['nav'], 1.1908, places=4)
        self.assertAlmostEqual(f1109['premium'], round((1.2 / 1.1908 - 1) * 100, 3), places=2)

        # 本行 nav 未公布（12-11）仍取到 12-10 净值 → +0.84%
        f1111 = by_day['2026-12-11']['513350']
        self.assertAlmostEqual(f1111['nav'], 1.1712, places=4)
        self.assertAlmostEqual(f1111['premium'], 0.837, places=2)

        # 周末空行无价 → premium None fail-closed，不臆造
        f1206 = by_day['2026-12-06']['513350']
        self.assertIsNone(f1206['premium'])


class TestPostClosePremiumOfficialClose(unittest.TestCase):
    """[2026-12-14 东哥拍板] 盘后 rt_premium = DB 官方收盘价 / 15:00估值 − 1；盘中不动。"""

    def _rows(self):
        return [
            {'fund_code': '162411', 'price': 0.837, 'rt_val': 0.8233,
             'rt_premium': 1.664, 'lof_ask1': 0.837, 'rt_premium_basis': 'ask'},
            {'fund_code': '513350', 'price': 1.148, 'rt_val': 1.1040, 'rt_premium': None},
            {'fund_code': '159518', 'price': 1.085, 'rt_val': 1.0526, 'rt_premium': None},
            {'fund_code': 'NO_CLOSE', 'price': None, 'rt_val': 1.0, 'rt_premium': None},
        ]

    def test_盘后统一按官方收盘价并打标记(self):
        from unittest.mock import patch
        from services.realtime_freeze import apply_post_close_premium_from_official_close
        rows = self._rows()
        with patch('services.realtime_freeze.datetime') as mock_dt:
            mock_dt.now.return_value.hour = 19
            apply_post_close_premium_from_official_close(rows)
        by = {r['fund_code']: r for r in rows}
        self.assertAlmostEqual(by['162411']['rt_premium'], 1.664, places=3)
        self.assertAlmostEqual(by['513350']['rt_premium'], 3.986, places=3)
        self.assertAlmostEqual(by['159518']['rt_premium'], 3.078, places=3)
        self.assertEqual(by['162411']['rt_premium_basis'], 'close')
        self.assertIsNone(by['NO_CLOSE']['rt_premium'], "缺官方收盘价必须 fail-closed")

    def test_盘中完全不改写(self):
        from unittest.mock import patch
        from services.realtime_freeze import apply_post_close_premium_from_official_close
        rows = self._rows()
        with patch('services.realtime_freeze.datetime') as mock_dt:
            mock_dt.now.return_value.hour = 10
            apply_post_close_premium_from_official_close(rows)
        by = {r['fund_code']: r for r in rows}
        self.assertAlmostEqual(by['162411']['rt_premium'], 1.664, places=3)
        self.assertEqual(by['162411']['rt_premium_basis'], 'ask')
        self.assertIsNone(by['513350']['rt_premium'])


class TestLiveSpotFx(unittest.TestCase):
    """[2026-12-15] ETF 汇率实时入口：全站唯一，委托不重复爬新浪"""

    def test_get_live_spot_fx_dispatch(self):
        from services.fund import fx_quotes
        with patch.object(fx_quotes, '_get_realtime_spot_fx', return_value=6.6986) as pusd, \
             patch.object(fx_quotes, '_get_realtime_jpy_spot_fx', return_value=4.1377) as pjpy, \
             patch.object(fx_quotes, '_get_realtime_eur_spot_fx', return_value=7.1924) as peur:
            self.assertEqual(fx_quotes.get_live_spot_fx('usd_cny_spot'), 6.6986)
            self.assertEqual(fx_quotes.get_live_spot_fx('jpy_cny_spot'), 4.1377)
            self.assertEqual(fx_quotes.get_live_spot_fx('eur_cny_spot'), 7.1924)
            self.assertEqual(fx_quotes.get_live_spot_fx('unknown_col'), 6.6986)  # 默认走 usd
        pusd.assert_called()
        pjpy.assert_called_once()
        peur.assert_called_once()

    def test_etf_rotation_delegates_to_unified_entry(self):
        """ETF轮动服务不再自带 requests.get 爬新浪，委托统一入口"""
        from services import etf_rotation_service as m
        from services.fund import fx_quotes
        svc = m.ETFRotationService.__new__(m.ETFRotationService)
        # get_realtime_fx_spot 内部 `from services.fund.fx_quotes import get_live_spot_fx`
        # → patch 源模块属性
        with patch.object(fx_quotes, 'get_live_spot_fx', return_value=6.6986) as p:
            val = svc.get_realtime_fx_spot()
        self.assertEqual(val, 6.6986)
        p.assert_called_once_with('usd_cny_spot')

    def test_fail_closed_when_no_fx(self):
        from services.fund import fx_quotes
        with patch.object(fx_quotes, '_get_realtime_spot_fx', return_value=None):
            self.assertIsNone(fx_quotes.get_live_spot_fx('usd_cny_spot'))


if __name__ == '__main__':
    unittest.main()
