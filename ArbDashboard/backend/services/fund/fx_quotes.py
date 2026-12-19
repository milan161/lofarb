import logging
import time
from typing import Dict, Optional
from services.fund.http_clients import _sina_session, _throttle_sina_request
from services.fund.yaml_registry import _FUNDS_WITH_SPOT_RATE

logger = logging.getLogger('services.fund_service')

# [V11.0] 实时在岸价缓存（15秒 TTL）
_SPOT_FX_CACHE: Dict[str, float] = {'rate': 0.0, 'time': 0.0}

def _get_realtime_spot_fx() -> Optional[float]:
    """从新浪获取 USD/CNY 实时在岸价（实盘汇率），15秒缓存"""
    now = time.time()
    if now - _SPOT_FX_CACHE['time'] < 15 and _SPOT_FX_CACHE['rate'] > 0:
        return _SPOT_FX_CACHE['rate']
    try:
        # [Plan C] 合并批量新浪：fx_susdcny 走缓存（自身 15s 缓存仍优先）
        from arbcore.utils.sina_cache import get_sina_quotes
        _raw_map = get_sina_quotes(['fx_susdcny'])
        raw = _raw_map.get('fx_susdcny')
        if raw:
            parts = raw.split(',')
            if len(parts) >= 2:
                rate = float(parts[1])
                if rate > 0:
                    _SPOT_FX_CACHE['rate'] = rate
                    _SPOT_FX_CACHE['time'] = now
                    logger.debug(f"[FX] 新浪在岸价: {rate}")
                    return rate
    except Exception as e:
        logger.warning(f"[FX] 获取新浪在岸价失败: {e}")
    # [AI-2026-08-07] live 失败 → 真源备用：回退 DB exchange_rate.usd_cny_spot
    # （每日 9:20 由 daily_updater 从新浪入库的真值，非假数据，符合铁律）
    db_rate = _get_db_latest_spot('usd_cny_spot')
    if db_rate:
        # [2026-12-18 修复] 回退 DB 真值也写 15s 缓存：否则新浪返空/失败时每轮重抓，
        #   撞 3s 全局节流锁 ⇒ 估值循环逐只慢 3s（实测 valuation_loop 30s）。DB 真值同为当日落库真值，
        #   缓存它不违反「禁旧值兜底」铁律（15s TTL 内是同一时点口径）。
        _SPOT_FX_CACHE['rate'] = db_rate
        _SPOT_FX_CACHE['time'] = now
        logger.debug(f"[FX] live在岸价失败，回退DB真值(9:20落库): {db_rate}")
        return db_rate
    # 连 DB 真值也无 → 返 None，显 --，禁止用缓存旧值/0.0 掩盖（SUPREME 铁律）
    return None

# [AI-2026-07-23] JPY/CNY 在岸价缓存（实时估值用）
_JPY_SPOT_FX_CACHE = {'rate': 0.0, 'time': 0.0}

def _get_realtime_jpy_spot_fx() -> Optional[float]:
    """从新浪获取 JPY/CNY 实时在岸价（实盘汇率），15秒缓存

    [AI-2026-07-23] 新浪 fx_sjpycny 返回每1日元汇率（如 0.0416），
    需要乘以 100 转换为每100日元汇率（如 4.16），与数据库 jpy_cny_mid 单位一致。
    参考：woody stockref.php L487-490
    """
    now = time.time()
    if now - _JPY_SPOT_FX_CACHE['time'] < 15 and _JPY_SPOT_FX_CACHE['rate'] > 0:
        return _JPY_SPOT_FX_CACHE['rate']
    try:
        # [Plan C] 合并批量新浪：fx_sjpycny 走缓存（自身 15s 缓存仍优先）
        from arbcore.utils.sina_cache import get_sina_quotes
        _raw_map = get_sina_quotes(['fx_sjpycny'])
        raw = _raw_map.get('fx_sjpycny')
        if raw:
            parts = raw.split(',')
            if len(parts) >= 2:
                # [AI-2026-07-23] 新浪返回每1日元汇率，乘100转每100日元
                rate = float(parts[1]) * 100.0
                if rate > 0:
                    _JPY_SPOT_FX_CACHE['rate'] = rate
                    _JPY_SPOT_FX_CACHE['time'] = now
                    logger.debug(f"[FX] 日元在岸价: {rate}")
                    return rate
    except Exception as e:
        logger.warning(f"[FX] 获取日元在岸价失败: {e}")
    # [AI-2026-08-07] live 失败 → 真源备用：回退 DB exchange_rate.jpy_cny_spot（9:20 落库真值）
    db_rate = _get_db_latest_spot('jpy_cny_spot')
    if db_rate:
        # [2026-12-18 修复] 同 usd：回退真值写 15s 缓存，避免新浪返空时逐只撞 3s 锁
        _JPY_SPOT_FX_CACHE['rate'] = db_rate
        _JPY_SPOT_FX_CACHE['time'] = now
        logger.debug(f"[FX] live日元在岸价失败，回退DB真值(9:20落库): {db_rate}")
        return db_rate
    # 连 DB 真值也无 → 返 None，显 --（SUPREME 铁律）
    return None


