#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灌入「行情取源权限矩阵」（2026-12-09 实测结果，东哥审核通过）

为什么要这个脚本
────────────────
权限事实是**实测结论**，不是可以随手推的配置：某标的 IB 能不能拿到，取决于
买没买对应交易所的 Network。这类事实一旦只存在于某个 AI 的对话记录或 /tmp 脚本里，
下次就得重测一遍，且测错会直接导致估值拿假价。

所以把它固化成幂等脚本：改完订阅 → 跑一次本脚本 → 表里就是新的真相。

口径（勿擅自改，改之前先重测）
──────────────────────────────
· ib_ok  35 只：IB Gateway 4001 实盘 + ARCA 直连，拿到实时 L1
· ib_no   8 只：NASDAQ 独家交易，IB 报 354 未订阅（需另买 Network C）
· 期货   MCL / CL 可用（NYMEX 原油系）；MES/MNQ/MGC/GC/NQ 全 354；NK 报 200 未找到证券定义
· QQQ 虽在 NASDAQ 上市，ARCA 有跨市场报价（实测价差 0.009%）⇒ 归入 ib_ok

用法
────
    python -m arbcore.database.seed_quote_permission            # 写默认库
    python -m arbcore.database.seed_quote_permission --dry-run  # 只看要写什么
