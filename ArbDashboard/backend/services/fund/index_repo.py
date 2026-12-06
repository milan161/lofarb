import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import requests
from typing import Dict, List, Any, Optional
from services.fund.http_clients import _sina_session, _throttle_sina_request
from services.fund.futures_quotes import _is_trading_day, _sina_field, _nk_quote_date, _quote_newer_than_base

logger = logging.getLogger('services.fund_service')


_prefetch_cache = {}
_prefetch_cache_time = 0

# [V10.9] 非标代码映射表（模块级，prefetch_index_changes 和 fallback 共用）
_INDEX_CODE_MAP = {
    '中小100': '399011', '移动互联': '399363', '中证500': '000905',
    '中证TMT': '399989', '中证白酒': '399997', '中证消费': '399932',
    '中证养老': '399812', '中证银行': '399986', '国证有色': '399395',
    '证券公司': '399975', '国企改革': '399974',
    'SZ399989': '399989', 'SZ399990': '399990', 'SZ399993': '399993',
    'H30094': '000852',
    '930713': '399006', '930875': '399006',
    '930720': '399005', '930997': '399005',
    'CES300.HI': '399300',
    'KWEB': None, 'RSPH': None,
}

def _clean_index_symbol(sym: str) -> str:
    """对指数符号做清洗和映射，返回可用于 index_history 查询的代码"""
    clean = sym.strip().upper()
    if not clean:
        return ''
    # 映射表
    if clean in _INDEX_CODE_MAP:
        return _INDEX_CODE_MAP[clean] or ''
    # ^ 前缀（如 ^HSI）
    if clean.startswith('^'):
        clean = clean[1:]
    # .CSI 后缀
    if clean.endswith('.CSI'):
        clean = clean[:-4]
    # SZ/SH 前缀
    if clean.startswith('SZ') or clean.startswith('SH'):
        clean = clean[2:]
    # 再次查映射表
    if clean in _INDEX_CODE_MAP:
        return _INDEX_CODE_MAP[clean] or ''
    # HK 指数保持原样
    # A股 6位纯数字保持原样
    return clean

def _is_hk_index_symbol(clean_sym: str) -> bool:
    """判断清洗后的符号是否为港股指数"""
    if not clean_sym:
        return False
    hk_prefixes = ('HSI', 'HSTECH', 'HSCEI', 'HSCI', 'HSCCI', 'HSSCNE',
                   'HSSI', 'HSMI', 'HSSFML25', 'HSSCBBAI',
                   'HSHK', 'HSCIC', 'HSI50', 'HSML25', 'HSCC',
                   'HSCE', 'HSH', 'HSI100', 'HSI200', 'HSI500',
                   'HSCON', 'HSFIN', 'HSIND', 'HSENER', 'HSUTIL',
                   'HSPROP', 'HSINFO', 'HSIT', 'HSMT', 'HSCONS',
                   'HSMED', 'HSHEAL', 'HSRE', 'HSCOM', 'HSFIN25',
                   'HSHK50', 'HSCN', 'HSINT', 'HSREIT', 'HSUTIL')
    return any(clean_sym.upper().startswith(p) for p in hk_prefixes)

def _is_a_share_index_symbol(clean_sym: str) -> bool:
    """判断清洗后的符号是否为A股指数（6位纯数字）"""
    if not clean_sym:
        return False
    return clean_sym.isdigit() and len(clean_sym) == 6

