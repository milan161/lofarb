import sys, os, sqlite3, statistics as st
sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.abspath('../..'))


class _DB:
    db_path = r'D:\Study\ARB\_shared\arb_master.db'


from services.holding_service import HoldingService

hs = HoldingService(_DB())
for fund in ('160723', '501018'):
    conn = sqlite3.connect(_DB.db_path)
    rows = [dict(date=r[0], official_nav=r[1], holding_static_val=r[2])
            for r in conn.execute(
                "select date,nav,holding_static_val from unified_fund_history "
                "where fund_code=? and date>='2026-11-01' and date<='2026-12-11' order by date",
                (fund,))]
    conn.close()
    hs.get_historical_hrv_1600_rows(fund, rows)
    a = [abs(r['hrv_err_pct']) for r in rows if r.get('hrv_err_pct') is not None]
    b = [abs(r['hrv_m_err_pct']) for r in rows if r.get('hrv_m_err_pct') is not None]
    stt = {}
    for r in rows:
        k = r.get('hrv_status')
        stt[k] = stt.get(k, 0) + 1
    print('=== %s  n=%s/%s  status=%s' % (fund, len(a), len(b), stt))
    if a:
        print('  HRV@CL     MAE %.3f%%  median %.3f%%  max %.3f%%' % (st.mean(a), st.median(a), max(a)))
    if b:
        print('  HRV@realM  MAE %.3f%%  median %.3f%%  max %.3f%%' % (st.mean(b), st.median(b), max(b)))
    pairs = [(abs(r['hrv_err_pct']), abs(r['hrv_m_err_pct'])) for r in rows
             if r.get('hrv_err_pct') is not None and r.get('hrv_m_err_pct') is not None]
    gain = sum(1 for x, y in pairs if y < x)
    print('  逐日更优 %d/%d' % (gain, len(pairs)))
