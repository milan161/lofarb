# -*- coding: utf-8 -*-
"""盘后估值收敛测试（2026-12-11 东哥拍板）

铁律：
- 盘后（≥15:00）rt_val/现价从 fund_intraday_quotes 当日15:00真实采样取，不重算。
- 盘中（<15:00）完全不动（早退）。
- 优先当日 time='15:00'，否则当日最后一条有 rt_val 的分钟点。
- 当日无采样 → fail-closed，不动该基金（保留原值），绝不臆造。
- 🔴 与 §5.1 被禁的"冻结兜底"不同：读的是真实历史数据、可回看，非缓存假值。
"""
import os
import sys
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
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE fund_intraday_quotes "
            "(fund_code TEXT, date TEXT, time TEXT, price REAL, rt_val REAL, "
            " etf_bid1 REAL, etf_ask1 REAL)")
        self.conn = conn

    def tearDown(self):
        self.conn.close()

    def _insert(self, code, time, price, rt_val, bid=0, ask=0, date=None):
        self.conn.execute(
            "INSERT INTO fund_intraday_quotes VALUES (?,?,?,?,?,?,?)",
            (code, date or self.today, time, price, rt_val, bid, ask))
        self.conn.commit()

    def test_01_盘中早退不收敛(self):
        self._insert('513350', '15:00', 1.181, 1.1588, 165.0, 168.87)
        items = [{'fund_code': '513350', 'rt_val': 1.13, 'realtime_price': 1.18}]
        freeze_mod = sys.modules['services.realtime_freeze']
        with mock.patch.object(freeze_mod, 'datetime') as dt:
            dt.now.return_value.hour = 14  # 盘中
            apply_post_close_valuation(items, FakeDB(self.db_path))
        self.assertEqual(items[0]['rt_val'], 1.13, "盘中不得收敛")
        self.assertEqual(items[0]['realtime_price'], 1.18)

    def test_02_盘后收敛到15点真实估值(self):
        # 15:00 真实采样 rt_val=1.1588；现算（错值）=1.1280
        self._insert('513350', '15:00', 1.181, 1.1588, 165.0, 168.87)
        self._insert('513350', '14:59', 1.182, 1.1600, 165.1, 168.5)
        items = [{'fund_code': '513350', 'rt_val': 1.1280, 'realtime_price': 1.181}]
        freeze_mod = sys.modules['services.realtime_freeze']
        with mock.patch.object(freeze_mod, 'datetime') as dt:
            dt.now.return_value.hour = 22
            dt.now.return_value.strftime.return_value = self.today
            apply_post_close_valuation(items, FakeDB(self.db_path))
        self.assertAlmostEqual(items[0]['rt_val'], 1.1588, places=4,
                               msg="必须收敛到15:00真实值1.1588，非现算1.1280")
        self.assertAlmostEqual(items[0]['realtime_price'], 1.181, places=4)
        self.assertAlmostEqual(items[0]['etf_bid1'], 165.0, places=2)
        self.assertAlmostEqual(items[0]['etf_ask1'], 168.87, places=2)

    def test_03_无15点则取当日最后一条(self):
        self._insert('162411', '14:58', 0.861, 0.8580, 165.4, 165.7)
        self._insert('162411', '14:59', 0.862, 0.8593, 165.2, 165.5)
        items = [{'fund_code': '162411', 'rt_val': 0.84, 'realtime_price': 0.86}]
        freeze_mod = sys.modules['services.realtime_freeze']
        with mock.patch.object(freeze_mod, 'datetime') as dt:
            dt.now.return_value.hour = 20
            dt.now.return_value.strftime.return_value = self.today
            apply_post_close_valuation(items, FakeDB(self.db_path))
        self.assertAlmostEqual(items[0]['rt_val'], 0.8593, places=4,
                               msg="无15:00应取当日最后一条14:59")

    def test_04_当日无采样_fail_closed不动(self):
        # 只有昨天的采样
        self._insert('159518', '15:00', 1.12, 1.1049, date='2026-12-10')
        items = [{'fund_code': '159518', 'rt_val': 1.0755, 'realtime_price': 1.12}]
        freeze_mod = sys.modules['services.realtime_freeze']
        with mock.patch.object(freeze_mod, 'datetime') as dt:
            dt.now.return_value.hour = 22
            dt.now.return_value.strftime.return_value = self.today
            apply_post_close_valuation(items, FakeDB(self.db_path))
        self.assertEqual(items[0]['rt_val'], 1.0755,
                         "当日无采样 → fail-closed 保留原值，不得用昨天假值")

    def test_05_无db参数不崩(self):
        items = [{'fund_code': '513350', 'rt_val': 1.13}]
        freeze_mod = sys.modules['services.realtime_freeze']
        with mock.patch.object(freeze_mod, 'datetime') as dt:
            dt.now.return_value.hour = 22
            apply_post_close_valuation(items, None)
        self.assertEqual(items[0]['rt_val'], 1.13)

    def test_06_两页同源同值(self):
        """主看板行与ETF轮动行读同一收敛函数 → rt_val 逐字一致"""
        self._insert('513350', '15:00', 1.181, 1.1588, 165.0, 168.87)
        dash = [{'fund_code': '513350', 'rt_val': 1.1280, 'realtime_price': 1.181}]
        rotation = [{'fund_code': '513350', 'rt_val': 1.1259, 'realtime_price': 1.181}]
        freeze_mod = sys.modules['services.realtime_freeze']
        with mock.patch.object(freeze_mod, 'datetime') as dt:
            dt.now.return_value.hour = 22
            dt.now.return_value.strftime.return_value = self.today
            apply_post_close_valuation(dash, FakeDB(self.db_path))
            apply_post_close_valuation(rotation, FakeDB(self.db_path))
        self.assertEqual(dash[0]['rt_val'], rotation[0]['rt_val'],
                         "两页 rt_val 必须逐字一致")


if __name__ == '__main__':
    unittest.main()
