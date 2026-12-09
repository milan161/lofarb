#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 YAML 里「估值方法 / 对冲腿」两个字段迁进数据库（一次性，幂等）

为什么要迁
──────────
「基金大盘点」弹窗（LOFTrader 5174 /system?tab=config）原先完全由**前端 JS** 按
`lof_config.yaml` 的字段现推：
    invStaticAlgo / invDynAlgo / invHedgeStr / invHedgeFallback / invVpStr
而同一批基金在「行情取源基础数据库」里由**后端 Python** `quote_coverage.build_rows()`
按数据库另算一遍。⇒ 两套数据源 + 两套推导逻辑，同一只基金可能给出两个不同结论。

2026-12-09 东哥定：两张表合并成一张，算法只算一次。合并前必须先把下面两个只在
YAML 里的字段迁进库，否则后端算不出「估值算法」这一列。

迁什么
──────
1. `unified_fund_list.valuation_method`
   值域 index / etf / basket / futures / equity_asia / lof_domestic
   来源 YAML `funds[].valuation_method`。

2. `fund_hedge_legs`（新表）
   来源 YAML `funds[].future_hedging[]`，每条含
   symbol / delivery_month / weight / currency / exchange / name。
   与 `unified_fund_list.trade_future` 分工：后者是「主腿」单值，前者是完整腿清单
   （161815 = GC 75% + CL 25%，主腿列表达不了）。

不迁什么
────────
· `valuation_portfolio` —— 已经在 `fund_basket_weights` 里，无需再迁。
· `holdings` / `holdings_portfolio` —— 季报持仓，另一条链路，与本表无关。

用法
────
    python -m arbcore.database.seed_fund_meta            # 写默认库
    python -m arbcore.database.seed_fund_meta --dry-run  # 只看差异
    python -m arbcore.database.seed_fund_meta --report   # 迁完打印逐只对照
