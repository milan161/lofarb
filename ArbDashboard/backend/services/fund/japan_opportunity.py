# -*- coding: utf-8 -*-
"""QDII日本：日频套利机会面板 + 近 5/10/20 日分位（2026-12-16 东哥定）。

只读：不写库、不联网、不依赖 ARM；数据全部来自本机主库 arb_master.db：
  - unified_fund_history：price / nav / static_val / holding_static_val
  - fund_report_holdings：季报底层 ETF（1320/1321/1330/1346）与权重
  - usa_etf_daily_prices：底层 ETF 东京收盘价
  - index_history：N225 收盘

指标（日频，四只日本 ETF 各算；口径与 200_4 §13 对齐）：
  prem_pct      表观溢价% = price/nav − 1
  err_pct       误差%     = static_val/nav − 1（woody 指数法 vs 公布净值）
  true_prem_pct 真实溢价% = price/static_val − 1
  dev_pct       底层偏离% = (etf_close/n225_close) ÷ 前 20 个有效交易日均值 − 1（层③水平值）
  hsv_err_pct   穿透精度% = holding_static_val/nav − 1（仅参考，非信号）

分位：每个指标在「近 5/10/20 个交易日（含当日）」有效值中的百分位（0~100）。
状态：_classify() 纯展示标签（阈值见 STATE_RULE），不构成自动交易。
"""
import sqlite3
from statistics import mean

JAPAN_CODES = ('513880', '159866', '513000', '513520')

# 季报持仓表没落时的兜底（200_4 §13.9 权威表）
_ETF_FALLBACK = {
    '513880': ('1346', 0.9214),
    '159866': ('1320', 0.9937),
    '513000': ('1330', 0.9409),
    '513520': ('1321', 0.9880),
}

STATE_RULE = (
    '机会: 误差≥+0.5% 或 底层偏离≤−0.5%；反向: 误差≤−0.5% 或 底层偏离≥+0.5%；'
    '表观溢价20日分位≥80=溢价高位⚠，≤50=安全垫好'
)
FORMULA = (
    '表观溢价=价/NAV−1；误差=EST/NAV−1；真实溢价=价/EST−1；'
    '底层偏离=(ETF收盘/N225收盘)÷前20日均值−1；分位=近5/10/20日（含当日）'
)

_DEV_LOOKBACK = 20      # 底层偏离的均值回看窗口
_DEV_JUMP_LIMIT = 0.5   # 比值单日变动 >50% 视为坏值（1321 的 1/100 错值）


def _pct_rank(vals, x):
    """x 在 vals 中的百分位（0~100，含等于）。vals 为空返回 None。"""
    if not vals:
        return None
    return sum(1 for v in vals if v <= x) / len(vals) * 100.0


def _classify(err, dev, prem_p20):
    op = (err is not None and err >= 0.5) or (dev is not None and dev <= -0.5)
    rev = (err is not None and err <= -0.5) or (dev is not None and dev >= 0.5)
    if op and not rev:
        if prem_p20 is not None and prem_p20 >= 80:
            return 'opportunity_risky'
        if prem_p20 is not None and prem_p20 <= 50:
            return 'opportunity_safe'
        return 'opportunity'
    if rev and not op:
        return 'reverse'
    return 'watch'


def _connect_ro(db_path):
    p = str(db_path).replace('\\', '/')
    return sqlite3.connect(f'file:{p}?mode=ro', uri=True)


