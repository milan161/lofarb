import logging
import re
import socket as _socket
import threading
import requests
from typing import Dict, Any, Optional, List, Set
from requests.adapters import HTTPAdapter as _HTTPAdapter
from arbcore.utils.sina_throttle import throttle_sina_request as _throttle_sina_request
from arbcore.config.source_routing import get_symbol_source
from services.fund.yaml_registry import _trade_etf_of, _YAML_VALUATION_PORTFOLIO

logger = logging.getLogger('services.fund_service')

class _SinaForceIPv4Adapter(_HTTPAdapter):
    def send(self, request, **kwargs):
        _orig = _socket.getaddrinfo
        def _ipv4_only(*a, **kw):
            return [r for r in _orig(*a, **kw) if r[0] == _socket.AF_INET]
        _socket.getaddrinfo = _ipv4_only
        try:
            return super().send(request, **kwargs)
        finally:
            _socket.getaddrinfo = _orig

_sina_session = requests.Session()
_sina_session.mount("http://", _SinaForceIPv4Adapter())
_sina_session.mount("https://", _SinaForceIPv4Adapter())
# [B1+B3] 强制不走系统/环境代理，直连 hq.sinajs.cn（与原有 requests.get(proxies={...:None}) 行为一致）
_sina_session.proxies.update({"http": None, "https": None})


def _sanitize_json_floats(obj):
    """[AI-2026-08-17] 递归把 NaN/Inf 洗成 None，避免 FastAPI 序列化
    'Out of range float values are not JSON compliant' 崩溃（如 164906 的 KWEB
    netvalue 缺失导致 components[].base_price=NaN）。洗成 None = 前端显 '--'，
    符合 SUPREME 铁律「缺失显 --，绝不兜底」——仅做 JSON 安全清洗，不填默认值。"""
    if isinstance(obj, float):
        if obj != obj or obj in (float('inf'), float('-inf')):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _sanitize_json_floats(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_floats(v) for v in obj]
    return obj


def _scalar_level(v):
    """[AI-2026-08-17] A股实时源(tdx/sina/guojin/galaxy/tencent)的 bid/ask 为5档list，
    IB/FUTU 分支为标量买一/卖一。估值路径只取买一/卖一标量（list[0]），
    不改动 market_data_service.get_realtime_quote 的出口语义（五档盘口接口依赖5档list）。
    list 首档为 None/空 → 返回 0（无盘口，由调用方走 price 分支或显'等待数据'）。"""
    if isinstance(v, (list, tuple)) and v:
        return float(v[0]) if v[0] is not None else 0
    return v


# [AI-2026-10-07] 持仓标的中文名（实时估值页「标的」列代码+中文展示）。
# 腾讯 qt.gtimg.cn 一次批量抓全部持仓名称（GBK），失败/无匹配 → 名称缺失，
# 前端只显示代码（纯展示增强，绝不影响估值路径）。名称基本不变 → 模块级缓存。
_HOLDING_NAME_CACHE: Dict[str, str] = {}
_HOLDING_NAME_LOCK = threading.Lock()


def _tencent_symbol_code(sym: str) -> Optional[str]:
    """持仓 symbol → 腾讯 qt.gtimg 行情代码；无法映射（期货/境外指数等）返回 None。"""
    s = (sym or '').strip().upper().lstrip('^')
    for suf in ('-EU', '-JP', '-HK'):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    if re.match(r'^\d{5}$', s):            # 港股 5 位
        return 'hk' + s
    if re.match(r'^\d{6}$', s):            # A股 6 位：沪 60/68/51/56/58，其余深
        return ('sh' if s[:2] in ('60', '68', '51', '56', '58') else 'sz') + s
    if len(s) > 2 and s[:2] in ('SH', 'SZ') and s[2:].isdigit():
        return s[:2].lower() + s[2:]
    if re.match(r'^[A-Z.]{1,6}$', s):      # 美股 ticker
        return 'us' + s
    return None


def _fetch_holding_names(symbols) -> Dict[str, str]:
    """批量抓持仓标的中文名，返回 {原symbol: 中文名}。单次 HTTP，失败静默返回 {}。"""
    todo = {}
    for raw in symbols:
        if not raw or raw in _HOLDING_NAME_CACHE:
            continue
        tc = _tencent_symbol_code(raw)
        if tc:
            todo[tc] = raw
    if not todo:
        return {}
    try:
        r = requests.get(
            'http://qt.gtimg.cn/q=' + ','.join(todo.keys()),
            timeout=3,
            headers={'User-Agent': 'Mozilla/5.0'},
        )
        r.raise_for_status()
        text = r.content.decode('gbk', errors='replace')
        got = {}
        for line in text.split(';'):
            line = line.strip()
            if '~' not in line:
                continue
            fields = line.split('~')
            # 各市场名称字段位不同（A股[1]/美股[1]/港股[1]前后差异），
            # 统一取第一个含非 ASCII 的字段即中文名
            name = next((f for f in fields if f and any(ord(c) > 127 for c in f)), '')
            if not name:
                continue
            m = re.match(r'v_([A-Za-z0-9]+)=', line)
            if not m:
                continue
            tc = m.group(1)
            # 腾讯回显代码大小写不定，用原始映射表反查
            raw_sym = None
            for k, v in todo.items():
                if k.upper() == tc.upper():
                    raw_sym = v
                    break
            if raw_sym and name:
                got[raw_sym] = name
        with _HOLDING_NAME_LOCK:
            _HOLDING_NAME_CACHE.update(got)
        return got
    except Exception as e:
        logger.debug(f"[HoldingNames] 腾讯批量抓持仓名称失败: {e}")
        return {}


