#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主库初始化 / 结构自愈（开源部署入口）。

[AI-2026-11-30] 背景：开源后外部用户 clone 仓库，库是空的或历史旧库，
缺 writer / usd_cny_spot / jpy_cny_spot 列与 symbol_master 表，
导致 011 流水线静态估值全线异常、在岸价直连失败。

本脚本不重复任何 schema 定义（唯一真相源 = db_manager.DatabaseManager.init_db()），
只做三件事：
  1. 解析目标库路径（--db > ARB_MASTER_DB > _resolve_db_path()）
  2. 实例化 DatabaseManager 触发 init_db()（幂等：建表 + 补列，旧库已存在则跳过）
  3. 校验关键列/表是否齐全，逐项打印，便于开源用户自查

用法：
    python -m arbcore.database.init_db                 # 默认路径
    python -m arbcore.database.init_db --db D:/_shared/arb_master.db
    python arbcore/database/init_db.py --db /path/to/arb_master.db

⚠️ init_db() 会 DROP 若干废弃表（futures_data / future_calibration 等），
   但不触碰任何估值锚点表的数据行（unified_fund_history / fund_basket_weights 等）。
   对已有主库是安全的；仍建议执行前备份。
"""

import argparse
import os
import sqlite3
import sys

# 支持 python arbcore/database/init_db.py 直接运行
if __package__ in (None, ''):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from arbcore.database.db_manager import DatabaseManager, _resolve_db_path

# 关键结构清单：(表, 必备列)。缺任一即判为结构未齐。
_REQUIRED = (
    ('exchange_rate', ('usd_cny_mid', 'usd_cny_spot', 'jpy_cny_spot', 'jpy_cny_mid')),
    ('unified_fund_history', ('date', 'fund_code', 'static_val', 'holding_static_val', 'writer')),
    ('unified_fund_list', ('fund_code',)),
    ('fund_basket_weights', ('fund_code',)),
    ('fund_daily_factors', ('fund_code',)),
    ('symbol_master', ('symbol', 'active')),
)


def verify(db_path):
    """只读校验关键列/表，返回缺失项列表。"""
    missing = []
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        for table, cols in _REQUIRED:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                                (table,)).fetchall()
            if not rows:
                missing.append(f"缺表: {table}")
                continue
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for col in cols:
                if col not in have:
                    missing.append(f"缺列: {table}.{col}")
    finally:
        conn.close()
    return missing


def main():
    ap = argparse.ArgumentParser(description='初始化 / 自愈 arb_master.db 结构（幂等）')
    ap.add_argument('--db', default=None,
                    help='目标库路径；缺省依次取 ARB_MASTER_DB 环境变量、_resolve_db_path()')
    args = ap.parse_args()

    db_path = os.path.abspath(args.db or os.environ.get('ARB_MASTER_DB') or _resolve_db_path())
    existed = os.path.exists(db_path)
    print(f"[init_db] 目标库: {db_path}")
    print(f"[init_db] 文件状态: {'已存在（将幂等补列/补表）' if existed else '不存在（将新建）'}")

    # 唯一真相源：DatabaseManager.__init__ 内调用 init_db()
    DatabaseManager(db_path=db_path)

    missing = verify(db_path)
    if missing:
        print("[init_db] ❌ 结构校验未通过，请检查 db_manager.init_db() 是否落后于本清单：")
        for m in missing:
            print(f"  - {m}")
        return 1

    print("[init_db] ✅ 结构校验通过：关键表与列齐全，可启动后端。")
    print("[init_db] ⚠️ 提醒：本脚本只修结构，不灌数据。数据仍需你自己的采集/VPS 通道。")
    return 0


if __name__ == '__main__':
    sys.exit(main())
