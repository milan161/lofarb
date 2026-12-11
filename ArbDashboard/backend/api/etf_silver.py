import asyncio
import copy
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from core.container import get_container

logger = logging.getLogger("ArbTest")
router = APIRouter()

# [2026-12-11 删除] 原 GET /api/market/prev-close/{fund_code} -> ledger_service.get_prev_close
#   账本搬到 8001 后 8000 侧零调用；8001 的 trading_router:1630 有同名端点且其前端在用。

# ==============================================================================
# [2026-12-11 东哥定·D] /api/market/realtime 与 /realtime_dual 改「读缓存」
#
# 根因（12-10 / 12-11 实拍，见 207_a 与 200 布局文档）：
#   8001 → 8000 的 lofarb_proxy 每次请求都要建连；8000 单只估值 0.06~1.5s，
#   而主卡 depth 3s、副卡 depth 3s、dual 3s、分母 5s 三路并发全打同一批 code，
#   请求一排队就超过前端 axios 8s / 代理建连 3s ⇒ 502 + 8s timeout ⇒ depth.bid=0
#   ⇒ 曲线整段空白（12-10 断 267 分钟、12-11 断 93 分钟，只有肉眼能发现）。
#
# 做法：只在 API 层加缓存外壳，🔴 不动 services/market_data_service.py（C 类共享内核）、
#   不动取值逻辑、不改返回结构（前端一行不用改）。
#   ① 2s 内直接返回缓存（<5ms）
#   ② 2~5s 返回旧值 + 后台线程异步刷新（stale-while-revalidate），接口永不排队
#   ③ 无缓存 / 超过 5s：同 key 单飞，并发只算一次；最多等 6s，等不到自己算（不无限占用线程池）
# 🔴 fail-safe：超过 MAX_STALE 绝不再返回陈旧值 —— 宁可慢一次，也不给假价喂下单判据。
# 🔴 一键关闭：环境变量 ARB_RT_CACHE=0 即完全退回原行为（排障用）。
# 口径说明：8000 内部本身有 3s 行情池，所以最坏数据年龄 ≈ 3s(池) + 5s(缓存窗) ；
#   若东哥认为交易时段不够新，把 _RT_MAX_STALE_S 调到 0 即等价于「只缓存新鲜期」。
# ==============================================================================
_RT_CACHE_ON = os.environ.get("ARB_RT_CACHE", "1") not in ("0", "false", "False")
_RT_FRESH_S = 2.0        # 新鲜期：这之内直接返回，一次计算都不做
_RT_MAX_STALE_S = 5.0    # 陈旧上限：超过就必须同步重算，绝不返回更旧的值
_RT_WAIT_S = 6.0         # 单飞等待上限：等不到锁就自己算，防止线程池被锁拖死

_rt_cache: dict = {}          # key -> [ts, payload]
_rt_busy: set = set()         # 正在后台刷新的 key
_rt_key_locks: dict = {}      # key -> threading.Lock（单飞）
_rt_guard = threading.Lock()  # 保护上面三个容器


def _rt_key(*parts) -> str:
    return "|".join(str(p).strip().upper() for p in parts if p)


def _rt_payload_ok(p) -> bool:
    """只缓存成功结果；404 的 JSONResponse 与非 dict 一律不缓存（下轮重试）。"""
    return isinstance(p, dict) and p.get("status") == "ok"


def _rt_get(key: str):
    with _rt_guard:
        ent = _rt_cache.get(key)
        if not ent:
            return None
        return ent[0], ent[1]


def _rt_put(key: str, payload) -> None:
    with _rt_guard:
        _rt_cache[key] = [time.time(), payload]
        # 轻量容量控制：key 数超 400 时清掉长期不用的，防内存无限涨
        if len(_rt_cache) > 400:
            now = time.time()
            for k in [k for k, v in _rt_cache.items() if now - v[0] > _RT_MAX_STALE_S * 12]:
                _rt_cache.pop(k, None)


def _rt_key_lock(key: str) -> threading.Lock:
    with _rt_guard:
        lk = _rt_key_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _rt_key_locks[key] = lk
        return lk


def _rt_refresh_async(key: str, compute) -> None:
    """stale 返回时触发一次后台刷新；同 key 已有在刷则跳过（不叠加线程）。"""
    with _rt_guard:
        if key in _rt_busy:
            return
        _rt_busy.add(key)

    def _job():
        try:
            payload = compute()
            if _rt_payload_ok(payload):
                _rt_put(key, payload)
        except Exception as e:  # noqa: BLE001 后台刷新失败只记日志，绝不影响已返回的旧值
            logger.warning(f"[rt-cache] 后台刷新 {key} 失败: {e}")
        finally:
            with _rt_guard:
                _rt_busy.discard(key)

    threading.Thread(target=_job, daemon=True, name=f"rtrefresh-{key}").start()


