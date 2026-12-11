# -*- coding: utf-8 -*-
"""[2026-12-10] 回归：valuation_routing 从 YAML 迁到 DB 后判定必须逐条一致。

断言：
  1) valuation_data_engine.py 不再 import yaml、不再有 lof_config.yaml 路径常量
  2) DB 读出的 methods / category_fallback 与 YAML 原节逐条相等
  3) resolve_method / hedge_allowed 行为不变（含「生产只有 QDII日本 1 条 fallback」）
  4) 库无表时落内置应急默认，估值不炸
  5) 写完库 invalidate 后立刻生效

运行： python arbcore/tests/test_valuation_routing_db.py
"""
import os
import sys
import ast
import sqlite3
import tempfile

_SRC = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

PASS = 0
FAIL = 0


def ok(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  PASS', name)
    else:
        FAIL += 1
        print('  FAIL', name, detail)


DDL = '''CREATE TABLE valuation_routing(
    route_type TEXT NOT NULL, route_key TEXT NOT NULL,
    static_hedge INTEGER, dynamic_hedge INTEGER,
    fallback_method TEXT DEFAULT '', note TEXT DEFAULT '',
    updated_at TIMESTAMP, PRIMARY KEY(route_type,route_key))'''

METHODS = {
    '': (1, 1), 'etf': (1, 1), 'basket': (0, 0),
    'index': (0, 1), 'equity_asia': (0, 0), 'lof_domestic': (0, 0),
}


def make_tmp_db(with_table=True):
    tmp = tempfile.mkdtemp(prefix='val_route_')
    db = os.path.join(tmp, 'arb_master.db')
    con = sqlite3.connect(db)
    if with_table:
        con.execute(DDL)
        for key, (sh, dh) in METHODS.items():
            con.execute('INSERT INTO valuation_routing(route_type,route_key,static_hedge,dynamic_hedge) '
                        "VALUES ('method',?,?,?)", (key, sh, dh))
        con.execute('INSERT INTO valuation_routing(route_type,route_key,fallback_method) '
                    "VALUES ('category_fallback','QDII日本','index')")
        con.commit()
    con.close()
    return db


def main():
    db = make_tmp_db()
    import arbcore.database.db_manager as dm
    dm._resolve_db_path = lambda: db
    import arbcore.calculators.valuation_data_engine as ve
    ve.invalidate_valuation_routing_cache()

    print('=== 场景1：源码零 YAML 依赖 ===')
    src = open(ve.__file__, encoding='utf-8').read()
    tree = ast.parse(src)
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports.append(node.module or '')
    ok('模块无 yaml import', not any(str(m).startswith('yaml') for m in imports), imports)
    strings = [n.value for n in ast.walk(tree)
               if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    ok('无 lof_config.yaml 字符串常量',
       not any('lof_config.yaml' in s for s in strings))

    print('\n=== 场景2：与 YAML 原节逐条零差异（YAML 已于 2026-12-11 删除 ⇒ SKIP）===')
    import yaml
    cfg_path = os.path.join(_SRC, 'arbcore', 'config', 'lof_config.yaml')
    try:
        with open(cfg_path, encoding='utf-8') as f:
            expected = yaml.safe_load(f)['valuation_routing']
    except FileNotFoundError:
        print('  SKIP: lof_config.yaml 已删除（本场景是迁移期的一次性核对工具，使命已完成）')
        expected = None
    if expected is not None:
        got = ve.load_valuation_routing()
        ok('methods 6 条逐条相等', got['methods'] == expected['methods'], got['methods'])
        ok('category_fallback 逐条相等',
           got['category_fallback'] == expected['category_fallback'], got['category_fallback'])
    ok('生产 fallback 只有 QDII日本', list(ve.load_valuation_routing()['category_fallback']) == ['QDII日本'])

    print('\n=== 场景3：判定行为不变 ===')
    ok("resolve_method('', QDII日本) = index", ve.resolve_method('', 'QDII日本') == 'index')
    ok("resolve_method('', QDII亚洲) = ''（YAML 无该行）", ve.resolve_method('', 'QDII亚洲') == '')
    ok("resolve_method('etf') = etf", ve.resolve_method('etf', 'QDII日本') == 'etf')
    ok('basket 静态禁 hedge', ve.hedge_allowed('basket', '', 'static') is False)
    ok('index 动态允许 hedge', ve.hedge_allowed('index', '', 'dynamic') is True)
    ok('index 静态禁 hedge', ve.hedge_allowed('index', '', 'static') is False)
    ok('QDII日本 静态禁 hedge（靠 fallback）',
       ve.hedge_allowed('', 'QDII日本', 'static') is False)
    ok('QDII亚洲 静态允许 hedge（YAML 没有该 fallback）',
       ve.hedge_allowed('', 'QDII亚洲', 'static') is True)
    ok('equity_asia 静态/动态都禁 hedge',
       ve.hedge_allowed('equity_asia', '', 'static') is False
       and ve.hedge_allowed('equity_asia', '', 'dynamic') is False)

    print('\n=== 场景4：库无表 → 内置应急默认（不炸估值） ===')
    db2 = make_tmp_db(with_table=False)
    dm._resolve_db_path = lambda: db2
    # 冷启动场景：清掉上次成功的缓存，才会走内置默认；
    # 有缓存时实现刻意「沿用旧值」，不因库抖动切换路由。
    ve._routing_cache = None
    ve.invalidate_valuation_routing_cache()
    fallback = ve.load_valuation_routing()
    ok('methods 仍有 6 条', len(fallback['methods']) == 6)
    ok('应急 fallback 4 条（比生产保守）', len(fallback['category_fallback']) == 4)
    ok('应急下 QDII亚洲 禁 hedge', ve.hedge_allowed('', 'QDII亚洲', 'static') is False)
    dm._resolve_db_path = lambda: db
    ve.invalidate_valuation_routing_cache()

    print('\n=== 场景5：改库后 invalidate 立刻生效 ===')
    con = sqlite3.connect(db)
    con.execute("UPDATE valuation_routing SET dynamic_hedge=0 WHERE route_type='method' AND route_key='index'")
    con.commit()
    con.close()
    ve.invalidate_valuation_routing_cache()
    ok('index 动态 hedge 被库改成 False', ve.hedge_allowed('index', '', 'dynamic') is False)
    con = sqlite3.connect(db)
    con.execute("UPDATE valuation_routing SET dynamic_hedge=1 WHERE route_type='method' AND route_key='index'")
    con.commit()
    con.close()
    ve.invalidate_valuation_routing_cache()

    print(f'\nPASS={PASS} FAIL={FAIL}')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
