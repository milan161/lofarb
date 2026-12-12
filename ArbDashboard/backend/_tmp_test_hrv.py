import sys, os, sqlite3
sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.abspath('../..'))
class _DB:
    db_path = r'D:\Study\ARB\_shared\arb_master.db'
from services.holding_service import HoldingService
hs = HoldingService(_DB())
for fund in ('160723','501018'):
    conn = sqlite3.connect(_DB.db_path)
    rows = [dict(date=r[0], official_nav=r[1], holding_static_val=r[2])
            for r in conn.execute("select date,nav,holding_static_val from unified_fund_history where fund_code=? and date>='2026-12-01' order by date",(fund,))]
    conn.close()
    hs.get_historical_hrv_1600_rows(fund, rows)
    print('='*24, fund)
    for r in rows:
        def f(x):
            return '-' if x is None else (f'{x:.4f}' if isinstance(x,float) else str(x))
        print(r['date'], 'status=', f(r.get('hrv_status')),
              'hrv=', f(r.get('hrv_1600')), f"err={f(r.get('hrv_err_pct'))}",
              '| m=', f(r.get('hrv_m')), f"merr={f(r.get('hrv_m_err_pct'))}",
              '| stale=', r.get('hrv_m_stale'),
              '| missing=', (r.get('hrv_m_missing') or '')[:70])