def _rt_compute_once(key: str, compute):
    """单飞：同 key 并发只算一次，其余等同一结果；等不到锁就自己算（fail-safe）。"""
    lk = _rt_key_lock(key)
    if not lk.acquire(timeout=_RT_WAIT_S):
        return compute()
    try:
        ent = _rt_get(key)
        if ent and time.time() - ent[0] < _RT_FRESH_S:
            return copy.deepcopy(ent[1])
        payload = compute()
        if _rt_payload_ok(payload):
            _rt_put(key, payload)
        return payload
    finally:
        lk.release()


def _rt_cached(key: str, compute):
    if not _RT_CACHE_ON:
        return compute()
    ent = _rt_get(key)
    if ent:
        age = time.time() - ent[0]
        if age < _RT_FRESH_S:
            return copy.deepcopy(ent[1])
        if age < _RT_MAX_STALE_S:
            _rt_refresh_async(key, compute)
            return copy.deepcopy(ent[1])
    return _rt_compute_once(key, compute)


def _compute_realtime(code: str):
    quote = get_container().market_data_service.get_realtime_quote(code)
    if quote:
        return {"status": "ok", "data": quote}
    return JSONResponse(status_code=404, content={"status": "error", "message": "Quote not found"})


@router.get("/api/market/realtime/{code}")
def get_realtime_quote(code: str):
    # [2026-12-11 东哥定·D] 见文件头缓存说明：同 code 2s 内复用、并发单飞，避免 8001 代理 502 断流
    return _rt_cached(_rt_key("rt", code), lambda: _compute_realtime(code))


def _compute_dual(syms):
    return {"status": "ok", "data": {s: get_container().market_data_service.get_dual_quote(s) for s in syms}}


@router.get("/api/market/realtime_dual")
def get_realtime_dual(code: str = None, codes: str = None):
    syms = []
    if codes:
        syms = [s.strip() for s in codes.split(',') if s.strip()]
    elif code:
        syms = [code.strip()]
    if not syms:
        return {"status": "ok", "data": {}}
    # key 用排序后的符号集：codes=GLD,XOP 与 codes=XOP,GLD 命中同一份缓存
    return _rt_cached(_rt_key("dual", ",".join(sorted(syms))), lambda: _compute_dual(syms))


@router.get("/api/market/historical/nav/{code}")
async def get_hist_nav(code: str, start_date: str = None):
    data = get_container().market_data_service.get_historical_nav(code, start_date=start_date)
    return {"status": "ok", "data": data}


@router.get("/api/market/historical/price/{code}")
async def get_hist_price(code: str, start_date: str = None):
    data = get_container().market_data_service.get_historical_prices(code, start_date=start_date)
    return {"status": "ok", "data": data}


@router.get("/api/etf-rotation/list")
async def get_etf_rotation_list():
    """获取 ETF 轮动分组配置"""
    data = await asyncio.to_thread(get_container().etf_rotation_service.get_rotation_list)
    return {"status": "ok", "data": data}


@router.get("/api/etf-rotation/prices")
async def get_etf_rotation_prices():
    """获取 ETF 轮动实时价格和估值"""
    data = await asyncio.to_thread(get_container().etf_rotation_service.get_rotation_prices)
    return {"status": "ok", "data": data}


@router.get("/api/etf-rotation/fx")
async def get_etf_rotation_fx():
    """获取 USD/CNY 实时在岸价"""
    rate = await asyncio.to_thread(get_container().etf_rotation_service.get_realtime_fx_spot)
    return {"status": "ok", "data": {"fx_spot": rate}}


@router.get("/api/etf-rotation/history/{group_id}")
async def get_etf_rotation_history(group_id: int):
    """获取某分组的轮动历史数据"""
    data = await asyncio.to_thread(get_container().etf_rotation_service.get_group_history, group_id)
    return {"status": "ok", "data": data}


