#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「估值方法 / 对冲腿」写进数据库（幂等）

🔴 事实源 = 本文件 + 数据库，**不读 YAML**
──────────────────────────────────────────
东哥 2026-12-09 明确：「YAML 要被废弃，过几天就删除它，一切以数据库为准。」
所以本脚本跟 `seed_quote_permission.py` 用同一种模式：**种子硬编码在 .py 里**，
重灌时不碰 YAML。删掉 lof_config.yaml 之后本脚本照样能跑。

为什么要这两张表
────────────────
「基金大盘点」弹窗原先完全由前端 JS 按 YAML 现推（invStaticAlgo 等 5 个函数），
与后端 `quote_coverage.build_rows()` 构成两套数据源 + 两套推导逻辑。
2026-12-09 两表合并后，算法只由后端算一次，下面两个字段必须从库里来：

1. `unified_fund_list.valuation_method`
   值域 index / etf / basket / futures / equity_asia / lof_domestic
2. `fund_hedge_legs`（新表）
   一只基金可多条腿，如 161815 = MGC 75% + MCL 25%，而
   `unified_fund_list.trade_future` 只能存一条主腿。

[2026-12-09 东哥定] 161815 的对冲腿统一用微合约 MGC / MCL
  （原 YAML 写 GC / CL，与 160719/161116/164701/165513 用 MGC、
   501018/160723/161129 用 MCL 的口径不一致）。已落库，YAML 不再改。

不迁什么
────────
· `valuation_portfolio` —— 已经在 `fund_basket_weights` 里
· `holdings` / `holdings_portfolio` —— 季报持仓，另一条链路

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

# ── 估值方法种子（52 只，2026-12-09 从库导出并复核）──
#   其中 161129 原不在 YAML（东哥：「无所谓了」），按同类同源 501018/160723 = basket 补。
VALUATION_METHOD = {
    '159501': 'index',   '159502': 'etf',     '159513': 'index',
    '159518': 'etf',     '159561': 'index',   '159612': 'index',
    '159632': 'index',   '159655': 'index',   '159659': 'index',
    '159660': 'index',   '159696': 'index',   '159866': 'index',
    '159941': 'index',   '159985': 'futures', '160216': 'basket',
    '160644': 'basket',  '160719': 'basket',  '160723': 'basket',
    '161116': 'basket',  '161125': 'index',   '161126': 'etf',
    '161127': 'etf',     '161128': 'etf',     '161129': 'basket',
    '161130': 'index',   '161226': 'futures', '161815': 'basket',
    '162411': 'etf',     '162415': 'etf',     '163208': 'basket',
    '164701': 'basket',  '164824': 'basket',  '164906': 'etf',
    '165513': 'basket',  '501018': 'basket',  '501225': 'basket',
    '501300': 'etf',     '501312': 'basket',  '513000': 'index',
    '513030': 'index',   '513080': 'index',   '513100': 'index',
    '513110': 'index',   '513300': 'index',   '513350': 'etf',
    '513390': 'index',   '513500': 'index',   '513520': 'index',
    '513650': 'index',   '513800': 'index',   '513870': 'index',
    '513880': 'index',
}

# ── 对冲腿种子（12 条 / 11 只基金）──
#   字段：(fund_code, symbol, delivery_month, weight, currency, exchange, name, sort_order)
HEDGE_LEGS = [
    ('159985', '豆粕M', '2601', 100.0, 'CNY', 'DCE',   '大连商品交易所主连', 0),
    ('160719', 'MGC',   '2604', 100.0, 'USD', 'SMART', '', 0),
    ('160723', 'MCL',   '2604', 100.0, 'USD', 'SMART', '微原油期货', 0),
    ('161116', 'MGC',   '2604', 100.0, 'USD', 'SMART', '', 0),
    ('161125', 'MES',   '2604', 100.0, 'USD', 'SMART', '标普500微型期货', 0),
    ('161130', 'MNQ',   '2604', 100.0, 'USD', 'SMART', '纳斯达克100微型期货', 0),
    ('161226', '沪银Ag', '2604', 100.0, 'USD', 'SMART', '上海期货交易所主连', 0),
    # [2026-12-09 东哥定] GC/CL → MGC/MCL，与其他黄金/原油基金同口径
    ('161815', 'MGC',   '2606',  75.0, 'USD', 'SMART', '黄金', 0),
    ('161815', 'MCL',   '2605',  25.0, 'USD', 'SMART', '原油', 1),
    ('164701', 'MGC',   '2604', 100.0, 'USD', 'SMART', '', 0),
    ('165513', 'MGC',   '',     100.0, 'USD', 'SMART', '', 0),
    ('501018', 'MCL',   '2604', 100.0, 'USD', 'SMART', '微原油期货', 0),
]

VM_VALUES = {'index', 'etf', 'basket', 'futures', 'equity_asia', 'lof_domestic'}


def main():
    ap = argparse.ArgumentParser(description='写估值方法/对冲腿进库（内置种子，不读 YAML）')
    ap.add_argument('--db', default=None)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--report', action='store_true')
    args = ap.parse_args()

    db_path = os.path.abspath(args.db or os.environ.get('ARB_MASTER_DB') or _resolve_db_path())
    print(f"[seed] 目标库: {db_path}")
    print(f"[seed] 内置种子: valuation_method {len(VALUATION_METHOD)} 只，"
          f"对冲腿 {len(HEDGE_LEGS)} 条 / {len(set(x[0] for x in HEDGE_LEGS))} 只基金")

    bad = [(c, v) for c, v in VALUATION_METHOD.items() if v and v not in VM_VALUES]
    if bad:
        print("[seed] ❌ 种子里有非法 valuation_method：", bad)
        return 2
    if args.dry_run:
        print("[seed] dry-run，不写库")
        return 0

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
        seed_codes = set(VALUATION_METHOD)
        missing = sorted(seed_codes - db_codes)
        print(f"[seed] 库内基金 {len(db_codes)} 只；种子有库里无: {missing or '无'}；"
              f"库里有种子无: {sorted(db_codes - seed_codes) or '无'}")

        con.executemany('UPDATE unified_fund_list SET valuation_method=? WHERE fund_code=?',
                        [(vm, c) for c, vm in VALUATION_METHOD.items()])
        # 按基金清空再整批写，避免删腿后库里留残腿
        con.executemany('DELETE FROM fund_hedge_legs WHERE fund_code=?',
                        [(c,) for c in seed_codes])
        con.executemany('''INSERT INTO fund_hedge_legs
            (fund_code, symbol, delivery_month, weight, currency, exchange, name, sort_order, updated_at)
            VALUES (?,?,?,?,?,?,?,?, datetime('now','localtime'))''', HEDGE_LEGS)
        con.commit()

        n_vm = con.execute("SELECT COUNT(*) FROM unified_fund_list "
                           "WHERE valuation_method IS NOT NULL AND valuation_method<>''").fetchone()[0]
        n_leg = con.execute('SELECT COUNT(*) FROM fund_hedge_legs').fetchone()[0]
        print(f"[seed] ✅ valuation_method {n_vm}/{len(db_codes)} 只；对冲腿 {n_leg} 条")

        if args.report:
            print("\n[seed] 逐只对照:")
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