def _classify_index_symbol(sym: str) -> str:
    """
    对单个 symbol 做清洗 + 分类，返回 ('a_share'|'hk'|'other', original_sym)
    """
    if not sym or sym == '-':
        return ('skip', '')
    clean = _clean_index_symbol(sym)
    if not clean:
        return ('skip', '')
    # 美股ETF 标记为 skip（走IB/Futu）
    US_ETF_KEYWORDS = {'XOP', 'GLD', 'USO', 'SPY', 'QQQ', 'XBI', 'XLY', 'SOXX',
                       'ARKK', 'ARKG', 'EEM', 'VWO', 'INDA', 'EWJ', 'KWEB', 'RSPH',
                       'LQD', 'HYG', 'TLT', 'IEF', 'SHY', 'AGG', 'BND'}
    if any(etf in clean.upper() for etf in US_ETF_KEYWORDS):
        return ('skip', '')
    if _is_a_share_index_symbol(clean):
        return ('a_share', sym)
    if _is_hk_index_symbol(clean):
        return ('hk', sym)
    return ('other', sym)

def _build_index_daily_backup(symbols: List[str], conn, now) -> Dict[str, Dict[str, float]]:
    """[V10.16] 从 index_history 备用源读取最新收盘价，并计算真实涨跌幅

    涨跌幅 = (最新收盘价 - 前一个交易日收盘价) / 前一个交易日收盘价 × 100

    index_history 表包含 84 个指数、12946 条记录（含全部港股/A股/CSI），
    由 backfill_tdx_index.py 通过 TDX 回补写入。

    场景举例：
    - 周一 17:00（收盘后）：最新=周一收盘价, 前一=上周五收盘价 → pct=周一真实涨跌幅
    - 周六（周末）：最新=上周五收盘价, 前一=上周四收盘价 → pct=上周五真实涨跌幅
    - 盘中（当天数据已入库）：最新=今天盘中, 前一=昨天收盘价 → pct 就是实时涨跌幅
    """
    if not conn or not symbols:
        return {}

    # 1. 清洗所有符号
    orig_to_clean = {}
    clean_set = set()
    for sym in symbols:
        if not sym or sym == '-':
            continue
        c = _clean_index_symbol(sym)
        if c:
            orig_to_clean[sym] = c
            clean_set.add(c)

    if not clean_set:
        return {}

    # 2. 从 index_history 用 ROW_NUMBER pivot 取每个 symbol 最新两条收盘价
    #    LAG 在 rn=1 行永远是 NULL，所以改用 rn=1 和 rn=2 的 GROUP BY pivot
    placeholders = ','.join(['?' for _ in clean_set])
    rows = conn.execute(f"""
        SELECT symbol,
            MAX(CASE WHEN rn = 1 THEN close END) as latest_close,
            MAX(CASE WHEN rn = 2 THEN close END) as prev_close,
            MAX(CASE WHEN rn = 1 THEN date END) as latest_date
        FROM (
            SELECT symbol, close, date,
                ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date DESC) as rn
            FROM index_history
            WHERE symbol IN ({placeholders})
        )
        WHERE rn IN (1, 2)
        GROUP BY symbol
    """, list(clean_set)).fetchall()

    # 3. 计算真实涨跌幅
    db_data = {}
    for symbol, latest_price, prev_price, latest_date in rows:
        if latest_price and latest_price > 0:
            if prev_price and prev_price > 0 and prev_price != latest_price:
                pct = (latest_price - prev_price) / prev_price * 100
            else:
                pct = 0.0  # 只有一条记录或价格平盘
            # [2026-12-06] 带出收盘日 + 来源标记：下游 3.2「简化指数估值」据此判「是不是今天的行情」，
            # 避免把「上周五收盘 vs 上周四收盘」当成今天的涨跌幅再用净值乘一遍（双算）。
            db_data[symbol] = {"price": latest_price, "pct": round(pct, 4),
                               "date": str(latest_date)[:10] if latest_date else '',
                               "src": "db_backup"}

    # 3.5 [FIX] 当清洗后的符号在数据库中没有数据时，尝试用原始符号查询
    # 例如: 930713.CSI -> 映射到 399006，但399006没有数据，而930713.CSI有数据
    missing_clean = clean_set - set(db_data.keys())
    if missing_clean:
        clean_to_orig = {}
        for orig_sym, clean_sym in orig_to_clean.items():
            if clean_sym in missing_clean:
                clean_to_orig[clean_sym] = orig_sym
        
        orig_symbols_to_query = list(clean_to_orig.values())
        if orig_symbols_to_query:
            placeholders2 = ','.join(['?' for _ in orig_symbols_to_query])
            rows2 = conn.execute(f"""
                SELECT symbol,
                    MAX(CASE WHEN rn = 1 THEN close END) as latest_close,
                    MAX(CASE WHEN rn = 2 THEN close END) as prev_close,
                    MAX(CASE WHEN rn = 1 THEN date END) as latest_date
                FROM (
                    SELECT symbol, close, date,
                        ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date DESC) as rn
                    FROM index_history
                    WHERE symbol IN ({placeholders2})
                )
                WHERE rn IN (1, 2)
                GROUP BY symbol
            """, orig_symbols_to_query).fetchall()
            
            for symbol, latest_price, prev_price, latest_date in rows2:
                if latest_price and latest_price > 0:
                    if prev_price and prev_price > 0 and prev_price != latest_price:
                        pct = (latest_price - prev_price) / prev_price * 100
                    else:
                        pct = 0.0
                    for clean_sym, orig_sym in clean_to_orig.items():
                        if orig_sym == symbol:
                            db_data[clean_sym] = {"price": latest_price, "pct": round(pct, 4),
                                                  "date": str(latest_date)[:10] if latest_date else '',
                                                  "src": "db_backup"}
                            break

    # 4. 映射回原始 symbols
    res = {}
    for orig_sym, clean_sym in orig_to_clean.items():
        data = db_data.get(clean_sym)
        if data:
            res[orig_sym] = data

    return res