# [2026-12-06 东哥拍板] 实时估值空白必须能自解释。
#   背景：东哥看到主看板一片 '-' 时，无法区分「程序坏了」「境外假期」「A股休市」三种情况，
#   每次长假都要来问一次。故为每只基金输出 rt_status 枚举 + 中文短说明，前端据此显示标记。
#   口径（只描述**为什么没有值**，不改变任何取数/计算逻辑）：
#     ok            = 有 rt_val（正常）
#     a_closed      = A股非交易日（周末/法定节假日）→ 全局门禁，52 只同时空
#     target_closed = A股开市但篮子里有交易所休市（美股/日股/港股假日）→ 只影响相关基金
#     no_quote      = A股与标的都开市却取不到报价 → ⚠️ 这才可能是数据源/程序问题
#     futu_off      = 依赖 FUTU 但本地未连（沿用 rt_unavailable='FUTU'）
#   判定顺序不能反：先 a_closed（全局），再 target_closed（按篮子交易所），最后才 futu_off / no_quote。
#   宁可把原因说得宽松（"标的休市"），也不要误报"故障"——误报会让东哥白排查一次。
#   🔴 必须用 is_a_share_trading_day()（与门禁同源），不能用本函数的 trading_day 变量：
#      后者判据是「exchange_rate 最新行有无中间价」，周末最新行永远是上周五 ⇒ 恒 True，
#      会把「A股休市」误标成「美股休市」（12-06 实测 40 只全错）。
#   🔴 futu_off 必须排在 target_closed 之后：否则周末 7 只依赖 FUTU 的基金会报「未连接富途」，
#      而真实原因是休市（12-06 实测误报 7 只）。
_EX_LABEL = {'NYSE': '美股', 'NASDAQ': '美股', 'XHKG': '港股', 'JPX': '日股',
             'A_SHARE': 'A股', 'XSWX': '欧股'}
# 新浪合成指数（znb_*）不在 symbol_to_exchange 的映射里，会被当成"无法识别→按开市处理"，
# 导致周末/欧洲假日被误判为 no_quote（12-06 实测 159561/513030/513080 三只）。
_ZNB_EX = {
    'znb_dax': 'XSWX', 'znb_cac': 'XSWX', 'znb_sx5e': 'XSWX', 'znb_ftse': 'XSWX',
    'znb_topix': 'JPX', 'znb_nky': 'JPX', 'znb_hsi': 'XHKG',
    'znb_spx': 'NYSE', 'znb_ndx': 'NASDAQ', 'znb_dji': 'NYSE',
}


def _symbol_base(symbol) -> str:
    """把 woody 虚拟符号归一到原型：^USO-EU → USO（虚拟符号只是原型在异地交易所的份额，
    不独立决定所属交易所，见 MEMORY.md 11-26 条）。仅供缺价原因判定，不改取价路径。"""
    s = str(symbol or '').strip().lstrip('^')
    for suffix in ('-EU', '-JP', '-HK'):
        if s.endswith(suffix):
            return s[:-len(suffix)]
    return s


def holiday_closed_exchanges(symbols, today=None) -> list:
    """[2026-12-25 东哥拍板] 交易所假日门禁：返回该基金估值依赖标的中今日休市的交易所标签。

    背景：圣诞等境外法定假日全天休市时，富途 OpenD 仍返回昨收静态盘口且 is_stale=False，
    会绕过篮子逐成分门禁（trade_etf 备用源 / 欧系期货分支无假日判据），用昨收价冒充实时估值。
    本函数独立于 has_rt_val，供主看板聚合层在出值后统一门禁；A股自身开市不参与判定。
    日历异常时返回空列表（fail-open，不因门禁误杀正常盘中估值）。
    """
    import datetime as _dt
    d = today or _dt.date.today()
    try:
        from arbcore.utils import market_calendar as _cal
    except Exception:
        return []
    closed = []
    for s in (symbols or []):
        if not s or str(s).strip() in ('', '-'):
            continue
        try:
            base = _symbol_base(s)
            ex = _ZNB_EX.get(base.lower()) or _cal.symbol_to_exchange(base)
        except Exception:
            continue
        if not ex or ex == 'A_SHARE':
            continue
        try:
            is_open = _cal.is_trading_day(ex, d)
        except Exception:
            continue
        if not is_open:
            lab = _EX_LABEL.get(ex, ex)
            if lab not in closed:
                closed.append(lab)
    return closed