def get_japan_opportunity(fund_code: str, days: int = 40, db_path: str = None) -> dict:
    """返回 {ok, fund_code, etf_symbol, weight, days, rows(倒序), formula, state_rule}。"""
    out = {
        'ok': False, 'fund_code': fund_code, 'etf_symbol': None, 'weight': None,
        'days': days, 'rows': [], 'formula': FORMULA, 'state_rule': STATE_RULE,
    }
    if fund_code not in JAPAN_CODES:
        out['error'] = '仅支持 QDII日本四只（513880/159866/513000/513520）'
        return out
    if not db_path:
        from arbcore.database.db_manager import _resolve_db_path
        db_path = _resolve_db_path()

    conn = _connect_ro(db_path)
    try:
        # 底层 ETF 与权重：季报持仓表最新一期优先，缺失用权威兜底表
        sym, weight = _ETF_FALLBACK.get(fund_code, (None, None))
        try:
            row = conn.execute(
                "SELECT symbol, weight FROM fund_report_holdings "
                "WHERE fund_code=? AND symbol IS NOT NULL AND symbol<>'' "
                "ORDER BY report_period DESC, id DESC LIMIT 1", (fund_code,)).fetchone()
            if row and row[0]:
                sym = str(row[0])
                if row[1] is not None:
                    weight = float(row[1])
        except Exception:
            pass
        out['etf_symbol'], out['weight'] = sym, weight

        # 基金日频历史（升序）
        rows = conn.execute(
            "SELECT date, price, nav, static_val, holding_static_val "
            "FROM unified_fund_history WHERE fund_code=? ORDER BY date ASC",
            (fund_code,)).fetchall()
        if not rows:
            out['error'] = 'unified_fund_history 无该基金数据'
            return out

        # 底层 ETF 收盘价、N225 收盘
        etf_px = {}
        if sym:
            for d, p in conn.execute(
                    "SELECT date, price FROM usa_etf_daily_prices "
                    "WHERE symbol=? AND price IS NOT NULL AND price>0 ORDER BY date ASC", (sym,)):
                etf_px[d] = float(p)
        n225 = {}
        for d, c in conn.execute(
                "SELECT date, close FROM index_history "
                "WHERE symbol='N225' AND close IS NOT NULL AND close>0 ORDER BY date ASC"):
            n225[d] = float(c)

        # 层③底层偏离：比值 = ETF收盘 / N225收盘；剔除 >50% 跳变的坏值后，相对前 20 个有效交易日均值
        ratio_seq = []
        for r in rows:
            d = r[0]
            if d in etf_px and d in n225 and n225[d] > 0:
                ratio = etf_px[d] / n225[d]
                if ratio_seq and abs(ratio / ratio_seq[-1][1] - 1) > _DEV_JUMP_LIMIT:
                    continue  # 坏值不进序列也不做基准
                ratio_seq.append((d, ratio))
        dev_map = {}
        for i in range(_DEV_LOOKBACK, len(ratio_seq)):
            d, ratio = ratio_seq[i]
            base = mean(x[1] for x in ratio_seq[i - _DEV_LOOKBACK:i])
            if base > 0:
                dev_map[d] = (ratio / base - 1.0) * 100.0

        # 逐日指标
        recs = []
        for d, price, nav, sv, hsv in rows:
            prem = ((price / nav - 1.0) * 100.0) if (price and nav and nav > 0) else None
            err = ((sv / nav - 1.0) * 100.0) if (sv and nav and nav > 0) else None
            tp = ((price / sv - 1.0) * 100.0) if (price and sv and sv > 0) else None
            hsv_err = ((hsv / nav - 1.0) * 100.0) if (hsv and nav and nav > 0) else None
            recs.append({
                'date': d,
                'price': round(float(price), 4) if price is not None else None,
                'nav': round(float(nav), 4) if nav is not None else None,
                'est': round(float(sv), 4) if sv is not None else None,
                'hsv': round(float(hsv), 4) if hsv is not None else None,
                'etf_close': round(etf_px[d], 2) if d in etf_px else None,
                'n225_close': round(n225[d], 2) if d in n225 else None,
                'prem_pct': round(prem, 3) if prem is not None else None,
                'err_pct': round(err, 3) if err is not None else None,
                'true_prem_pct': round(tp, 3) if tp is not None else None,
                'dev_pct': round(dev_map[d], 3) if d in dev_map else None,
                'hsv_err_pct': round(hsv_err, 3) if hsv_err is not None else None,
            })

        # 分位（近 5/10/20 个交易日窗口，含当日；窗口内有效值 <3 则不给）
        metrics = ('prem_pct', 'err_pct', 'dev_pct', 'true_prem_pct')
        for i, rec in enumerate(recs):
            for m in metrics:
                x = rec[m]
                for n in (5, 10, 20):
                    key = f"{m.replace('_pct', '')}_p{n}"
                    if x is None:
                        rec[key] = None
                        continue
                    vals = [recs[j][m] for j in range(max(0, i - n + 1), i + 1)
                            if recs[j][m] is not None]
                    rec[key] = round(_pct_rank(vals, x), 1) if len(vals) >= 3 else None

        for rec in recs:
            rec['state'] = _classify(rec['err_pct'], rec['dev_pct'], rec['prem_p20'])

        # 返回最近 days 行（最新在前）
        days = max(1, min(int(days or 40), 250))
        out.update({'ok': True, 'days': days, 'rows': list(reversed(recs[-days:]))})
        return out
    finally:
        try:
            conn.close()
        except Exception:
            pass