"""
import argparse
import os
import sqlite3
import sys

if __package__ in (None, ''):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from arbcore.database.db_manager import _resolve_db_path

_YAML = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'config', 'lof_config.yaml')

# YAML 里没有、但库里有的基金（东哥 2026-12-09：「161129 在库里、不在 YAML 里==无所谓了」）
# 口径来源：与 501018 南方原油 / 160723 嘉实原油 同类同源（篮子含 USO / ^USO-EU / ^USO-HK），
# 三只都是「篮子矩阵」，故补 'basket'。此处只补这一个已知缺口，不做任何猜测性推断。
MANUAL = {
    '161129': {
        'valuation_method': 'basket',
        'why': 'YAML 缺该基金；与 501018/160723 同类同源，篮子含 USO/^USO-EU/^USO-HK ⇒ basket',
    },
}

VM_VALUES = {'index', 'etf', 'basket', 'futures', 'equity_asia', 'lof_domestic'}


def _load_yaml_funds():
    import yaml
    with open(_YAML, encoding='utf-8') as f:
        cfg = yaml.safe_load(f) or {}
    return [x for x in (cfg.get('funds') or []) if x.get('code')]


def main():
    ap = argparse.ArgumentParser(description='迁 valuation_method / future_hedging 进库（幂等）')
    ap.add_argument('--db', default=None)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--report', action='store_true')
    args = ap.parse_args()

    db_path = os.path.abspath(args.db or os.environ.get('ARB_MASTER_DB') or _resolve_db_path())
    funds = _load_yaml_funds()
    print(f"[migrate] 目标库: {db_path}")
    print(f"[migrate] YAML 基金: {len(funds)} 只（另有 {len(MANUAL)} 只手工补）")

    # ── 组装待写数据 ──
    vm_rows, leg_rows, bad = [], [], []
    for f in funds:
        code = str(f['code'])
        vm = f.get('valuation_method')
        vm = '' if vm in (None, 'None') else str(vm).strip()
        if vm and vm not in VM_VALUES:
            bad.append((code, f'valuation_method 非法值 {vm!r}'))
        vm_rows.append((code, vm))
        for i, h in enumerate(f.get('future_hedging') or []):
            if not isinstance(h, dict) or not h.get('symbol'):
                continue
            try:
                w = float(h.get('weight') or 0)
            except (TypeError, ValueError):
                w = 0.0
            leg_rows.append((code, str(h['symbol']), str(h.get('delivery_month') or ''),
                             w, str(h.get('currency') or ''), str(h.get('exchange') or ''),
                             str(h.get('name') or ''), i))
    for code, m in MANUAL.items():
        vm_rows.append((code, m['valuation_method']))

    if bad:
        print("[migrate] ❌ 有非法值，先修 YAML 再跑：")
        for c, why in bad:
            print('   ', c, why)
        return 2

    con = sqlite3.connect(db_path, timeout=30)
    try:
        con.execute('''CREATE TABLE IF NOT EXISTS fund_hedge_legs (
            fund_code TEXT NOT NULL, symbol TEXT NOT NULL, delivery_month TEXT DEFAULT '',
            weight REAL DEFAULT 0, currency TEXT DEFAULT '', exchange TEXT DEFAULT '',
            name TEXT DEFAULT '', sort_order INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (fund_code, symbol, delivery_month))''')
        try:
            con.execute("ALTER TABLE unified_fund_list ADD COLUMN valuation_method TEXT DEFAULT ''")
        except Exception:
            pass

        db_codes = {r[0] for r in con.execute('SELECT fund_code FROM unified_fund_list')}
        yaml_codes = {c for c, _ in vm_rows}
        missing = sorted(db_codes - yaml_codes)
        extra = sorted(yaml_codes - db_codes)
        print(f"[migrate] 库内基金 {len(db_codes)} 只；库里有 YAML 无: {missing or '无'}；"
              f"YAML 有库里无: {extra or '无'}")

        if args.dry_run:
            for c, vm in vm_rows[:6]:
                print('   vm ', c, '→', vm or '(空)')
            print('    ...')
            for r in leg_rows[:6]:
                print('   leg', r)
            print(f"[migrate] 待写：valuation_method {len(vm_rows)} 行，对冲腿 {len(leg_rows)} 行")
            return 0

        con.executemany('UPDATE unified_fund_list SET valuation_method=? WHERE fund_code=?',
                        [(vm, c) for c, vm in vm_rows])
        # 对冲腿：先按基金清空再整批写入，避免 YAML 删腿后库里留残腿
        con.executemany('DELETE FROM fund_hedge_legs WHERE fund_code=?',
                        [(c,) for c, _ in vm_rows])
        con.executemany('''INSERT INTO fund_hedge_legs
            (fund_code, symbol, delivery_month, weight, currency, exchange, name, sort_order, updated_at)
            VALUES (?,?,?,?,?,?,?,?, datetime('now','localtime'))''', leg_rows)
        con.commit()

        n_vm = con.execute("SELECT COUNT(*) FROM unified_fund_list "
                           "WHERE valuation_method IS NOT NULL AND valuation_method<>''").fetchone()[0]
        n_leg = con.execute('SELECT COUNT(*) FROM fund_hedge_legs').fetchone()[0]
        n_fund_leg = con.execute('SELECT COUNT(DISTINCT fund_code) FROM fund_hedge_legs').fetchone()[0]
        print(f"[migrate] ✅ valuation_method 已写 {n_vm}/{len(db_codes)} 只；"
              f"对冲腿 {n_leg} 条 / {n_fund_leg} 只基金")

        if args.report:
            print("\n[migrate] 逐只对照（代码 / 估值方法 / 对冲腿）:")
            for r in con.execute('''
                SELECT f.fund_code, f.fund_name, f.category,
                       COALESCE(f.valuation_method,'') vm,
                       COALESCE((SELECT GROUP_CONCAT(symbol||':'||CAST(weight AS INT), ' + ')
                                 FROM fund_hedge_legs g WHERE g.fund_code=f.fund_code), '') legs
                FROM unified_fund_list f ORDER BY f.category, f.fund_code'''):
                print(f"   {r[0]}  {r[3] or '—':<12} {r[1] or '':<12} {r[4]}")
        return 0
    finally:
        con.close()


if __name__ == '__main__':
    sys.exit(main())
