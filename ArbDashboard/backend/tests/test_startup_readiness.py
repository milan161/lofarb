# -*- coding: utf-8 -*-
"""回归测试：启动门禁（2026-12-19 东哥拍板）+ C 方案 fail-closed。

覆盖：
  1) 交易日全绿 → can_enter True、无阻塞项
  2) T-1 hsv 缺失（仍停在 T-2）→ oil_hsv 阻塞 + 给 hint
  3) 客户端（IB / 富途 / 银河QMT）未运行 → 各自阻塞；通达信未运行只是提示（不阻塞）
  4) 非交易日（周日）→ woody/汇率标 skipped、不阻塞；客户端不要求；可直接进入
  5) 交易日 06:00 前（expected 无法判断）→ hsv/冻结价未就绪（等待），不误判为通过
  6) LOFTrader 8001 未启动 → 提示项，不阻塞
  7) C 方案：_sample_oil 遇到 stale_base=True → 返回 None（本分钟拒写）
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ARB_SRC = os.path.dirname(os.path.dirname(_BACKEND))  # LOFarb/src
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ARB_SRC)

from services import startup_readiness as sr


class _FakeContainer:
    def __init__(self, db_path):
        self.root_db_path = db_path


def _make_db(expected_date="2026-12-17", hsv_date="2026-12-17", freeze_date="2026-12-17",
             today="2026-12-18", woody_today=True, fx_today=True, freeze_points=("1130", "1430", "1600")):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE unified_fund_list (fund_code TEXT, holding_kind TEXT);
        CREATE TABLE unified_fund_history (fund_code TEXT, date TEXT, holding_static_val REAL, nav REAL);
        CREATE TABLE futures_freeze_prices (trade_date TEXT, point TEXT, symbol TEXT, price REAL);
        CREATE TABLE fund_daily_factors (date TEXT, fund_code TEXT);
        CREATE TABLE exchange_rate (date TEXT, usd_cny_mid REAL);
        CREATE TABLE fund_intraday_quotes (fund_code TEXT, date TEXT, time TEXT);
        """
    )
    con.executemany("INSERT INTO unified_fund_list VALUES (?,?)",
                    [("160723", "oil"), ("161129", "oil"), ("501018", "oil"), ("164824", "india")])
    for code in ("160723", "161129", "501018"):
        con.execute("INSERT INTO unified_fund_history VALUES (?,?,?,?)", (code, hsv_date, 1.234, 1.2))
    # 近月合约：与 collect 内 get_active_cl_contracts()[0] 保持一致
    try:
        from services.holding_service import get_active_cl_contracts
        near = get_active_cl_contracts()[0]
    except Exception:
        near = "2701"
    for pt in freeze_points:
        con.execute("INSERT INTO futures_freeze_prices VALUES (?,?,?,?)",
                    (freeze_date, pt, f"CL{near}", 70.0))
    if woody_today:
        con.execute("INSERT INTO fund_daily_factors VALUES (?,?)", (today, "160723"))
    if fx_today:
        con.execute("INSERT INTO exchange_rate VALUES (?,?)", (today, 7.1234))
    con.execute("INSERT INTO fund_intraday_quotes VALUES (?,?,?)",
                ("159866", expected_date, "09:30"))  # [AI-2026-12-21] 分钟历史已同步
    con.commit()
    con.close()
    return path, near


ALL_OK = {"ib": True, "futu": True, "galaxy": True, "tdx": True, "trader": True}


