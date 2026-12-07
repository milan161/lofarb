import logging
import time
import pandas as pd
from typing import Dict, List, Optional
from arbcore.utils import silent_failures

logger = logging.getLogger('services.fund_service')

# [AI-2026-07-23] 期货结算价缓存（30秒 TTL），避免前端轮询刷屏新浪
_FUTURES_CACHE_TTL = 30
_futures_cache = {'data': None, 'time': 0.0}


#   债券/货币 ETF（511880/511990/511360/511520，即「现金管理」）估值**已于 2026-09-18 迁至 ETFarb**
#   （`ETFarb/src/core/bond_etf_valuation.py`）。LOFarb 的「现金管理」分类**已空**（无成员基金）
#   ⇒ 原 `services/bond_etf_valuation.py` 及其全部消费点均为**死代码**，已归档 `_deprecated/`。
#   此处保留一个**空集合**（而非删除变量）—— 使下方所有 `in BOND_ETF_CODES` 守卫恒为 False，
#   即便将来漏删某处也不会 NameError，且回退只需改回 `set(BOND_ETF_META.keys())`。
#   原值 = {511880, 511990, 511360, 511520}
BOND_ETF_CODES = set()

# ============================================================
# [V8.1] 轻量级 Dashboard 缓存（5秒 TTL）
# 解决频繁 TAB 切换时重复拉取全量数据导致页面转圈的问题
# ============================================================
class DashboardCache:
    """FIFO 缓存，key = f"{watchlist_str}:{category}", TTL = 5s"""
    def __init__(self, ttl: float = 5.0):
        self._cache: Dict[str, tuple] = {}  # key -> (timestamp, data)
        self._ttl = ttl

    def get(self, key: str) -> Optional[List[Dict]]:
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if time.monotonic() - ts > self._ttl:
            del self._cache[key]
            return None
        return data

    def set(self, key: str, data: List[Dict]):
        self._cache[key] = (time.monotonic(), data)

    def invalidate(self):
        """强制全部失效（手动刷新时调用）"""
        self._cache.clear()

_dashboard_cache = DashboardCache()
# valuation_meta 缓存（TTL 秒），避免首次冷启动超时
# [2026-11-27 东哥定] 5s → 3s：A 股 Level-1 快照是**每 3 秒一个 tick**，缓存 5s 会让
#   前端/采集器读到「至多 5 秒前」的估值，跨过 1~2 个 tick。改 3s 正好对齐一个 tick 周期。
#   收益：8000 前端与 8001 采集器共用同一份缓存（口径天然一致）+ 数据滞后从 5s 收敛到 3s。
#   代价：缓存命中率下降 ⇒ 计算量约 +60%（单只 0.8~1.6s，6 只并行 1.6s），午休时段改、开盘观察 CPU。
_valuation_meta_cache = DashboardCache(ttl=3.0)

# [V10.1] 日内不变数据 — 启动时加载一次，当天不再查库
_daily_snapshot = {
    'usd_cny_mid': None,
    'usd_cny_spot': None,
    'jpy_cny_mid': None,
    'jpy_cny_spot': None,
    'eur_cny_mid': None,
    'eur_cny_spot': None,
    'loaded': False,
}

def _ensure_daily_snapshot(conn):
    from services.fund.fx_quotes import _get_realtime_spot_fx, _get_realtime_jpy_spot_fx, _get_realtime_eur_spot_fx
    """中间价+在岸价只加载一次（启动时），当天不变"""
    if _daily_snapshot['loaded']:
        return
    try:
        fx_df = pd.read_sql(
            "SELECT usd_cny_mid FROM exchange_rate ORDER BY date DESC LIMIT 1", conn
        )
        # [AI-2026-07-23] 防御 None 与 int 比较崩溃
        if not fx_df.empty and pd.notna(fx_df.iloc[0]['usd_cny_mid']) and fx_df.iloc[0]['usd_cny_mid'] > 0:
            _daily_snapshot['usd_cny_mid'] = fx_df.iloc[0]['usd_cny_mid']
        # [AI-2026-07-23] 加载日元中间价和在岸价（QDII日本基金用）
        try:
            fx_df_all = pd.read_sql("SELECT usd_cny_mid, jpy_cny_mid, eur_cny_mid FROM exchange_rate ORDER BY date DESC LIMIT 1", conn)
            if not fx_df_all.empty and pd.notna(fx_df_all.iloc[0]['jpy_cny_mid']) and fx_df_all.iloc[0]['jpy_cny_mid'] > 0:
                _daily_snapshot['jpy_cny_mid'] = fx_df_all.iloc[0]['jpy_cny_mid']
            # [AI-2026-10-07] 加载欧元中间价（德/法 QDII 基金用）
            if not fx_df_all.empty and pd.notna(fx_df_all.iloc[0]['eur_cny_mid']) and fx_df_all.iloc[0]['eur_cny_mid'] > 0:
                _daily_snapshot['eur_cny_mid'] = fx_df_all.iloc[0]['eur_cny_mid']
        except Exception as e:
            silent_failures.note('services.fund.cache_store._ensure_daily_snapshot', e)
        # [AI-2026-07-23] 加载日元在岸价（实时估值用）
        _daily_snapshot['jpy_cny_spot'] = _get_realtime_jpy_spot_fx()
        # 加载实时在岸价（用于 spot rate 基金）
        _daily_snapshot['usd_cny_spot'] = _get_realtime_spot_fx()
        if _daily_snapshot['usd_cny_spot'] is None or _daily_snapshot['usd_cny_spot'] <= 0:
            # [AI-2026-08-07] 缺失显 --，不回退中间价（SUPREME 铁律：禁止用旧值/其他源掩盖）
            logger.warning("[SNAPSHOT] 在岸价获取失败（非交易时段/网络异常），ETF实时估值将显 --")
        # [AI-2026-10-07] 加载欧元在岸价（德/法 QDII 实时估值用）
        _daily_snapshot['eur_cny_spot'] = _get_realtime_eur_spot_fx()
        if _daily_snapshot['eur_cny_spot'] is None or _daily_snapshot['eur_cny_spot'] <= 0:
            logger.warning("[SNAPSHOT] 欧元在岸价获取失败（非交易时段/网络异常），德/法ETF实时估值将显 --")
        # [AI-2026-08-02] 日元在岸价落库已移至 daily_updater step3（9:20 清晨刷新，确定时点）。
        #   _ensure_daily_snapshot 只负责加载（读），不负责写库（避免 web 进程首次加载时间不固定）。
        _daily_snapshot['loaded'] = True
        logger.info(f"[SNAPSHOT] usd_cny_mid={_daily_snapshot['usd_cny_mid']}, usd_cny_spot={_daily_snapshot['usd_cny_spot']}, jpy_cny_mid={_daily_snapshot['jpy_cny_mid']}, eur_cny_mid={_daily_snapshot['eur_cny_mid']}")
    except Exception as e:
        logger.warning(f"[SNAPSHOT] 加载汇率失败: {e}")