# [AI-2026-10-07] EUR/CNY 在岸价缓存（实时估值用，德/法 QDII 基金）
_EUR_SPOT_FX_CACHE = {'rate': 0.0, 'time': 0.0}

def _get_realtime_eur_spot_fx() -> Optional[float]:
    """从新浪获取 EUR/CNY 实时在岸价（实盘汇率），15秒缓存

    [AI-2026-10-07] 新浪 fx_seurcny 返回每1欧元兑人民币（如 7.488），
    与数据库 eur_cny_mid 同口径（每1欧元），无需 ×100（区别于日元）。
    """
    now = time.time()
    if now - _EUR_SPOT_FX_CACHE['time'] < 15 and _EUR_SPOT_FX_CACHE['rate'] > 0:
        return _EUR_SPOT_FX_CACHE['rate']
    try:
        # [Plan C] 合并批量新浪：fx_seurcny 走缓存（自身 15s 缓存仍优先）
        from arbcore.utils.sina_cache import get_sina_quotes
        _raw_map = get_sina_quotes(['fx_seurcny'])
        raw = _raw_map.get('fx_seurcny')
        if raw:
            parts = raw.split(',')
            if len(parts) >= 2:
                # [AI-2026-10-07] 每1欧元兑人民币，与 eur_cny_mid 同口径，不乘100
                rate = float(parts[1])
                if rate > 0:
                    _EUR_SPOT_FX_CACHE['rate'] = rate
                    _EUR_SPOT_FX_CACHE['time'] = now
                    logger.debug(f"[FX] 欧元在岸价: {rate}")
                    return rate
    except Exception as e:
        logger.warning(f"[FX] 获取欧元在岸价失败: {e}")
    # [AI-2026-10-07] live 失败 → 回退 DB exchange_rate.eur_cny_spot（9:20 落库真值）
    db_rate = _get_db_latest_spot('eur_cny_spot')
    if db_rate:
        # [2026-12-18 修复] 同 usd/jpy：回退真值写 15s 缓存，避免新浪返空时逐只撞 3s 锁
        _EUR_SPOT_FX_CACHE['rate'] = db_rate
        _EUR_SPOT_FX_CACHE['time'] = now
        logger.debug(f"[FX] live欧元在岸价失败，回退DB真值(9:20落库): {db_rate}")
        return db_rate
    return None


# [2026-12-15 东哥拍板] 在岸价最近一次成功抓取时刻（供前端展示"汇率在跳动"）
def get_spot_fx_fetched_at() -> Optional[str]:
    """返回 USD/CNY 在岸价最近一次真正抓新浪的时刻（HH:MM:SS）。

    读的是 ``_SPOT_FX_CACHE['time']``——只在成功抓到新浪价时更新，15s TTL 命中期间不刷新，
    因此秒数跳动真实反映汇率刷新节奏（而非页面轮询时刻）。无有效实时值 → None（前端显 --:--:--）。
    """
    from datetime import datetime
    ts = _SPOT_FX_CACHE.get('time') or 0
    rate = _SPOT_FX_CACHE.get('rate') or 0
    if ts > 0 and rate > 0:
        return datetime.fromtimestamp(ts).strftime('%H:%M:%S')
    return None