def prefetch_index_changes(symbols: List[str], conn=None) -> Dict[str, Dict[str, float]]:
    """
    [V10.16] 收盘后不再爬实时数据：
    [AI-2026-07-07] 改用 exchange_calendars 日历判断各市场交易日

    - 非交易日（周末/假期）→ 全部指数走 index_history 收盘价，不调任何 API
    - 某交易所非交易日（如美股假期A股正常）→ 该交易所指数走 DB 备用源
    - 15:00后 A股指数 → 直接取 index_history 收盘价，不调API
    - 16:00后 港股指数 → 直接取 index_history 收盘价，不调API
    - 交易时段内 → 正常拉腾讯/新浪/东财API
    """
    global _prefetch_cache, _prefetch_cache_time
    import time
    # [V10.17] 缓存改为 symbol-aware：必须所有请求的符号都在缓存中才返回
    requested_set = set(s for s in symbols if s and s != '-')
    if time.time() - _prefetch_cache_time < 60 and _prefetch_cache:
        if requested_set.issubset(_prefetch_cache.keys()):
            return _prefetch_cache
    if not symbols:
        return {}

    now = datetime.now()
    from arbcore.utils.market_calendar import symbol_to_exchange, is_trading_day

    # ====== Step 0: 按交易所分组 ======
    exchange_syms = {}  # {exchange: [syms]}
    for sym in symbols:
        if not sym or sym == '-':
            continue
        ex = symbol_to_exchange(sym)
        if ex is None:
            continue  # 无法识别的跳过
        exchange_syms.setdefault(ex, []).append(sym)

    # ====== Step 1: 判断各交易所今日是否开市 + 盘中/收盘 ======
    db_results = {}
    api_syms = []
    _t_db_start = time.perf_counter()  # [埋点A] Step1 DB备用源开始

    for ex, syms in exchange_syms.items():
        # 1a. 是否交易日？
        if not is_trading_day(ex, now.date()):
            # 非交易日 → 全部走 DB 备用源
            if conn:
                try:
                    part = _build_index_daily_backup(syms, conn, now)
                    if part:
                        db_results.update(part)
                        logger.debug(f"[INDEX-DB] {ex} 非交易日 {now.date()}，"
                                     f"{len(part)}/{len(syms)} 个指数取上一交易日收盘价")
                except Exception as e:
                    logger.warning(f"[INDEX-DB] {ex} 备用源读取失败: {e}")
            continue

        # 1b. 交易日内：判断是否已收盘
        if ex == 'A_SHARE':
            closed = now.hour >= 15
        elif ex == 'XHKG':
            closed = now.hour >= 16
        elif ex == 'JPX':
            # [AI-2026-07-22] 日本指数(N225)不再需要实时行情，直接始终判定为收盘以读取 index_history 的 Yahoo 数据备用源
            closed = True
        else:
            # 其他交易所（如美股指数）默认不在此API获取
            closed = True

        if closed:
            if conn:
                try:
                    part = _build_index_daily_backup(syms, conn, now)
                    if part:
                        db_results.update(part)
                except Exception as e:
                    logger.warning(f"[INDEX-DB] {ex} 收盘备用源读取失败: {e}")
        else:
            api_syms.extend(syms)
    _t_db_end = time.perf_counter()  # [埋点A] Step1 DB备用源结束

    # ====== Step 2: 还在交易时段的 → 调 API ======
    api_results = {}
    _t_api_start = time.perf_counter()  # [埋点A]
    if api_syms:
        api_results = _fetch_realtime_indices(api_syms, now)
    _t_api_end = time.perf_counter()  # [埋点A]

    # [AI-2026-07-09] N225历史存储：每次获取实时数据后写入index_history，供T-1静态估值使用
    # N225历史无法通过TDX回采（新浪/东财均不支持历史K线），必须靠实时抓取积累
    if api_results:
        try:
            today_str = now.strftime('%Y-%m-%d')
            import sqlite3
            # [AI-2026-07-13] 修复路径少一层的问题：从 services/ 需往上3层到项目根，再到 database/
            # [AI-2026-08-16] 活库移出仓库根（物理隔离防泄漏）
            # [AI-2026-10-06] 搬入 src/ 后层数全变，改走 arbcore 统一解析（env ARB_MASTER_DB 优先 → _shared → database/ 上溯）
            from arbcore.database.db_manager import _resolve_db_path
            db_path = _resolve_db_path()
            conn_write = sqlite3.connect(db_path)
            for sym, data in api_results.items():
                if sym in ('.INX', '.NDX') and data.get('price', 0) > 0:
                    # [AI-2026-07-22] 将 INSERT OR REPLACE 改为 INSERT OR IGNORE，防止新浪实时数据覆盖 Yahoo 历史数据
                    conn_write.execute(
                        "INSERT OR IGNORE INTO index_history (symbol, date, close, source) VALUES (?, ?, ?, ?)",
                        (sym, today_str, data['price'], 'sina')
                    )
                    logger.debug(f"[INDEX-HISTORY] 写入 {sym} {today_str} close={data['price']}")
            conn_write.commit()
            conn_write.close()
        except Exception as e:
            logger.warning(f"写入N225历史数据异常: {e}")

    # ====== Step 3: 合并并缓存 ======
    # [AI-2026-09-02] 首屏卡顿排查已收口（Plan C），埋点降 DEBUG：INFO 不再刷屏，排查时调级别即可复现
    logger.debug(
        "[INDEX-PROFILE] syms=%d db_backup=%dms api_fetch=%dms total=%dms",
        len(symbols),
        int((_t_db_end - _t_db_start) * 1000),
        int((_t_api_end - _t_api_start) * 1000),
        int((_t_api_end - _t_db_start) * 1000),
    )
    res = {**db_results, **api_results}
    if res:
        _prefetch_cache = res
        _prefetch_cache_time = time.time()
    elif _prefetch_cache:
        return _prefetch_cache

    return res


