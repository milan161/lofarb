# -*- coding: utf-8 -*-
"""[2026-12-10 东哥定] 估值路由种子 —— 零 YAML 依赖。

背景：valuation_data_engine.load_valuation_routing() 原先读 lof_config.yaml 的
      `valuation_routing`，是「删 YAML 前最后一个硬骨头」。本脚本把 YAML 里
      **实际存在**的路由固化成本文件常量，灌进主库 `valuation_routing` 表，
      之后唯一真相源就是数据库。

本文件放在 arbcore/database/（重要文件），不放 arbcore/scripts/（东哥会删）。
上游来源：lof_config.yaml valuation_routing，2026-12-10 用 yaml.safe_load 逐条核对：
  methods 6 条：'' / etf / basket / index / equity_asia / lof_domestic
  category_fallback 1 条：QDII日本 → index
🔴 不要拿 valuation_data_engine._DEFAULT_ROUTING 的另外 3 条 fallback 来"补全"：
   那份内置默认是 YAML 读失败时的应急值，从来没在生产生效过，补进去会改变
   QDII亚洲 / 国内LOF / 现金管理 的 hedge 口径。

用法：
  python arbcore/database/seed_valuation_routing.py            # 写默认库，已存在的行不覆盖
  python arbcore/database/seed_valuation_routing.py --dry-run  # 只看要写什么
  python arbcore/database/seed_valuation_routing.py --force    # 用本常量覆盖库中同名行
"""
import os
import sqlite3
import sys

# YAML valuation_routing.methods，逐条原样抄录（bool 值不可推断，必须钉死）
METHODS = {
    '': {'static_hedge': True, 'dynamic_hedge': True},
    'etf': {'static_hedge': True, 'dynamic_hedge': True},
    'basket': {'static_hedge': False, 'dynamic_hedge': False},
    'index': {'static_hedge': False, 'dynamic_hedge': True},
    'equity_asia': {'static_hedge': False, 'dynamic_hedge': False},
    'lof_domestic': {'static_hedge': False, 'dynamic_hedge': False},
}

# YAML valuation_routing.category_fallback —— 生产只有这一条
CATEGORY_FALLBACK = {
    'QDII日本': 'index',
}

DDL = '''CREATE TABLE IF NOT EXISTS valuation_routing (
    route_type TEXT NOT NULL,
    route_key TEXT NOT NULL,
    static_hedge INTEGER,
    dynamic_hedge INTEGER,
    fallback_method TEXT DEFAULT '',
    note TEXT DEFAULT '',
    updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (route_type, route_key)
)'''

_SOURCE_NOTE = '2026-12-10 从 lof_config.yaml valuation_routing 逐条迁移'


def resolve_db_path():
    env = os.environ.get('ARB_MASTER_DB')
    if env:
        return env
    cur = os.path.dirname(os.path.abspath(__file__))
    while True:
        cand = os.path.join(cur, '_shared', 'arb_master.db')
        if os.path.exists(cand):
            return cand
        parent = os.path.dirname(cur)
        if parent == cur:
            raise SystemExit('找不到 _shared/arb_master.db，请设 ARB_MASTER_DB')
        cur = parent


def main():
    db = resolve_db_path()
    dry = '--dry-run' in sys.argv
    force = '--force' in sys.argv
    print(f'seed_valuation_routing: 库={db} dry_run={dry} force={force}')
    print(f'  methods={len(METHODS)} 条, category_fallback={len(CATEGORY_FALLBACK)} 条')

    if dry:
        for k, v in METHODS.items():
            print(f"  method           {k!r:16} static={v['static_hedge']} dynamic={v['dynamic_hedge']}")
        for k, v in CATEGORY_FALLBACK.items():
            print(f'  category_fallback {k!r:16} -> {v!r}')
        return

    con = sqlite3.connect(db)
    try:
        con.execute(DDL)
        upsert = ('ON CONFLICT(route_type,route_key) DO UPDATE SET '
                  'static_hedge=excluded.static_hedge, dynamic_hedge=excluded.dynamic_hedge, '
                  "updated_at=datetime('now','localtime')") if force else 'ON CONFLICT DO NOTHING'
        n = 0
        for key, rule in METHODS.items():
            cur = con.execute(
                f'''INSERT INTO valuation_routing
                    (route_type,route_key,static_hedge,dynamic_hedge,note)
                    VALUES ('method',?,?,?,?) {upsert}''',
                (str(key), int(bool(rule['static_hedge'])), int(bool(rule['dynamic_hedge'])),
                 _SOURCE_NOTE))
            n += cur.rowcount
        for category, method in CATEGORY_FALLBACK.items():
            cur = con.execute(
                f'''INSERT INTO valuation_routing
                    (route_type,route_key,fallback_method,note)
                    VALUES ('category_fallback',?,?,?) {upsert}''',
                (str(category), str(method), _SOURCE_NOTE))
            n += cur.rowcount
        con.commit()
        counts = dict(con.execute(
            'SELECT route_type, count(*) FROM valuation_routing GROUP BY route_type').fetchall())
        print(f'seed_valuation_routing: 写入 {n} 行, 现有 {counts}')
    finally:
        con.close()


if __name__ == '__main__':
    main()