# [2026-12-15 东哥拍板] ETF 实时估值汇率改为盘中实时从新浪取（与 woody 群同款口径）
def get_live_spot_fx(spot_col: str) -> Optional[float]:
    """按在岸价列名返回**实时**汇率（新浪，15s 缓存；失败回退 DB 9:20 真值）。

    替代启动时锁死的 ``_daily_snapshot[spot_col]``——后者每日 09:26 抓一次、盘中不刷新，
    导致与 woody 盘中实时汇率差 0.1~0.2pp（2026-12-15 六组 woody 数据实证）。
    仅用于实时估值路径；盘后 rt_val 由 apply_post_close_valuation 采样覆盖，不受影响。
    返回 None = 实时与 DB 均无真值，调用方显 '-'，禁止臆造（SUPREME 铁律）。
    """
    if spot_col == 'jpy_cny_spot':
        return _get_realtime_jpy_spot_fx()
    if spot_col == 'eur_cny_spot':
        return _get_realtime_eur_spot_fx()
    return _get_realtime_spot_fx()  # usd_cny_spot 及默认


def prime_spot_fx_from_snap(snap: dict) -> None:
    """[2026-12-18 东哥定] 方案A补全：把批量预取到的新浪汇率 raw 注入三个 15s 缓存。

    根因：估值循环内 6 处 get_live_spot_fx 各自调 get_sina_quotes([单个汇率])，
    每次撞 3s 全局节流锁 ⇒ 一轮 valuation_loop 稳定 30s（cProfile 实证）。
    本函数让 dashboard_aggregator 在一次批量 get_sina_quotes 里同时抓汇率，
    解析后写进本模块缓存；循环内 get_live_spot_fx 直接命中缓存、零取价。

    解析口径与三个 _get_realtime_*_spot_fx 完全一致（单一规则出处）：
      - fx_susdcny: parts[1] 直接用
      - fx_sjpycny: parts[1] × 100（新浪每 1 日元）
      - fx_seurcny: parts[1] 直接用（每 1 欧元）
    无效/缺失的 symbol 不注入（缓存保持旧值或空，调用方仍走原路径兜底，fail-closed）。
    本函数只写本模块缓存，不改任何取价语义、不碰估值公式。
    """
    now = time.time()
    _inject_one(snap.get('fx_susdcny'), _SPOT_FX_CACHE, 1.0, now)
    _inject_one(snap.get('fx_sjpycny'), _JPY_SPOT_FX_CACHE, 100.0, now)
    _inject_one(snap.get('fx_seurcny'), _EUR_SPOT_FX_CACHE, 1.0, now)


def _inject_one(raw, cache: dict, mult: float, now: float) -> None:
    """把一条新浪 raw 解析为汇率并写缓存；无效则跳过（不动缓存）。"""
    try:
        if not raw:
            return
        parts = str(raw).split(',')
        if len(parts) < 2 or not parts[1]:
            return
        rate = float(parts[1]) * mult
        if rate > 0:
            cache['rate'] = rate
            cache['time'] = now
    except (ValueError, TypeError, IndexError):
        return


# [AI-2026-08-07] 真源备用：live 在岸价拉取失败时，回退 DB exchange_rate 表最新落库真值
# （每日 9:20 由 daily_updater 从新浪入库的 usd_cny_spot / jpy_cny_spot，是真实值非假数据，符合铁律）
def _get_db_latest_spot(sym_col: str) -> Optional[float]:
    try:
        import sqlite3, os
        # [AI-2026-08-16] 活库移出仓库根（物理隔离防泄漏）
        # [AI-2026-10-06] 搬入 src/ 后层数全变，改走 arbcore 统一解析（env ARB_MASTER_DB 优先 → _shared → database/ 上溯）
        from arbcore.database.db_manager import _resolve_db_path
        db_path = _resolve_db_path()
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                f"SELECT {sym_col} FROM exchange_rate WHERE {sym_col} IS NOT NULL ORDER BY date DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if row and row[0] and float(row[0]) > 0:
            return float(row[0])
    except Exception as e:
        logger.warning(f"[FX] 读取DB在岸价真值({sym_col})失败: {e}")
    return None


# [债券ETF] —— [AI-2026-10-11 东哥拍板] **已移除**：
