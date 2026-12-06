# -*- coding: utf-8 -*-
"""临时探针：验证 QDII日本 报价日期守卫（用完即删）。"""
import os, sys
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))                                   # backend
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(_HERE))))  # src（arbcore 所在）

from arbcore.database.db_manager import DatabaseManager
from services.market_data_service import MarketDataService
from services.fund_service import FundService

db_path = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        '..', '..', '..', '..', '_shared', 'arb_master.db'))
db = DatabaseManager(db_path)
mds = MarketDataService(db)
fs = FundService(db, market_data_service=mds, config_service=None)

rows = fs.get_unified_dashboard_data()
print('type=', type(rows), 'len=', len(rows) if hasattr(rows, '__len__') else '?')
if isinstance(rows, dict):
    print('keys=', list(rows.keys())[:8])
    rows = rows.get('data') or []
if rows:
    print('sample keys=', list(rows[0].keys())[:20])
want = {'513000', '159866', '513520', '513880', '513800'}
print('%-8s %-10s %-10s %-10s %s' % ('code', 'rt_val', 'rt_prem', 'lof_ask1', 'nav_base'))
for r in rows:
    c = r.get('fund_code')
    if c in want:
        print('%-8s %-10s %-10s %-10s %s' % (
            c, r.get('rt_val'), r.get('rt_premium'), r.get('lof_ask1'), r.get('nav')))
