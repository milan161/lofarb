# -*- coding: utf-8 -*-
"""[2026-12-11 东哥定] IB 盘后扩展窗口开关 ARB_IB_EXTENDED 的单元测试。

is_a_share_session() 是「订阅端(_polling_loop_inner)」与「取价端(market_data_service)」
共用的唯一窗口判据。本测试锁定：
  1. 默认 ARB_IB_EXTENDED=0：维持原 A 股窗口(工作日 09:15-15:05)，零影响；
  2. ARB_IB_EXTENDED=1：工作日全天(含盘后/凌晨)返回 True；
  3. 开关打开时周末仍返回 False(防零 tick 死订阅重订刷日志)。

纯逻辑测试：monkeypatch 模块 datetime 与 os.environ，不连 IB Gateway、不依赖 DB。
运行：.venv/Scripts/python.exe arbcore/tests/test_ib_extended_session.py
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, 'D:/Study/ARB/LOFarb/src')
import arbcore.fetchers.ib_reader as m

PASS = 0
FAIL = 0


def ok(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print('  FAIL:', msg)


class FakeDT:
    _now = None

    @classmethod
    def now(cls):
        return cls._now


_real_dt = m.datetime
m.datetime = FakeDT
r = m.IBReader(client_id=99001)
_orig = os.environ.get('ARB_IB_EXTENDED', None)


def session(y, mo, d, h, mi, ext):
    FakeDT._now = datetime(y, mo, d, h, mi)
    os.environ['ARB_IB_EXTENDED'] = '1' if ext else '0'
    return r.is_a_share_session()


try:
    print('=== 默认关闭(ext=0) 维持原语义 ===')
    ok(session(2026, 12, 11, 10, 0, False) is True, '工作日盘中10:00 应 True')
    ok(session(2026, 12, 11, 9, 14, False) is False, '工作日09:14 应 False')
    ok(session(2026, 12, 11, 15, 6, False) is False, '工作日15:06 应 False')
    ok(session(2026, 12, 11, 21, 27, False) is False, '工作日盘后21:27 应 False')
    ok(session(2026, 12, 13, 10, 0, False) is False, '周六10:00 应 False')

    print('=== 开关打开(ext=1) 工作日全天 ===')
    ok(session(2026, 12, 11, 10, 0, True) is True, '工作日盘中10:00 应 True')
    ok(session(2026, 12, 11, 21, 27, True) is True, '工作日盘后21:27 应 True')
    ok(session(2026, 12, 11, 22, 30, True) is True, '冬令时开盘22:30 应 True')
    ok(session(2026, 12, 11, 3, 0, True) is True, '工作日凌晨03:00 应 True')
    ok(session(2026, 12, 12, 10, 0, True) is False, '周六12-12 10:00 应仍 False')
    ok(session(2026, 12, 13, 10, 0, True) is False, '周日12-13 10:00 应仍 False')

    print('=== 边界：未设置环境变量时默认视为 0 ===')
    FakeDT._now = datetime(2026, 12, 11, 21, 27)
    if _orig is None:
        os.environ.pop('ARB_IB_EXTENDED', None)
    else:
        os.environ['ARB_IB_EXTENDED'] = _orig
    ok(r.is_a_share_session() is False, '未设变量时盘后应维持 False(默认关)')
finally:
    m.datetime = _real_dt
    if _orig is None:
        os.environ.pop('ARB_IB_EXTENDED', None)
    else:
        os.environ['ARB_IB_EXTENDED'] = _orig

print(f'\n=== 结果：PASS {PASS} / FAIL {FAIL} ===')
sys.exit(1 if FAIL else 0)
