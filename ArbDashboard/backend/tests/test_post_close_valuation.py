# -*- coding: utf-8 -*-
"""盘后估值冻结测试（2026-12-15 东哥拍板 · 推翻 12-11 采样表口径）

铁律：
- 盘后（≥15:00）rt_val 冻结到**看板 15:00 显示的实时估值**（dashboard_1500_snapshot 快照表），
  不再读 fund_intraday_quotes 分钟采样表。
- 盘中（<15:00）完全不动（早退）。
- 快照里有的基金 → rt_val=快照值 + rt_frozen=True；没有的 → 不动、不标（fail-closed）。
- 当日无快照 → 全部不冻（东哥 12-15：今天 15:00 已过没拍到 ⇒ 今天全部不冻）。
- 🔴 与 §5.1 被禁的"冻结兜底"不同：读的是看板 15:00 真实拍下的值、可回看，非缓存假值。
"""
import os
import sys
import json
import sqlite3
import tempfile
import unittest
from unittest import mock
from datetime import datetime

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_SRC_DIR = os.path.abspath(os.path.join(_BACKEND_DIR, "..", ".."))   # src/（arbcore 在此）
_ROOT_DIR = os.path.abspath(os.path.join(_BACKEND_DIR, "..", "..", ".."))
for p in (_ROOT_DIR, _SRC_DIR, _BACKEND_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from services.realtime_freeze import apply_post_close_valuation
from services.dashboard_1500_snapshot import (
    capture_from_dashboard, has_snapshot, read_snapshot, in_capture_window,
)


class FakeDB:
    def __init__(self, path):
        self.path = path

    def _get_conn(self):
        return sqlite3.connect(self.path)


class TestPostCloseValuation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="postclose_")
        self.db_path = os.path.join(self.tmp, "arb_master.db")
        self.today = datetime.now().strftime('%Y-%m-%d')
        self.db = FakeDB(self.db_path)

    def _write_snapshot(self, rows, date=None, captured='15:00:07'):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS dashboard_1500_snapshot "
                     "(date TEXT PRIMARY KEY, captured_at TEXT, source TEXT, rows_json TEXT)")
        conn.execute("INSERT OR REPLACE INTO dashboard_1500_snapshot VALUES (?,?,?,?)",
                     (date or self.today, captured, 'test', json.dumps(rows)))
        conn.commit()
        conn.close()

    def _patch_hour(self, hour):
        m = mock.patch("services.realtime_freeze.datetime")
        dt = m.start()
        dt.now.return_value.hour = hour
        dt.now.return_value.strftime.return_value = self.today
        self.addCleanup(m.stop)

    def test_01_盘中早退不收敛(self):
        self._write_snapshot({'513350': {'rt_val': 1.1588}})
        items = [{'fund_code': '513350', 'rt_val': 1.13, 'realtime_price': 1.18}]
        self._patch_hour(14)
        apply_post_close_valuation(items, self.db)
        self.assertEqual(items[0]['rt_val'], 1.13, "盘中不得冻结")
        self.assertNotIn('rt_frozen', items[0])

    def test_02_盘后冻结到看板15点显示值(self):
        # 看板 15:00 显示 1.1588；美股盘后现算（错值）=1.1280
        self._write_snapshot({'513350': {'rt_val': 1.1588, 'rt_premium': 0.34,
                                         'etf_bid1': 165.0, 'etf_ask1': 168.87}})
        items = [{'fund_code': '513350', 'rt_val': 1.1280}]
        self._patch_hour(22)
        apply_post_close_valuation(items, self.db)
        self.assertAlmostEqual(items[0]['rt_val'], 1.1588, places=4,
                               msg="必须冻结到看板15:00显示值1.1588，非盘后现算1.1280")
        self.assertTrue(items[0]['rt_frozen'])
        self.assertAlmostEqual(items[0]['etf_bid1'], 165.0, places=2)
        self.assertAlmostEqual(items[0]['etf_ask1'], 168.87, places=2)

    def test_03_快照里没有的基金不动不标(self):
        self._write_snapshot({'513350': {'rt_val': 1.1588}})
        items = [{'fund_code': '162411', 'rt_val': 0.84}]
        self._patch_hour(20)
        apply_post_close_valuation(items, self.db)
        self.assertEqual(items[0]['rt_val'], 0.84, "快照里没有 → 不动")
        self.assertNotIn('rt_frozen', items[0], "快照里没有 → 不标")

    def test_04_当日无快照全不冻(self):
        # 只有昨天的快照
        self._write_snapshot({'159518': {'rt_val': 1.1049}}, date='2026-12-10')
        items = [{'fund_code': '159518', 'rt_val': 1.0755}]
        self._patch_hour(22)
        apply_post_close_valuation(items, self.db)
        self.assertEqual(items[0]['rt_val'], 1.0755,
                         "当日无快照 → fail-closed 保留原值，不得用昨天假值")
        self.assertNotIn('rt_frozen', items[0])

    def test_05_无db参数不崩(self):
        items = [{'fund_code': '513350', 'rt_val': 1.13}]
        self._patch_hour(22)
        apply_post_close_valuation(items, None)
        self.assertEqual(items[0]['rt_val'], 1.13)

    def test_06_两页同源同值(self):
        self._write_snapshot({'513350': {'rt_val': 1.1588}})
        dash = [{'fund_code': '513350', 'rt_val': 1.1280}]
        rotation = [{'fund_code': '513350', 'rt_val': 1.1259}]
        self._patch_hour(22)
        apply_post_close_valuation(dash, self.db)
        apply_post_close_valuation(rotation, self.db)
        self.assertEqual(dash[0]['rt_val'], rotation[0]['rt_val'],
                         "两页 rt_val 必须逐字一致")

    def test_07_快照只在15点窗口拍_幂等(self):
        result = [{'fund_code': '513350', 'rt_val': 1.1588, 'rt_premium': 0.34}]
        # 窗口外不拍
        self.assertFalse(capture_from_dashboard(result, self.db,
                         now=datetime.now().replace(hour=14, minute=59, second=0), source='test'))
        self.assertFalse(has_snapshot(self.db, self.today))
        # 窗口内拍下
        self.assertTrue(capture_from_dashboard(result, self.db,
                        now=datetime.now().replace(hour=15, minute=0, second=10), source='test'))
        self.assertTrue(has_snapshot(self.db, self.today))
        at, rows = read_snapshot(self.db, self.today)
        self.assertEqual(rows['513350']['rt_val'], 1.1588)
        # 同窗口再触发 → 幂等不覆盖
        result2 = [{'fund_code': '513350', 'rt_val': 9.999}]
        self.assertFalse(capture_from_dashboard(result2, self.db,
                         now=datetime.now().replace(hour=15, minute=0, second=20), source='test'))
        _, rows2 = read_snapshot(self.db, self.today)
        self.assertEqual(rows2['513350']['rt_val'], 1.1588, "先到者留证，不得被覆盖")

    def test_08_窗口边界含前后30秒(self):
        self.assertTrue(in_capture_window(datetime.now().replace(hour=14, minute=59, second=30, microsecond=0)))
        self.assertTrue(in_capture_window(datetime.now().replace(hour=15, minute=0, second=30, microsecond=500000)))
        self.assertFalse(in_capture_window(datetime.now().replace(hour=15, minute=0, second=31, microsecond=0)))


if __name__ == '__main__':
    unittest.main()
