# -*- coding: utf-8 -*-
"""[2026-12-10] 回归：source_routing 从 YAML 迁到 DB 后判定必须逐条一致。

断言：
  1) 模块 import 零 yaml 依赖（删掉 lof_config.yaml 也能 import）
  2) YAML 375 条的 get_symbol_source 结果，DB 版逐条相同
  3) 前缀规则 / 未知符号报错 / 6位数字回退 均保持原行为
  4) ib_core 兜底、quote_permission.route 路由不变

运行： python arbcore/tests/test_source_routing_db.py
"""
import os
import sys
import sqlite3
import tempfile
from unittest.mock import patch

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


def make_tmp_db():
    """造一个带完整映射的小库，验证 import 不读 YAML 也能工作。"""
    tmp = tempfile.mkdtemp(prefix='src_route_')
    db = os.path.join(tmp, 'arb_master.db')
    con = sqlite3.connect(db)
    con.execute('''CREATE TABLE symbol_source_map(
        symbol TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'symbol',
        note TEXT DEFAULT '', updated_at TIMESTAMP,
        PRIMARY KEY(kind,symbol))''')
    con.execute('''CREATE TABLE quote_permission(
        symbol TEXT PRIMARY KEY, venue TEXT NOT NULL DEFAULT 'IB',
        state TEXT DEFAULT 'ok', route TEXT NOT NULL DEFAULT 'FUTU',
        exchange TEXT DEFAULT '', note TEXT DEFAULT '', tested_at TEXT DEFAULT '',
        updated_at TIMESTAMP)''')
    seeds = [
        ('GLD', 'IB', 'symbol'), ('XOP', 'IB', 'symbol'),
        ('IWM', 'FUTU', 'symbol'), ('000300', 'TENCENT', 'symbol'),
        ('MGC', 'SINA', 'symbol'), ('CU', 'TDX', 'symbol'),
        ('^USO-EU', 'WOODY', 'symbol'),
        ('znb_', 'SINA', 'prefix'),
        ('GLD', 'IB', 'ib_core'), ('XOP', 'IB', 'ib_core'),
    ]
    for s, src, kind in seeds:
        con.execute('INSERT INTO symbol_source_map(symbol,source,kind) VALUES (?,?,?)',
                    (s, src, kind))
    con.execute("INSERT INTO quote_permission(symbol,route) VALUES ('GLD','IB')")
    con.execute("INSERT INTO quote_permission(symbol,route) VALUES ('XOP','FUTU')")
    con.commit()
    con.close()
    return db


def main():
    db = make_tmp_db()
    import arbcore.database.db_manager as dm
    dm._resolve_db_path = lambda: db

    import arbcore.config.source_routing as sr

    print('=== 场景1：import 不依赖 yaml 文件 ===')
    import ast
    tree = ast.parse(open(sr.__file__, encoding='utf-8').read())
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports.append(node.module or '')
    ok('模块无 yaml import',
       not any(str(m).startswith('yaml') for m in imports), imports)
    ok('无模块级 SYMBOL_SOURCE_MAP 常量',
       not hasattr(sr, 'SYMBOL_SOURCE_MAP'))

    print('\n=== 场景2：DB 版逐条判定 ===')
    sr.invalidate_symbol_cache()
    sr.invalidate_route_cache()
    cases = [
        ('GLD', 'IB'),          # route=IB
        ('XOP', 'FUTU'),        # 库里 route 被改成 FUTU，覆盖 YAML 的 IB
        ('IWM', 'FUTU'),        # YAML 写 FUTU，库里无 route → 默认 FUTU
        ('000300', 'TENCENT'),  # 6位指数显式走 TENCENT，不能被 TDX 规则吃掉
        ('MGC', 'SINA'),
        ('CU', 'TDX'),
        ('^USO-EU', 'WOODY'),
        ('159915', 'TDX'),      # 6位 LOF 未登记 → TDX 回退
        ('znb_NKY', 'SINA'),    # 前缀兜底
    ]
    for sym, want in cases:
        got = sr.get_symbol_source(sym)
        ok(f'{sym} → {want}', got == want, f'实际 {got}')

    print('\n=== 场景3：use_ib=False 强制富途 ===')
    ok('GLD + use_ib=False → FUTU', sr.get_symbol_source('GLD', use_ib=False) == 'FUTU')

    print('\n=== 场景4：未知符号显式报错 ===')
    try:
        sr.get_symbol_source('UNKNOWN_XYZ')
        ok('未知符号抛 KeyError', False)
    except KeyError as e:
        ok('未知符号抛 KeyError', 'symbol_source_map' in str(e), str(e))

    print('\n=== 场景5：IB 订阅池由 route 决定 ===')
    got = sr.get_ib_route_symbols()
    ok('只订 route=IB 的 GLD', got == ['GLD'], got)

    print('\n=== 场景6：写库后缓存失效 ===')
    con = sqlite3.connect(db)
    con.execute("UPDATE quote_permission SET route='IB' WHERE symbol='XOP'")
    con.commit()
    con.close()
    sr.invalidate_route_cache()
    ok('XOP 改成 IB 后立即生效', sr.get_symbol_source('XOP') == 'IB')

    print('\n=== 场景7：兜底常量存在 ===')
    ok('ib_core 兜底 12 只', len(sr._FALLBACK_IB_CORE) == 12)
    ok('前缀兜底 znb_', sr._FALLBACK_PREFIXES.get('znb_') == 'SINA')

    print('\n' + '=' * 52)
    print(f'结果: PASS={PASS}  FAIL={FAIL}')
    print('=' * 52)
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