class TestStartupReadiness(unittest.TestCase):

    def _items(self, data):
        return {it["key"]: it for it in data["items"]}

    def test_1_trading_day_all_green(self):
        path, _ = _make_db()
        try:
            data = sr.collect(_FakeContainer(path), now=datetime(2026, 12, 18, 9, 5), probes=ALL_OK)
            self.assertTrue(data["trading_day"])
            self.assertTrue(data["can_enter"])
            self.assertEqual(data["blocked_count"], 0)
            self.assertEqual(data["expected_hsv_date"], "2026-12-17")
            items = self._items(data)
            for k in ("oil_hsv", "cl_freeze", "woody_today", "fx_today",
                      "arm_intraday_synced", "client_ib", "client_futu", "client_galaxy"):
                self.assertTrue(items[k]["ok"], k)
                self.assertFalse(items[k]["blocking"], k)
            self.assertEqual(items["arm_intraday_synced"]["level"], "advisory")
            self.assertIn("已同步", items["arm_intraday_synced"]["detail"])
        finally:
            os.unlink(path)

    def test_2_hsv_stale_blocks(self):
        path, _ = _make_db(hsv_date="2026-12-16")
        try:
            data = sr.collect(_FakeContainer(path), now=datetime(2026, 12, 18, 9, 5), probes=ALL_OK)
            items = self._items(data)
            self.assertFalse(data["can_enter"])
            self.assertIn("oil_hsv", data["blocked_keys"])
            self.assertFalse(items["oil_hsv"]["ok"])
            self.assertTrue(items["oil_hsv"]["blocking"])
            self.assertIn("2026-12-17", items["oil_hsv"]["detail"])
            self.assertTrue(items["oil_hsv"]["hint"])
        finally:
            os.unlink(path)

    def test_3_clients_required_tdx_advisory(self):
        path, _ = _make_db()
        try:
            probes = {"ib": False, "futu": False, "galaxy": False, "tdx": False, "trader": True}
            data = sr.collect(_FakeContainer(path), now=datetime(2026, 12, 18, 9, 5), probes=probes)
            items = self._items(data)
            self.assertFalse(data["can_enter"])
            for k in ("client_ib", "client_futu", "client_galaxy"):
                self.assertFalse(items[k]["ok"], k)
                self.assertTrue(items[k]["blocking"], k)
                self.assertTrue(items[k]["hint"], k)
            self.assertFalse(items["client_tdx"]["ok"])
            self.assertFalse(items["client_tdx"]["blocking"])  # 通达信只提示
            self.assertEqual(items["client_tdx"]["level"], "advisory")
        finally:
            os.unlink(path)

    def test_4_non_trading_day(self):
        path, _ = _make_db(expected_date="2026-12-18", hsv_date="2026-12-18",
                           freeze_date="2026-12-18", today="2026-12-20",
                           woody_today=False, fx_today=False)
        try:
            probes = {"ib": False, "futu": False, "galaxy": False, "tdx": False, "trader": False}
            data = sr.collect(_FakeContainer(path), now=datetime(2026, 12, 20, 10, 0), probes=probes)
            self.assertFalse(data["trading_day"])
            self.assertIn("非交易日", data["day_note"])
            self.assertTrue(data["can_enter"])  # 非交易日不拦
            items = self._items(data)
            self.assertTrue(items["woody_today"]["skipped"])
            self.assertTrue(items["fx_today"]["skipped"])
            self.assertIsNone(items["woody_today"]["ok"])
            self.assertFalse(items["woody_today"]["blocking"])
            # 最近交易日数据照常展示且通过
            self.assertTrue(items["oil_hsv"]["ok"])
            self.assertTrue(items["cl_freeze"]["ok"])
        finally:
            os.unlink(path)

    def test_5_before_0600_pending(self):
        path, _ = _make_db()
        try:
            data = sr.collect(_FakeContainer(path), now=datetime(2026, 12, 18, 5, 0), probes=ALL_OK)
            items = self._items(data)
            self.assertIsNone(data["expected_hsv_date"])
            self.assertFalse(items["oil_hsv"]["ok"])
            self.assertTrue(items["oil_hsv"]["blocking"])
            self.assertIn("06:00", items["oil_hsv"]["detail"])
            self.assertFalse(items["cl_freeze"]["ok"])
        finally:
            os.unlink(path)

    def test_6_trader_8001_advisory(self):
        path, _ = _make_db()
        try:
            probes = dict(ALL_OK, trader=False)
            data = sr.collect(_FakeContainer(path), now=datetime(2026, 12, 18, 9, 5), probes=probes)
            items = self._items(data)
            self.assertFalse(items["trader_8001"]["ok"])
            self.assertFalse(items["trader_8001"]["blocking"])
            self.assertTrue(data["can_enter"])
        finally:
            os.unlink(path)

    def test_7_missing_freeze_point_blocks(self):
        path, _ = _make_db(freeze_points=("1130", "1430"))  # 缺 1600
        try:
            data = sr.collect(_FakeContainer(path), now=datetime(2026, 12, 18, 9, 5), probes=ALL_OK)
            items = self._items(data)
            self.assertFalse(items["cl_freeze"]["ok"])
            self.assertTrue(items["cl_freeze"]["blocking"])
            self.assertIn("1600", items["cl_freeze"]["detail"])
        finally:
            os.unlink(path)


class TestSampleOilFailClosed(unittest.TestCase):
    """C 方案：基准日落后应有 T-1（stale_base）→ _sample_oil 返回 None，本分钟拒写。"""

    def test_stale_base_rejected(self):
        from services.intraday.sampler_service import IntradaySamplerService

        class FakeHS:
            def __init__(self, stale):
                self.stale = stale

            def get_realtime_valuation(self, code, cl_fetcher=None):
                return {"status": "ok", "base_date": "2026-12-16",
                        "expected_base_date": "2026-12-17", "stale_base": self.stale,
                        "selected_contract": "2701",
                        # [2026-12-20] 主口径必须是 hrv_leg；contracts[月].hrv 故意不同，防止回退旧口径
                        "hrv_leg": 1.2,
                        "contracts": {"2701": {"status": "ok", "hrv": 1.1}}}

        svc = IntradaySamplerService.__new__(IntradaySamplerService)
        svc.holding_service = FakeHS(True)
        svc._fetch_cl_quote = lambda c: (70.0, 69.9, 70.1, "2026-12-18 09:30:00")
        self.assertIsNone(svc._sample_oil("501018", 1.0, 0.999, 1.001))

        svc.holding_service = FakeHS(False)
        out = svc._sample_oil("501018", 1.0, 0.999, 1.001)
        self.assertIsNotNone(out)
        self.assertAlmostEqual(out[0], 1.2, places=6)


if __name__ == "__main__":
    unittest.main()