"""
import argparse
import os
import sqlite3
import sys

if __package__ in (None, ''):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from arbcore.database.db_manager import _resolve_db_path

TESTED_AT = '2026-12-09 21:35'

# ── 标的级实测结果（2026-12-09 21:35，clientId=97 只读探测，东哥已购 NYSE Network B）──
# 口径：marketDataType=1(REALTIME) + exchange=**真实上市地**，收到真实 bid/ask/last 才算 ok。
# 上市地取自 reqContractDetails 的 primaryExchange（IB 权威返回，非人工推断）。
#
# 🔴 为什么必须按上市地订阅而不是 SMART：
#   GLD 用 exchange=SMART 报 10168「请求的市场数据没有订阅」，同一时刻换成 ARCA
#   立刻拿到 bid 346.00 / ask 346.09。GLD 是 160216/160719/161116/161815/164701/165513
#   六只基金的主标的或核心成分 ⇒ 上市地写错等于整批基金取不到价。
#
# 错误码语义（购买前后不同，别混）：
#   354   = 完全没订阅（购买前）
#   10089 = 「对 API 来说需要额外订阅」+「延迟数据可用」⇒ 显示权限有、API 权限没有
#   10168 = 该 exchange 参数下没订阅（exchange 写错就是这个）
EXCHANGE_OK = {
    # ARCA 上市，Network B 已覆盖
    'ARCA': ['AGG', 'BCD', 'CPER', 'DBA', 'DBB', 'GLD', 'IAU', 'KWEB', 'OIH', 'PSI',
             'RSPH', 'SCO', 'SGOL', 'SLV', 'SPY', 'TMF', 'UGL', 'USO', 'VGT', 'XBI',
             'XLE', 'XLK', 'XLY', 'XOP', 'ZSL'],
    # BATS 上市（ARK 系与 INDA 的 primaryExchange 被 IB 标为 BATS），实测可用
    'BATS': ['AAAU', 'ARKG', 'ARKK', 'ARKQ', 'ARKX', 'INDA'],
}
# NASDAQ / NYSE 的 API 订阅未购 ⇒ 10089。东哥 2026-12-09 决定：这批不追，对冲腿走富途。
EXCHANGE_NO = {
    'NASDAQ': ['AIQ', 'AMD', 'ASML', 'AVGO', 'BOTZ', 'COMT', 'FINX', 'GOOGL', 'MU',
               'NVDA', 'PDBA', 'PDBC', 'QQQ', 'SMH', 'SNDK', 'SOXQ', 'SOXX'],
    'NYSE': ['TSM'],
}

FUT_OK = ['MCL', 'CL']
FUT_NO = ['MES', 'MNQ', 'MGC', 'GC', 'NQ']
FUT_UNKNOWN = ['NK']

# 内盘期货：不走 IB / 富途，走专用链路（venue 扩展值 EASTSSE / SINA）
# [2026-12-09 核实代码] 161226 AG0 → 东财 SSE 真盘口优先、新浪兜底
#   （services/fund/futures_quotes._get_ag0_future_quote）
# 159985 M0 → 新浪 nf_M0（_get_m0_future_quote，注释明确「东财无 DCE 通道」）
# 原 YAML 把这两只的 source_priority 写成 tdx，与代码不符，以本表为准。
CN_FUT = [
    ('AG0', 'EASTSSE', 'ok', '东财 SSE 真盘口优先，新浪 bid/ask 兜底'),
    ('M0', 'SINA', 'ok', '新浪 nf_M0（东财无 DCE 通道）'),
]

_NOTE_NO_API = ('IB 报 10089「对 API 需要额外订阅」（显示权限已有、API 权限未购）；'
                '延迟数据可用。东哥定：不追这批，对冲腿走富途')
_NOTE_FUT_NO = 'CME/COMEX 期货权限未订阅'
_NOTE_FUT_UNK = 'IB 报 200 未找到证券定义，符号待确认'


def _initial_route(asset_type, venue, state):
    """新行入库时的初始「主标的取源」

    [2026-12-09 东哥定] route 是**东哥的决定**，不是实测结果：
      · venue 由本脚本按实测写死，AI/人都不该随手改
      · route  由前端单选写，重灌本脚本**不得覆盖**（见 main() 的 ON CONFLICT 子句）
    初始值取「实测能拿到实时 L1 就走 IB」，拿不到就走富途 —— 与 quote_coverage
    汇报给东哥的 val_ib / val_futu 口径一致（东哥 2026-12-09 审核通过）。
    内盘期货（AG0/M0）走专用链路，route 对其无意义，留 'FUTU' 不影响任何分支。
    """
    if asset_type == 'ETF' and venue == 'IB' and state == 'ok':
        return 'IB'
    return 'FUTU'


def _rows():
    """(symbol, asset_type, venue, state, exchange, route, note, tested_at)"""
    out = []

    def _add(sym, atype, venue, state, exch, note):
        out.append((sym, atype, venue, state, exch, _initial_route(atype, venue, state),
                    note, TESTED_AT))

    for exch, syms in EXCHANGE_OK.items():
        for s in syms:
            _add(s, 'ETF', 'IB', 'ok', exch, '')
    for exch, syms in EXCHANGE_NO.items():
        for s in syms:
            _add(s, 'ETF', 'NONE', 'no', exch, _NOTE_NO_API)
    for s in FUT_OK:
        _add(s, 'FUT', 'IB', 'ok', 'NYMEX', 'NYMEX 原油系，实时可用')
    for s in FUT_NO:
        _add(s, 'FUT', 'NONE', 'no', '', _NOTE_FUT_NO)
    for s in FUT_UNKNOWN:
        _add(s, 'FUT', 'IB', 'unknown', '', _NOTE_FUT_UNK)
    for sym, venue, state, note in CN_FUT:
        _add(sym, 'FUT', venue, state, '', note)
    return out


def _overrides():
    """(fund_code, kind, symbol, state, note)

    kind 语义：
      extra_future  该基金实际会用、但不在 trade_future 里的合约
      force_futu    整只基金强制走富途，不做「试一下 IB」的无用功
      hrv_future    该基金 HRV 分母所用的期货标的（表格「季报持仓估值/标的」列）。
                    [2026-12-09 东哥定] 不关心 BNO/CRUD 这些只用于 HSV 计算的成分，
                    真正套利看 HRV：原油三只只用 MCL，印度用 Nifty。
    """
    return [
        # 164824 工银印度：后续计划用 GIFT Nifty 对冲。IB 有合约但走 reqMarketDataType=3
        # 免费延迟流（延迟 10~20 分钟），不是实时 L1 ⇒ state=delayed，只能做 HRV 分母趋势。
        ('164824', 'extra_future', 'Nifty', 'delayed',
         'IB GIFT Nifty（SGX NIFTY/FUT，clientId=92）走 reqMarketDataType=3 免费延迟流，延迟 10~20 分钟，非实时 L1'),
        # 主腿本身 IB 无权限 ⇒ 整只走富途，不做无用功
        ('160644', 'force_futu', '', 'ok', '主腿 MU 无 IB 权限'),
        ('501225', 'force_futu', '', 'ok', '主腿 SOXX 无 IB 权限'),
        # HRV 分母期货
        ('501018', 'hrv_future', 'MCL', 'ok', '南方原油 HRV 分母 = MCL'),
        ('160723', 'hrv_future', 'MCL', 'ok', '嘉实原油 HRV 分母 = MCL'),
        ('161129', 'hrv_future', 'MCL', 'ok', '易方达原油 HRV 分母 = MCL'),
        ('164824', 'hrv_future', 'Nifty', 'delayed', '工银印度 HRV 分母 = GIFT Nifty（延迟流）'),
    ]


def main():
    ap = argparse.ArgumentParser(description='灌入行情取源权限矩阵（幂等）')
    ap.add_argument('--db', default=None, help='目标库；缺省取 ARB_MASTER_DB 或 _resolve_db_path()')
    ap.add_argument('--dry-run', action='store_true', help='只打印，不写库')
    args = ap.parse_args()

    db_path = os.path.abspath(args.db or os.environ.get('ARB_MASTER_DB') or _resolve_db_path())
    rows = _rows()
    ovs = _overrides()
    print(f"[seed] 目标库: {db_path}")
    _n_ok = sum(len(v) for v in EXCHANGE_OK.values())
    _n_no = sum(len(v) for v in EXCHANGE_NO.values())
    print(f"[seed] quote_permission: {len(rows)} 行（美股可用={_n_ok} 无API权限={_n_no} "
          f"期货可用={len(FUT_OK)} 期货无权限={len(FUT_NO)} 未知={len(FUT_UNKNOWN)} 内盘={len(CN_FUT)}）")
    print(f"[seed] fund_quote_override: {len(ovs)} 行")
    if args.dry_run:
        for r in rows[:5]:
            print('   ', r)
        print('    ...')
        for r in ovs:
            print('   ', r)
        return 0

    con = sqlite3.connect(db_path, timeout=30)
    try:
        con.execute('''CREATE TABLE IF NOT EXISTS quote_permission (
            symbol TEXT PRIMARY KEY, asset_type TEXT NOT NULL DEFAULT 'ETF',
            venue TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'ok',
            exchange TEXT DEFAULT '',
            route TEXT NOT NULL DEFAULT 'FUTU',
            note TEXT DEFAULT '', tested_at TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT (datetime('now', 'localtime')))''')
        # 旧库补 exchange 列
        try:
            con.execute("ALTER TABLE quote_permission ADD COLUMN exchange TEXT DEFAULT ''")
        except Exception:
            pass
        # 旧库补 route 列（= 当前选用通道，前端单选写入；默认 FUTU = 改造前行为）
        try:
            con.execute("ALTER TABLE quote_permission ADD COLUMN route TEXT NOT NULL DEFAULT 'FUTU'")
        except Exception:
            pass
        con.execute('''CREATE TABLE IF NOT EXISTS fund_quote_override (
            fund_code TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL DEFAULT '',
            state TEXT DEFAULT 'unknown', note TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (fund_code, kind, symbol))''')

        # 🔴 ON CONFLICT 子句里**故意不写 route** —— 重灌实测结果只更新 venue/state/exchange，
        #    东哥在前端点过的取源选择必须原样保留，否则一次重测就把他的人工决定冲掉。
        con.executemany('''INSERT INTO quote_permission
            (symbol, asset_type, venue, state, exchange, route, note, tested_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?, datetime('now','localtime'))
            ON CONFLICT(symbol) DO UPDATE SET
                asset_type=excluded.asset_type, venue=excluded.venue, state=excluded.state,
                exchange=excluded.exchange,
                note=excluded.note, tested_at=excluded.tested_at,
                updated_at=datetime('now','localtime')''', rows)
        con.executemany('''INSERT INTO fund_quote_override
            (fund_code, kind, symbol, state, note, updated_at)
            VALUES (?,?,?,?,?, datetime('now','localtime'))
            ON CONFLICT(fund_code, kind, symbol) DO UPDATE SET
                state=excluded.state, note=excluded.note,
                updated_at=datetime('now','localtime')''', ovs)
        con.commit()

        n1 = con.execute('SELECT COUNT(*) FROM quote_permission').fetchone()[0]
        n2 = con.execute('SELECT COUNT(*) FROM fund_quote_override').fetchone()[0]
        print(f"[seed] ✅ 完成：quote_permission={n1} 行，fund_quote_override={n2} 行")
    finally:
        con.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