def _fetch_realtime_indices(symbols: List[str], now) -> Dict[str, Dict[str, float]]:
    """
    [V10.14] 从腾讯→新浪→东财 三级瀑布获取实时指数行情
    仅用于还在交易时段的指数（收盘后的指数已在 prefetch_index_changes 中走DB备用源）
    """
    if not symbols:
        return {}

    # [V10.14] 统一使用模块级 _INDEX_CODE_MAP，不再重复定义
    US_ETF_KEYWORDS = {'XOP', 'GLD', 'USO', 'SPY', 'QQQ', 'XBI', 'XLY', 'SOXX',
                       'ARKK', 'ARKG', 'EEM', 'VWO', 'INDA', 'EWJ', 'KWEB', 'RSPH',
                       'LQD', 'HYG', 'TLT', 'IEF', 'SHY', 'AGG', 'BND'}

    # [AI-2026-08-05] 删除 _HK_INDEX_ALIAS_MAP 别名兜底（违反"不兜底"铁律）
    # 原逻辑把 HSMI/HSSI/HSCCI/HSCI/HSSCNE 映射到 HSCEI/HSI 取实时数据 → 指数价/涨跌幅完全错误
    # 实测新浪 rt_hk{sym} 直接支持所有港股指数（HSMI/HSSI/HSCCI/HSCI/HSSCNE 全部返回真实数据），无需映射

    # [V10.19] CSI代码(930xxx/931xxx等)不应走腾讯sh/sz查询，应直接走东财
    def _is_csi_index_code(code: str) -> bool:
        """判断是否为中证指数代码（如930914, 931234等）"""
        return code.isdigit() and len(code) == 6 and (code.startswith('930') or code.startswith('931') or code.startswith('932'))

    import requests
    import time  # [埋点A] 性能分段诊断
    headers_tencent = {'Referer': 'https://finance.qq.com/', 'User-Agent': 'Mozilla/5.0'}
    headers_sina = {'Referer': 'https://finance.sina.com.cn/', 'Accept': 'text/event-stream'}
    
    tencent_requests = set()
    sina_requests = set()
    tc_to_syms = {}
    sina_to_syms = {}
    
    for sym in symbols:
        if not sym or sym == '-': continue
        clean_sym = sym.strip().upper()

        if any(etf in clean_sym for etf in US_ETF_KEYWORDS):
            continue

        if clean_sym in _INDEX_CODE_MAP:
            mapped = _INDEX_CODE_MAP[clean_sym]
            if mapped is None:
                continue
            clean_sym = mapped

        if clean_sym.endswith('.CSI'): clean_sym = clean_sym[:-4]
        if clean_sym.startswith('SZ') or clean_sym.startswith('SH'): clean_sym = clean_sym[2:]
        if clean_sym in _INDEX_CODE_MAP:
            clean_sym = _INDEX_CODE_MAP[clean_sym]
        
        tc_req = ""
        sina_req = ""
        ret_code = ""
        
        # [V10.19] CSI代码(如930914)跳过腾讯/新浪，直接走东财
        if _is_csi_index_code(clean_sym):
            # CSI代码腾讯sh/sz查询返回无意义数据(如sh930914→v_pv_none_match)
            # 跳过腾讯/新浪，让东财作为备用源处理
            continue
        elif clean_sym.isdigit() and len(clean_sym) == 6:
            if clean_sym.startswith('399') or clean_sym.startswith('159') or clean_sym.startswith('3999'):
                tc_req = f"sz{clean_sym}"
                sina_req = f"s_sz{clean_sym}"
            else:
                tc_req = f"sh{clean_sym}"
                sina_req = f"s_sh{clean_sym}"
            ret_code = clean_sym
        # [V10.19] 港股指数→精确匹配，并在res中同时写入原始sym和别名对应关系
        elif clean_sym == 'HSTECH':
            tc_req, sina_req, ret_code = "hkHSTECH", "rt_hkHSTECH", "HSTECH"
        elif clean_sym == 'HSCEI':
            tc_req, sina_req, ret_code = "hkHSCEI", "rt_hkHSCEI", "HSCEI"
        elif clean_sym == 'HSI':
            tc_req, sina_req, ret_code = "hkHSI", "rt_hkHSI", "HSI"
        elif clean_sym in ('HSMI', 'HSSI', 'HSCCI', 'HSCI', 'HSSCNE'):
            # [AI-2026-08-05] 新浪 rt_hk{sym} 直接支持这些港股指数（删除原 _HK_INDEX_ALIAS_MAP 别名兜底，符合"不兜底"铁律）
            # 实测：新浪 rt_hkHSMI/rt_hkHSSI/rt_hkHSCCI/rt_hkHSCI/rt_hkHSSCNE 全部返回真实实时数据
            # 腾讯 qt.gtimg 仅支持 HSCCI/HSCI，不支持 HSMI/HSSI/HSSCNE（返回 v_pv_none_match）
            if clean_sym in ('HSCCI', 'HSCI'):
                tc_req = f"hk{clean_sym}"
            sina_req = f"rt_hk{clean_sym}"
            ret_code = clean_sym
        elif clean_sym.startswith('.') and len(clean_sym) <= 10:
            # [V10.13] 美股指数（.INX, .NDX, .SP500-45 等）走新浪获取
            sina_req = f"s_sh{clean_sym}"
            ret_code = clean_sym
        else:
            continue
            
        if tc_req:
            tencent_requests.add(tc_req)
        tc_to_syms.setdefault(ret_code, []).append(sym)
        sina_to_syms.setdefault(ret_code, []).append(sym)
        # [AI-2026-07-20] 全球指数（sina_req != ret_code）额外注册 sina_req 键
        # 新浪响应变量名（如 int_nikkei）经解析后提取的是 sina_req，不是 ret_code
        # 例如 N225: ret_code="N225", sina_req="int_nikkei", 新浪返回 hq_str_int_nikkei
        if sina_req and sina_req != ret_code:
            sina_to_syms.setdefault(sina_req, []).append(sym)

    res = {}

    # [AI-2026-09-02] 东哥重新拍板：指数抓取改腾讯优先（qt.gtimg 实测稳定 94~250ms，
    # 新浪批量走 3s 节流窗口 p50=3s、38% 超 5s），新浪降级为备用源，仅补腾讯未拿到的指数。
    # （推翻 2026-08-04 "新浪优先"口径，与 data_source_config 表 realtime_market 优先级一致）
    # 1. 优先从腾讯获取
    _t_tc_start = time.perf_counter()  # [埋点A]
    if tencent_requests:
        url_tc = f"http://qt.gtimg.cn/q={','.join(tencent_requests)}"
        try:
            r_tc = requests.get(url_tc, headers=headers_tencent, timeout=2.0)
            if r_tc.status_code == 200:
                for line in r_tc.text.split(';'):
                    if 'v_' not in line or '=' not in line: continue
                    data_str = line.split('=')[1].strip(' "')
                    tc_parts = data_str.split('~')
                    if len(tc_parts) >= 33:
                        code = tc_parts[2]
                        if code in tc_to_syms:
                            for original_sym in tc_to_syms[code]:
                                if original_sym not in res:
                                    res[original_sym] = {"price": float(tc_parts[3]), "pct": float(tc_parts[32])}
        except Exception as e:
            logger.warning(f"预取腾讯指数异常: {e}")
    _t_tc_end = time.perf_counter()  # [埋点A]

    # 2. 新浪备用源补充（仅请求腾讯未拿到的；经 sina_cache 3s 节流批量合并）
    missing_sina_reqs = set()
    for ret_code, syms in sina_to_syms.items():
        if any(s not in res for s in syms):
            if ret_code.isdigit():
                if ret_code.startswith('399') or ret_code.startswith('159') or ret_code.startswith('3999'):
                    missing_sina_reqs.add(f"s_sz{ret_code}")
                else:
                    missing_sina_reqs.add(f"s_sh{ret_code}")
            else:
                missing_sina_reqs.add(f"rt_hk{ret_code}")

    _t_sina_start = time.perf_counter()  # [埋点A]
    if missing_sina_reqs:
        try:
            # [Plan C] 合并批量新浪：同一节流窗口内多次调用 coalesce 为一次批量 GET
            from arbcore.utils.sina_cache import get_sina_quotes
            _sina_raw_map = get_sina_quotes(list(missing_sina_reqs))
            for req in missing_sina_reqs:
                raw = _sina_raw_map.get(req)
                if not raw:
                    continue
                line = f"var hq_str_{req}=\"{raw}\""
                var_name = line.split('=')[0].strip()
                parts = line.split('"')[1].split(',')
                if var_name.startswith('var hq_str_s_sh') or var_name.startswith('var hq_str_s_sz'):
                    code = var_name[-6:]
                    if len(parts) >= 4 and float(parts[3]) != 0.0:
                        if code in sina_to_syms:
                            for original_sym in sina_to_syms[code]:
                                if original_sym not in res:
                                    res[original_sym] = {"price": float(parts[1]), "pct": float(parts[3])}
                elif var_name.startswith('var hq_str_rt_hk'):
                    code = var_name.split('rt_hk')[1]
                    if len(parts) >= 9:
                        if code in sina_to_syms:
                            for original_sym in sina_to_syms[code]:
                                if original_sym not in res:
                                    res[original_sym] = {"price": float(parts[6]), "pct": float(parts[8])}
                elif var_name.startswith('var hq_str_s_sh.'):
                    # [V10.13] 美股指数新浪格式: var hq_str_s_sh.INX="..."
                    # 新浪美股指数返回格式: 名称,当前点位,涨跌额,涨跌幅%,最高,最低,昨收,...
                    code = var_name.replace('var hq_str_s_sh.', '')
                    if len(parts) >= 4 and float(parts[3]) != 0.0:
                        if code in sina_to_syms:
                            for original_sym in sina_to_syms[code]:
                                if original_sym not in res:
                                    res[original_sym] = {"price": float(parts[1]), "pct": float(parts[3])}
                                    logger.debug(f"[INDEX-SINA-US] 备用源获取指数 {original_sym} 价格: {parts[1]} 涨跌幅: {parts[3]}%")
                elif var_name.startswith('var hq_str_int_'):
                    # [AI-2026-07-09] 新浪全球指数格式（日经225等）: var hq_str_int_nikkei="名称,价格,涨跌,涨跌幅%,日期,..."
                    code = var_name.replace('var hq_str_', '')
                    if code in sina_to_syms:
                        for original_sym in sina_to_syms[code]:
                            if original_sym not in res:
                                if len(parts) >= 4:
                                    res[original_sym] = {"price": float(parts[1]), "pct": float(parts[3])}
                                    logger.debug(f"[INDEX-SINA-GLOBAL] 备用源获取指数 {original_sym} 价格: {parts[1]} 涨跌幅: {parts[3]}%")
        except Exception as e:
            logger.warning(f"预取新浪指数异常: {e}")
    _t_sina_end = time.perf_counter()  # [埋点A]

    # [V10.12] 3. 东财API备用源：港股/CSI非标指数（腾讯/新浪不识别的）
    # 东财 secid 映射规则：
    #   HSSI, HSMI, HSFML25, HSSCBBAI → 124.{code}
    #   HSCEI → 100.{code}
    #   CSI前缀 → 2.{code[3:]}
    #   其余港股(HSI, HSCI, HSCCI, HSSCNE等) → 116.{code}
    EM_SECID_MAP = {
        'HSSI': '124.HSSI', 'HSMI': '124.HSMI', 'HSSFML25': '124.HSSFML25',
        'HSSCBBAI': '124.HSSCBBAI', 'HSCEI': '100.HSCEI',
    }
    EM_HK_KEYWORDS = {'HSI', 'HSCI', 'HSCCI', 'HSSCNE', 'HSTECH'}

    em_requests = {}  # original_sym -> secid
    for sym in symbols:
        if not sym or sym == '-': continue
        clean_sym = sym.strip().upper()
        if any(etf in clean_sym for etf in US_ETF_KEYWORDS):
            continue
        if sym in res:
            continue  # 已有数据，跳过
        # 已在腾讯/新浪获取成功的 ret_code 也跳过
        # 判断是否需要东财备用源
        secid = None
        if clean_sym in EM_SECID_MAP:
            secid = EM_SECID_MAP[clean_sym]
        elif clean_sym[:3] == 'CSI':
            secid = f"2.{clean_sym[3:]}"
        elif clean_sym.startswith('H') and any(kw in clean_sym for kw in EM_HK_KEYWORDS):
            secid = f"116.{clean_sym}"
        elif clean_sym.endswith('.CSI'):
            # 930914.CSI → 2.930914
            code_part = clean_sym[:-4]
            if code_part.isdigit():
                secid = f"2.{code_part}"
        if secid:
            em_requests[sym] = secid

    _t_em_start = time.perf_counter()  # [埋点A]
    if em_requests:
        headers_em = {
            'Referer': 'https://quote.eastmoney.com/',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        }
        for original_sym, secid in em_requests.items():
            try:
                url_em = f"https://push2.eastmoney.com/api/qt/stock/get"
                params_em = {
                    'secid': secid,
                    'fields': 'f43,f58,f170',
                    'ut': 'fa5fd1943c7b386f172d6893dbfba10b',
                    'fltt': '1',
                }
                r_em = requests.get(url_em, params=params_em, headers=headers_em, timeout=3.0)
                data_em = r_em.json()
                if data_em.get('rc') == 0 and data_em.get('data'):
                    d = data_em['data']
                    price = d.get('f43', 0)
                    pct = d.get('f170', 0)
                    name = d.get('f58', '')
                    # 东财 f43/f170 已经是实际值（fltt=1时），无需除以100
                    if price and price > 0:
                        res[original_sym] = {"price": float(price), "pct": float(pct)}
                        logger.info(f"[INDEX-EASTMONEY] 获取指数 {original_sym}({secid}) 价格: {price} 涨跌幅: {pct}%")
            except Exception as e:
                logger.debug(f"东财获取 {original_sym}({secid}) 失败: {e}")
    _t_em_end = time.perf_counter()  # [埋点A]

    # 4. 增加未获取到的指数 Debug 记录（跳过美股ETF和已映射的非标代码）
    # [V10.13] 美股相关符号（含 S&P 系列、美股指数代理 .INX/.NDX 等）全部跳过，不报 DEBUG
    US_RELATED_SYMBOLS = {'.INX', '.NDX', '.SPHCMSHP', '.SPACEVCP', 'VNQ', 'H11136'}
    for sym in symbols:
        if not sym or sym == '-': continue
        clean_sym_check = sym.strip().upper()
        if any(etf in clean_sym_check for etf in US_ETF_KEYWORDS):
            continue  # 美股ETF不报错，它们走IB/Futu
        if clean_sym_check in US_RELATED_SYMBOLS:
            continue  # 美股相关符号不报错
        if clean_sym_check in _INDEX_CODE_MAP:
            continue  # 已映射的代码不报错
        if sym not in res:
            logger.debug(f"[INDEX-DEBUG] 指数行情完全缺失: {sym} (未匹配到腾讯/新浪数据)")

    logger.debug(
        "[INDEX-API-PROFILE] sina=%dms tencent=%dms eastmoney=%dms",
        int((_t_sina_end - _t_sina_start) * 1000),
        int((_t_tc_end - _t_tc_start) * 1000),
        int((_t_em_end - _t_em_start) * 1000),
    )
    return res