@router.get("/api/silver/ratio")
# [AI-2026-09-02] 改为同步 def：函数体内全是同步 DB/网络调用，交给 FastAPI 线程池执行，
# 避免阻塞 asyncio 事件循环（原 async def 会把整个 uvicorn 一起堵住）。
def get_silver_ratio():
    """白银比价数据: (AG_settle / 1000 × 31.1035 / USDCNH) / SI_close
    与 Woody stockhistorycn.php 完全一致的公式
    
    处理逻辑（对齐 Woody）：
    - 历史日期：从 futures_daily + exchange_rate 读取（稳定）
    - 今日日期：SI 和 CNH 从新浪实时抓取（Woody 每个页面访问都覆写 today row）
    - 比价公式与 Woody stockhistoryparagraph.php 完全一致
    """
    conn = get_container().fund_service.db._get_conn()
    today_str = datetime.now().strftime('%Y-%m-%d')
    now_hour = datetime.now().hour
    
    # 21:00 定稿：AG0 夜盘 21:00 开新一天的交易，21:00 后的实时价属于"明天"
    # 对齐 Woody mystockref.php: $iHourMinute < 2100 才 _updateStockHistory
    is_finalized = now_hour >= 21  # 21:00+ 今日数据定稿，不再覆写
    
    try:
        cursor = conn.cursor()
        # [AI-2026-07-08] 改用 在岸价 (usd_cny_spot) -> CNH -> 中间价 三级回退，Woody 实际使用在岸价
        cursor.execute("""
            SELECT
                a.date,
                a.close_price AS ag_close,
                a.settle_price AS ag_settle,
                a.volume AS ag_volume,
                s.close_price AS si_close,
                COALESCE(e.usd_cny_spot, e.usd_cnh, e.usd_cny_mid) AS usd_cny_spot
            FROM futures_daily a
            LEFT JOIN futures_daily s ON a.date = s.date AND s.symbol = 'SI'
            LEFT JOIN exchange_rate e ON a.date = e.date
            WHERE a.symbol = 'AG0'
              AND a.close_price IS NOT NULL
              AND s.close_price IS NOT NULL
              AND (e.usd_cny_spot IS NOT NULL OR e.usd_cnh IS NOT NULL OR e.usd_cny_mid IS NOT NULL)
            ORDER BY a.date DESC
        """)
        rows = cursor.fetchall()
        data = []
        
        # 实时抓取今日 SI 和 在岸价 USDCNY（对齐 Woody：21:00 前每次页面访问都覆写 today row）
        today_si = None
        today_spot = None
        if not is_finalized:
            try:
                si_raw = get_container().market_data_service.data_fetcher.fetch_si_from_sina()
                if si_raw and si_raw.get('price', 0) > 0:
                    today_si = si_raw['price']
                # Woody 实际使用在岸价 (USDCNY)，不是 CNH
                spot_raw = get_container().market_data_service.data_fetcher.fetch_cny_spot_rate()
                if spot_raw and spot_raw.get('人民币在岸价', 0) > 0:
                    today_spot = spot_raw['人民币在岸价']
            except Exception as e:
                logger.warning(f"[白银比价] 实时获取 SI/USDCNY 失败: {e}")
        else:
            logger.info(f"[白银比价] 今日数据已定稿 (≥21:00)，使用数据库存档值")
        
        for row in rows:
            row_date = row[0]
            ag_close = float(row[1]) if row[1] is not None else None
            ag_settle = float(row[2]) if row[2] is not None else ag_close
            ag_volume = int(row[3]) if row[3] is not None else None
            
            # 今日行：用实时 SI 和 USDCNY 覆盖（对齐 Woody 的 _updateStockHistory 机制）
            if row_date == today_str:
                si_close = today_si if today_si else float(row[4])
                usd_cny_spot = today_spot if today_spot else float(row[5])
            else:
                si_close = float(row[4])
                usd_cny_spot = float(row[5])
            
            ratio = (ag_settle / 1000.0 * 31.1035 / usd_cny_spot) / si_close if (usd_cny_spot > 0 and si_close > 0 and ag_settle) else None
            data.append({
                "date": row_date,
                "ag_close": ag_close,
                "ag_settle": ag_settle,
                "ag_volume": ag_volume,
                "si_close": round(si_close, 2),
                "usd_cny_spot": round(usd_cny_spot, 4),
                "ratio": round(ratio, 4) if ratio else None
            })
        
        # 如果数据库还没有今日行但实时数据可用，拼一个今日行（用 AG0 新浪实时数据）
        if (not data or data[0]['date'] != today_str) and today_si and today_spot:
            try:
                ag0_raw = get_container().market_data_service.data_fetcher.fetch_ag0_from_sina()
                if ag0_raw:
                    ag_close = ag0_raw.get('price')
                    # [AI-2026-12-06 修复] 今日行 ag_settle 口径对齐 Woody：
                    #   新浪 nf_AG0 的 parts[9]（settle=今日结算价）盘中/休市恒为 0（见 docs/004_4 §4.2），
                    #   旧代码 `settle or ag_close` 会退化成"最新价当结算价"（周末 10920），比价算成 1.0959，
                    #   而 Woody 用的是最近结算价 10827（比价 1.0864）。
                    #   正确口径：今日无可用的当日结算价时，用昨结算 parts[10]（prev_settle，跨时段恒定的真值），
                    #   与"昨结算价休市也保留显示"一致，严禁拿最新价/旧值兜底冒充结算价。
                    ag_settle = ag0_raw.get('settle') or ag0_raw.get('prev_settle') or 0
                    ag_volume = ag0_raw.get('volume')
                    ratio = None
                    if ag_settle and today_si > 0 and today_spot > 0:
                        ratio = (ag_settle / 1000.0 * 31.1035 / today_spot) / today_si
                    today_row = {
                        "date": today_str,
                        "ag_close": ag_close,
                        "ag_settle": ag_settle,
                        "ag_volume": ag_volume,
                        "si_close": round(today_si, 2),
                        "usd_cny_spot": round(today_spot, 4),
                        "ratio": round(ratio, 4) if ratio else None
                    }
                    data.insert(0, today_row)
            except Exception as e:
                logger.warning(f"[白银比价] 实时获取 AG0 失败: {e}")
        
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"获取白银比价失败: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()

