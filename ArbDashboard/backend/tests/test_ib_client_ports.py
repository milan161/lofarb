# -*- coding: utf-8 -*-
"""IB 客户端探活：Gateway 实盘 4001 与 TWS 实盘 7496 都要能认（2026-12-20 东哥需求）。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import degrade_notice as dn  # noqa: E402


class _OpenSocket:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestIBClientPorts(unittest.TestCase):
    def setUp(self):
        dn._ib_probe.update({"ts": 0.0, "alive": None, "port": None, "key": None})

    @staticmethod
    def _fake(open_ports):
        def create(addr, timeout):
            if addr[1] in open_ports:
                return _OpenSocket()
            raise OSError("port closed")
        return create

    def test_tws_live_only(self):
        with mock.patch.object(dn.socket, "create_connection", side_effect=self._fake({7496})):
            self.assertEqual(dn.ib_gateway_port(ttl=0), 7496)
            self.assertTrue(dn.ib_gateway_alive(ttl=0))

    def test_gateway_live_wins_when_both_open(self):
        with mock.patch.object(dn.socket, "create_connection",
                               side_effect=self._fake({4001, 7496})):
            self.assertEqual(dn.ib_gateway_port(ttl=0), 4001)

    def test_none_open(self):
        with mock.patch.object(dn.socket, "create_connection", side_effect=self._fake(set())):
            self.assertIsNone(dn.ib_gateway_port(ttl=0))
            self.assertFalse(dn.ib_gateway_alive(ttl=0))

    def test_explicit_port_still_honored(self):
        with mock.patch.object(dn.socket, "create_connection",
                               side_effect=self._fake({7496})):
            self.assertIsNone(dn.ib_gateway_port(port=4001, ttl=0))
            self.assertEqual(dn.ib_gateway_port(port=7496, ttl=0), 7496)


if __name__ == "__main__":
    unittest.main()