def _rt_blank_reason(symbols, has_rt_val: bool, futu_off: bool = False):
    """返回 (status, text)：解释「实时估值为什么是空白」。见上方口径注释。

    [2026-12-06] 拆掉 A 股日期级总闸后，这里必须区分两种情况：
      · A 股休市 **且标的也休市** → a_closed（周末/长假，整块冻结，正常）
      · A 股休市 **但标的有盘**  → no_quote（该有值却没有，是真问题，别再拿"A股休市"糊过去）
    """
    if has_rt_val:
        return ('ok', '')
    try:
        from arbcore.utils import is_a_share_trading_day as _a_td
        from arbcore.utils.market_calendar import is_trading_day as _mkt_td, symbol_to_exchange
        a_closed = not _a_td()
    except Exception:
        return ('unknown', '日历不可用')

    syms = [s for s in (symbols or []) if s and str(s).strip() not in ('', '-')]
    if not syms:
        return ('futu_off', '未连接富途') if futu_off else ('no_quote', '篮子为空')

    import datetime as _dt
    today = _dt.date.today()
    # 🔴 [2026-12-14 东哥拍板] 已删除"美股常规时段之外=休市"判据：美股现为
    #   5×23h + EARLY 全时段连续交易，不存在非交易时段，所有美股 ETF 任何时刻都有价。
    #   曾用 _us_regular_session_now() 把交易时段误标「休」（十几只 QDII 中招），已废。
    #   现在美股缺价一律是取价链路问题（源无报价/残档），不再有 target_closed（美股）。
    closed_labels, open_cnt = [], 0
    for s in syms:
        try:
            _base = _symbol_base(s)
            ex = _ZNB_EX.get(_base.lower()) or symbol_to_exchange(_base)
        except Exception:
            ex = None
        if not ex:
            continue
        try:
            if _mkt_td(ex, today):
                open_cnt += 1
            else:
                lab = _EX_LABEL.get(ex, ex)
                if lab not in closed_labels:
                    closed_labels.append(lab)
        except Exception:
            open_cnt += 1

    if a_closed and not open_cnt:
        return ('a_closed', 'A股休市')
    if a_closed and open_cnt:
        return ('no_quote', '源无报价')
    if closed_labels and not open_cnt:
        return ('target_closed', '/'.join(closed_labels) + '休市')
    if futu_off:
        return ('futu_off', '未连接富途')
    if open_cnt:
        return ('no_quote', '源无报价')
    return ('unknown', '标的未分类')


# [AI-2026-08-17] 判断某基金实时估值是否依赖 FUTU 行情源：其估值依赖的全部 symbol
#   （篮子权重 fund_basket_weights + YAML trade_etf + related_index + valuation_portfolio）中，
#   任一在 source_routing 里被路由到 'FUTU'（即非 IB 核心标的）。
# 用于 rt_val 为空时区分「源未连(未连接富途)」与「盘后无行情/正常缺失」，前端据此显示「未连接富途」提示。
def _fund_requires_futu(code: str, basket_symbols_by_fund: Dict[str, set], fund: dict = None) -> bool:
    syms: set = set(basket_symbols_by_fund.get(code, set()))
    if fund is not None:
        # [AI-2026-08-17] 补齐非 fund_basket_weights 路径的依赖 symbol
        #   （161126→RSPH、159561→DAX 等走 trade_etf；501300 等走 valuation_portfolio）
        te = _trade_etf_of(code)  # [2026-11-26] DB 权威，YAML 兜底
        if te:
            syms.add(te)
        ri_raw = fund.get('related_index', '') if hasattr(fund, 'get') else ''
        ri = _normalize_empty_symbol(ri_raw)
        if ri:
            syms.add(ri)
        vp = _YAML_VALUATION_PORTFOLIO.get(code)
        if vp:
            for item in vp:
                if not isinstance(item, dict):
                    continue
                s = item.get('symbol') or item.get('underlying_symbol')
                if s:
                    syms.add(s)
    if not syms:
        return False
    try:
        from arbcore.config.source_routing import get_symbol_source
    except Exception:
        return False
    for raw in syms:
        base = str(raw).replace('^', '')
        for suf in ('-EU', '-JP', '-HK'):
            if base.endswith(suf):
                base = base[:-len(suf)]
                break
        try:
            if get_symbol_source(base) == 'FUTU':
                return True
        except Exception:
            continue  # 未在 YAML 声明的 symbol 不计入 FUTU 依赖
    return False


def _normalize_empty_symbol(val) -> str:
    """DB/配置中常用 '-' / None / 空串 表示"无值"，归一为空串，避免哨兵值被当真实 symbol 路由。
    [2026-07-29] 含中文/全角等非 ASCII 字符的（如 related_index 的 '中小100'/'中证500'）也不是可路由
    symbol，同样归一为空 —— 这类国内指数 LOF 本就走指数路径，不应被当成 trade_etf 去路由。"""
    if val is None:
        return ''
    s = str(val).strip()
    if not s or s == '-':
        return ''
    if any(ord(ch) > 127 for ch in s):  # 含中文等非 ASCII → 不是可路由 symbol
        return ''
    return s

