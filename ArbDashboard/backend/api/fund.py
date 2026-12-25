import asyncio
import json
import traceback
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse
from core.container import get_container
from services.runtime_helpers import (
    OIL_RT_FUNDS,
    _OIL_RT_LAST_GOOD,
    _OIL_RT_MAX_JUMP,
    HOLDING_RT_FUNDS,
    refresh_holding_rt_funds as _refresh_holding_rt_funds,
    holding_kind_of_fund as _holding_kind_of_fund,
)
from core.arm_proxy import arm_api_via_ssh as _arm_api_via_ssh, is_arm as _is_arm
from services.fund.http_clients import holiday_closed_exchanges
from services.fund.yaml_registry import _trade_etf_of
# 涉密：原油 HRV 估值封装在 holding_valuation/（.gitignore 忽略，不进开源仓）
from holding_valuation.hedge_rt_val import calc_hedge_rt_val

logger = logging.getLogger("ArbTest")
router = APIRouter()

# ---------------------------------------------------------------------------
# 展示专用 CL 取价 + oil holding-realtime 短缓存
# 🔴 仅 /api/fund/{code}/holding-realtime 展示链路使用。
#    下单/交易/账本估值仍直调 get_realtime_valuation(cl_fetcher=None)，不经此二函数。
# ---------------------------------------------------------------------------
_OIL_CL_TTL_S = 10.0
_oil_cl_cache: dict = {}
_oil_cl_lock = threading.Lock()

_OIL_HR_TTL_S = 5.0
_oil_hr_cache: dict = {}
_oil_hr_lock = threading.Lock()


def _cl_fetch_display(contract: str):
    """展示专用 CL 取价：10s TTL，同合约持锁单飞（三原油并发只抓一次）。

    与 commodity._cl_fetch_cached 同 TTL，但抓取期间持锁，避免首开 3 基金
    同时 miss 后各自 urlopen 打爆同一行情源。失败不写缓存、照常抛错。
    """
    c = str(contract)
    with _oil_cl_lock:
        now = time.monotonic()
        hit = _oil_cl_cache.get(c)
        if hit and now - hit[0] < _OIL_CL_TTL_S:
            return hit[1]
        price_time = get_container().holding_service._fetch_cl_realtime(c)
        _oil_cl_cache[c] = (time.monotonic(), price_time)
        return price_time


def _oil_holding_rt_display(code: str) -> dict:
    """oil holding-realtime 展示缓存：5s 内复用成功估值 + 注入共享 CL 取价。

    只缓存 status in (ok, partial)；error 不缓存以便立即恢复。
    返回对象可能被调用方附加 staleness——命中时浅拷贝，避免污染缓存。
    """
    now = time.monotonic()
    with _oil_hr_lock:
        hit = _oil_hr_cache.get(code)
        if hit and now - hit[0] < _OIL_HR_TTL_S:
            return dict(hit[1])
    hs = get_container().holding_service
    data = hs.get_realtime_valuation(code, cl_fetcher=_cl_fetch_display)
    if isinstance(data, dict) and data.get("status") in ("ok", "partial"):
        # [2026-12-23 东哥拍板·路线2] 原油三只主展示切纯单月 CL 实盘对冲估值；
        #   hrv_leg 一族原样保留，仅供 8000 基金详情卡片「HRV逐腿参考」列。
        if code in OIL_RT_FUNDS:
            try:
                hr = calc_hedge_rt_val(hs, code, contract=data.get("selected_contract"))
                if hr.get("status") == "ok":
                    sm = hr["selected_contract"]
                    data["hedge_rt_safe"] = hr["safe"]
                    data["hedge_rt_peg"] = hr["peg"]
                    data["hedge_rt_last"] = hr["last"]
                    data["hedge_rt_selected_contract"] = sm
                    data["hedge_rt_cl_bid"] = hr["cl_bid"]
                    data["hedge_rt_cl_ask"] = hr["cl_ask"]
                    base_nav = data.get("base_nav")
                    if base_nav and hr["safe"] > 0:
                        data["hedge_rt_change"] = hr["safe"] / float(base_nav) - 1.0
                    lof_bid = lof_ask = None
                    mds = getattr(hs, "market_data_service", None)
                    if mds:
                        q = mds.get_realtime_quote(code) or {}

                        def _lv(v):
                            if isinstance(v, (list, tuple)) and v:
                                try:
                                    return float(v[0]) if v[0] not in (None, "", "-") else 0.0
                                except (TypeError, ValueError):
                                    return 0.0
                            try:
                                return float(v) if v else 0.0
                            except (TypeError, ValueError):
                                return 0.0

                        lof_bid, lof_ask = _lv(q.get("bid")) or None, _lv(q.get("ask")) or None
                    c_sel = (data.get("contracts") or {}).get(sm) or {}
                    lof_price = c_sel.get("lof_price") or data.get("lof_price")
                    lof_bid = lof_bid or lof_price
                    lof_ask = lof_ask or lof_price
                    if lof_ask and lof_ask > 0:
                        data["hedge_rt_open_premium"] = round((lof_ask / hr["safe"] - 1) * 100, 3)
                    if lof_bid and lof_bid > 0:
                        data["hedge_rt_close_premium"] = round((lof_bid / hr["peg"] - 1) * 100, 3)
                    if lof_price and lof_price > 0:
                        data["hedge_rt_premium"] = round((lof_price / hr["safe"] - 1) * 100, 3)
            except Exception as e:
                logger.warning(f"[{code}] hedge_rt 展示估值附加失败（保留 hrv_leg 参考）: {e}")
        with _oil_hr_lock:
            if len(_oil_hr_cache) > 16:
                _oil_hr_cache.clear()
            _oil_hr_cache[code] = (time.monotonic(), data)
    return data


@router.get("/api/fund/{code}/history")
async def get_fund_history(code: str):
    data = get_container().fund_service.get_fund_history(code)
    # [AI-2026-10-09 方案A·东哥拍板] 附带锚点信号：today=服务器当天日期、trading_today=A股日历判定
    # （market_calendar.is_trading_day，与 daily_updater/盘后兜底同口径，可判任意日期、不依赖爬虫落库时点）。
    # 前端据此校验 fundHistory rows[0] 是否为当日行：今天是交易日但缺行 ⇒ T-x 标签降级显真实日期、不冒充。
    from datetime import date as _d
    _today = _d.today()
    try:
        from arbcore.utils.market_calendar import is_trading_day as _is_cn_td
        _trading = bool(_is_cn_td('A_SHARE', _today))
    except Exception as _e:
        logger.warning(f"[fund-history] 交易日判定失败，按交易日处理(锚点校验保守): {_e}")
        _trading = True
    return {"status": "ok", "data": data,
            "today": _today.strftime('%Y-%m-%d'), "trading_today": _trading}


@router.get("/api/fund/{code}/rt_premium_tick")
async def get_rt_premium_tick(code: str):
    try:
        return {"status": "ok", "data": get_container().fund_service.get_rt_premium_snapshot(code)}
    except Exception as e:
        logger.error(f"[rt_premium_tick] {code} 快照失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/history_curve")
async def get_history_curve(code: str):
    """[2026-12-07 东哥拍板] 商品基金历史折价曲线回放（最近交易日分钟快照，盘后无实时数据时用）。"""
    try:
        return {"status": "ok", "data": get_container().fund_service.get_history_curve(code)}
    except Exception as e:
        logger.error(f"[history_curve] {code} 回放失败: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/fund/{code}/reconcile_static_val")
async def reconcile_static_val(code: str, days: int = 10):
    try:
        from services.fund_reconcile import reconcile_fund_static_val
        result = reconcile_fund_static_val(code, days)
        return {"status": "ok" if result.get("ok") else "error", "data": result}
    except Exception as e:
        import traceback
        logger.error(f"reconcile_static_val {code} failed: {e}\n{traceback.format_exc()}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/intraday")
def get_fund_intraday(code: str, date: str = None, days: int = 1):
    """获取基金的分时数据（曲线图用，支持多日）
    - days: 向前回溯的【交易日】个数（1/5/10/20），默认1；与套利雷达 5/10/20 同口径。
      取库里最近 N 个有采样日期，缺采样日留空、不占窗口（2026-11-29 东哥定）。
    """
    # [2026-11-13] 同步等待：原 fire-and-forget 会先返回旧数据，用户点开看不到最新分钟。
    # [2026-12-04 东哥定] 改为一次性历史就绪判断：FLAG 已置或交易时段直接秒回，零 ssh。
    #   本端点是同步 def（FastAPI 放线程池执行），不阻塞事件循环。
    try:
        from services.intraday.arm_sync_service import ensure_history_ready
        ensure_history_ready()
    except Exception as e:
        logger.warning(f"ARM 历史就绪判断失败(忽略): {e}")
    data = get_container().fund_service.get_fund_intraday(code, date, days)
    return {"status": "ok", "data": data}


@router.get("/api/fund/{code}/minute_curve")
def get_minute_curve(code: str, days: int = 1, curve: str = 'holding'):
    """[2026-12-08 东哥拍板] 8000 详情页两条曲线统一读 ARM 分钟点。
    同步 def（FastAPI 放线程池）：内部盘中按需同步走 ssh，绝不进 async def 阻塞事件循环。
    口径组装在后端 get_minute_curve 内按基金类型完成，前端只画。
    curve='woody'（图1详情弹窗，四只穿透基金走 USO/INDA）/'holding'（图2持仓穿透，默认 HRV）。"""
    try:
        data = get_container().fund_service.get_minute_curve(code, days, curve=curve)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"minute_curve {code} failed: {e}")
        return {"status": "error", "data": {"ok": False, "arm_missing": False, "points": []}}


@router.get("/api/fund/{code}/japan_opportunity")
def get_japan_opportunity(code: str, days: int = 40):
    """[2026-12-16 东哥定] QDII日本日频套利机会面板 + 近 5/10/20 日分位（持仓穿透页日本分支用）。
    只读主库（unified_fund_history + usa_etf_daily_prices + index_history），不联网、不写库。"""
    try:
        from services.fund.japan_opportunity import get_japan_opportunity as _jp
        data = _jp(code, days, db_path=get_container().root_db_path)
        return {"status": "ok" if data.get("ok") else "error", "data": data}
    except Exception as e:
        logger.error(f"japan_opportunity {code} failed: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/basket")
async def get_fund_basket(code: str):
    data = get_container().fund_service.get_fund_basket(code)
    return {"status": "ok", "data": data}


@router.get("/api/fund/{code}/holding-periods")
async def get_fund_holding_periods(code: str):
    """基金季报持仓分析：可用报告期列表"""
    try:
        data = get_container().holding_service.get_periods(code)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"Error getting holding periods for {code}: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/holdings")
async def get_fund_holdings(code: str, period: str):
    """基金季报持仓分析：某报告期持仓明细、地区分布、变动"""
    try:
        data = get_container().holding_service.get_holdings(code, period)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"Error getting holdings for {code}/{period}: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/holding-valuation")
async def get_fund_holding_valuation(code: str, period: str):
    """基金季报持仓分析：季报持仓法实时估值"""
    try:
        data = get_container().holding_service.get_valuation(code, period)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"Error getting holding valuation for {code}/{period}: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/holding-recalc")
async def get_fund_holding_recalc(code: str, period: str = "2026H1", start: str = "2026-07-01"):
    """[AI-2026-09-23 B方案·本地缓存读取] 持仓静态估值核心列（date/official_nav/holding_static_val/err）。

    本机与 ARM 各读各自库的 unified_fund_history.holding_static_val（ARM 自算、本地经
    pull_oil_static_from_arm 日更拉回），**展示时不再 SSH 代理 ARM**。
    诊断细节（etf_prices/fill_warning/note）由前端弹窗按需调 /holding-recalc-detail 取全量。
    """
    try:
        data = get_container().holding_service.get_local_static_valuation_rows(code, start)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"holding-recalc 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/holding-recalc-detail")
def get_fund_holding_recalc_detail(code: str, period: str = "2026H1", start: str = "2026-07-01"):
    """[AI-2026-09-23 B方案] 持仓静态估值全量诊断（含 etf_prices/fill_warning/note）。

    本机运行→SSH 代理 ARM 现算（该端点只读、无写，符合"不新增公网写接口"红线）；
    ARM 运行→本地现算。仅供持仓静态估值弹窗按需展开诊断，不在页面加载时调用。
    """
    try:
        # [AI-2026-09-30] 同步 `def` 端点 → FastAPI 自动丢线程池。本机分支 _arm_api_via_ssh 是同步
        # ssh 子进程（默认 60s 超时），ARM 分支 get_recalc_history 是本地现算（读冻结价+算全期）。
        # 写成 async 会焊死单 worker 事件循环 —— 与 /sync-oil-static 同款事故（客户端 30s 超时 → Network Error）。
        if _is_arm():
            data = get_container().holding_service.get_recalc_history(code, period, start)
            return {"status": "ok", "data": data}
        return _arm_api_via_ssh(
            "GET", f"/api/fund/{code}/holding-recalc-detail",
            query={"period": period, "start": start})
    except Exception as e:
        logger.error(f"holding-recalc-detail 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/hedge-beta")
def get_fund_hedge_beta(code: str, limit: int = 60):
    """[2026-12-13 东哥定] 对冲备忘录：读 hedge_beta_daily 的逐日留痕。

    只读取本机主库（本机为该表权威；已镜像同步到 ARM，两侧端点均读本地表）。
    返回：日期 / 空单合约月 / 默契度β(回归弹性+样本+r²) / 份每手 / 口径 / 快照过期标记。
    无数据返回空 rows（非原油基金会走这里），前端据此隐藏入口。
    """
    try:
        db = get_container().root_db_path
        con = sqlite3.connect(db, timeout=15)
        con.row_factory = sqlite3.Row
        try:
            # 表可能尚未在 ARM 建出（旧库），缺表按空数据处理，不报错
            exist = con.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='hedge_beta_daily'"
            ).fetchone()[0]
            if not exist:
                return {"status": "ok", "data": {"rows": [], "count": 0}}
            rows = con.execute(
                "SELECT date,hedge_symbol,hedge_month,hedge_variety,"
                "beta_ret,beta_ret_n,beta_ret_r2,beta_ret_reason,"
                "beta_qty,qty_basis,qty_multiplier,hrv_hm,stale "
                "FROM hedge_beta_daily WHERE fund_code=? ORDER BY date DESC LIMIT ?",
                (code, max(1, min(int(limit), 300))),
            ).fetchall()
            out = [dict(r) for r in rows]
            return {"status": "ok", "data": {"rows": out, "count": len(out)}}
        finally:
            con.close()
    except Exception as e:
        logger.error(f"hedge-beta 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/fund/{code}/sync-oil-static")
async def sync_oil_static_api(code: str):
    """[AI-2026-09-23 B方案] 手动触发 本地←ARM 拉取原油三基金 holding_static_val（pull_oil_static_from_arm）。

    仅本地运行有意义（ARM 上即从自身拉自身，冗余）；前端"同步静态持仓估值"按键调用。
    拉回后前端刷新本地缓存读取，使 最新净值 / 持仓静态估值 卡片反映最新。
    """
    try:
        if _is_arm():
            return {"status": "ok", "data": {"updated": 0, "message": "ARM 端无需同步（持仓静态估值由本机自算自存）"}}
        # [AI-2026-09-26] pull_oil_static_from_arm 内含阻塞式 ssh 子进程；async 处理器里直接调会卡死
        # 整个事件循环（单 worker），ARM 慢/不可达时请求被拖到客户端 30s 超时 → axios 报 "Network Error"。
        # 第一性原理：把阻塞调用丢到线程池，事件循环始终可服务其他请求；SSH 失败也以 JSON 返回而非挂死。
        r = await asyncio.to_thread(get_container().holding_service.pull_oil_static_from_arm)
        return {"status": r.get("status", "ok"), "data": r}
    except Exception as e:
        logger.error(f"sync-oil-static 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/holding-realtime")
def get_fund_holding_realtime(code: str):
    """基金季报持仓分析：持仓实时估值（hrv，季报持仓法 + CL 期货实时价）。

    [AI-2026-09-30] 刻意用同步 `def`：get_realtime_valuation 内部同步 urlopen 抓 CL 实时价
    （timeout=8 × 最多 3 次重试），写成 async 会焊死单 worker 事件循环 → 交给 FastAPI 丢线程池。

    分母读本地 futures_freeze_prices（需先经 /api/fund/sync-freeze 从 ARM 拉取）；
    分子现抓 CL(WTI) 实时价。分母缺失返回 error/freeze_incomplete，不兜底。
    """
    try:
        # [2026-11-28 东哥定] 按 holding_kind 分支HRV 算法：
        #   india → GIFT Nifty 快照；japan → 底层日本ETF单腿折算（12-13）；
        #   其余（oil/未标注）→ 原新浪 CL 期货口径，行为不变。
        _kind = _holding_kind_of_fund(code)
        # [2026-12-25 东哥拍板] 交易所假日门禁前置：境外法定假日（如圣诞 NYSE 休市）时
        #   不抓 CL/Brent（IB 白等 + 新浪昨收价 → 单次 45s、8001 30s 转发超时 502），
        #   直接返回 target_closed，让 8001 雷达-原油与 8000 主看板统一显示「休」。
        if _kind in ("oil", "", None):
            _holiday = holiday_closed_exchanges([_trade_etf_of(code) or code])
            if _holiday:
                _txt = '/'.join(_holiday) + '休市'
                return {
                    "status": "target_closed", "message": _txt,
                    "data": {"fund_code": code, "status": "target_closed",
                             "rt_status": "target_closed", "rt_status_text": _txt},
                }
        if _kind == "india":
            data = get_container().holding_service.get_realtime_valuation_india(code)
        elif _kind == "japan":
            data = get_container().holding_service.get_realtime_valuation_japan(code)
        else:
            # oil：展示专用 5s 响应缓存 + 共享 CL 单飞取价（三原油复用，首开不再各自重抓）
            data = _oil_holding_rt_display(code)
        # [AI-2026-11-25 东哥需求] 本机 base_date 落后时后台自愈（从 ARM 补拉 hsv）。
        # 放在估值之后：先出数（哪怕 T-2），再让前端知道这个数是旧的、正在补。
        # 印度同样适用（都走 ARM 自算 + 本机拉回这条链），故不再限三原油。
        try:
            data["staleness"] = get_container().holding_service.oil_static_staleness(data.get("base_date"))
        except Exception as _e_st:  # noqa: BLE001 — 诊断字段绝不拖垮估值
            logger.warning(f"staleness 附加失败 {code}: {_e_st}")
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"Error getting holding realtime for {code}: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/holding_rt_tick")
def get_fund_holding_rt_tick(code: str, contract: str = ""):
    try:
        kind = _holding_kind_of_fund(code)
        data = get_container().holding_service.get_holding_rt_tick(code, contract=contract, kind=kind)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"[holding_rt_tick] {code} 快照失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/{code}/hedge-exposure")
async def get_fund_hedge_exposure(code: str):
    """对冲穿透：底层 ETF 实际持有合约月 + 归一化 CL 对冲分布（对冲页表1/表2）。

    数据来自 etf_contract_exposure 配置表（人工按月维护；指数每月滚动，as_of 为快照日期）。
    静态估值用 ETC 市价即可，但对冲做空的是期货本身，月份必须穿透匹配——两个独立问题。
    """
    try:
        data = get_container().holding_service.get_hedge_exposure(code)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"Error getting hedge exposure for {code}: {e}")
        return {"status": "error", "message": str(e)}






@router.post("/api/fund/sync-freeze")
async def sync_futures_freeze_api():
    """从 ARM 拉 CL 三时点冻结价到本地（每天上午盘前调一次即可）。

    复用 ssh arm 查询通道，仅拉 futures_freeze_prices 小表，不 scp 全库、不碰 ARM 部署。
    后台线程执行，不阻塞事件循环。
    """
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None, lambda: get_container().holding_service.sync_futures_freeze_from_arm())
        return {"status": result.get("status", "error"), "data": result}
    except Exception as e:
        logger.error(f"同步 CL 冻结价失败: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/fund/sync-usa-etf")
async def sync_usa_etf_from_arm_api():
    """从 ARM 拉美股/伦敦/港股 ETF 日 K（usa_etf_daily_prices）全表到本地。

    本地程序非每日运行，ARM 上 usa-etf-history.timer 每日增量累积（截至昨日北京时间），
    本接口仅在用户手动点按钮时把 ARM 整张表拉回本地，因此"停用 N 天后点一次"会补齐
    这 N 天（及此前任何缺失）的全部历史。后台线程执行，不阻塞事件循环。
    """
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None, lambda: get_container().holding_service.sync_usa_etf_from_arm())
        return {"status": result.get("status", "error"), "data": result}
    except Exception as e:
        logger.error(f"同步美股 ETF 日 K 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/oil-price-freshness")
async def get_oil_price_freshness():
    """只读检测：ARM 是否已抓到「新浪口径的美股最新已收盘交易日」。

    供本机「季报持仓分析」页提示「新浪未抓到凌晨收盘价」+ 一键重抓按钮的判据。
    口径见 get_container().holding_service.get_us_price_freshness（与 us_clock 拦截严格一致）。
    仅本机可调（ARM 上调会 SSH 回自己，无 arm 别名必失败）。
    """
    try:
        if _is_arm():
            return {"status": "error", "message": "该检测仅在本机执行"}
        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(None, get_container().holding_service.get_us_price_freshness)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"美股价新鲜度检测失败: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/fund/oil-refetch-prices")
async def refetch_oil_prices():
    """[AI-2026-09-24 东哥需求] 一键闭环：本地重抓 → 推 ARM → ARM 重算 → 拉回本地。

    触发场景：ARM 07:30 采集时数据源尚未更新 T-1 收盘价 → ARM 缺价 →
    静态估值不起新行（"宁缺毋假"）。本机直连数据源补抓后推 ARM，
    再驱动 ARM 自算落库，最后拉回本地缓存。全程 SSH/localhost，不经公网写端点。
    [AI-2026-09-26] 补抓源扩为四路：美股/伦敦/港股→新浪/腾讯，JP/CH（OILUSA/1671/1699）
    → sampler 的 SIX 官方 CSV / 雅虎日本（_fallback_fill_missing_etf 统一路由）。
    仅本机可调（ARM 上调会 SSH 回自己，无 arm 别名必失败）。
    """
    try:
        if _is_arm():
            return {"status": "error", "message": "该操作仅在本机执行"}

        def _job():
            out: dict = {}
            # ① 本地直连新浪/腾讯补抓「最新已收盘交易日」缺价标的（本地为权威）
            out["local_fill"] = get_container().holding_service.refetch_usa_etf_from_source()
            # ② 本机 → ARM 推价格（增量 INSERT OR REPLACE，绝不删）
            out["push"] = get_container().holding_service.push_usa_etf_to_arm()
            # ③ 驱动 ARM 自算（holding-recalc-detail 现算并落 ARM 库）
            recalc: dict = {}
            if out["push"].get("status") == "ok":
                for code in ("160723", "161129", "501018"):
                    recalc[code] = _arm_api_via_ssh(
                        "GET", f"/api/fund/{code}/holding-recalc-detail",
                        query={"start": "2026-01-01"}, timeout=600)
            out["arm_recalc"] = recalc
            # ④ ARM 自算值拉回本地缓存（页面读本地 holding_static_val）
            out["pull"] = get_container().holding_service.pull_oil_static_from_arm()
            return out

        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(None, _job)

        fill = data.get("local_fill") or {}
        push = data.get("push") or {}
        recalc = data.get("arm_recalc") or {}
        pull = data.get("pull") or {}
        n_recalc_ok = sum(1 for v in recalc.values() if (v or {}).get("status") == "ok")
        n_recalc = len(recalc)
        ok = (push.get("status") == "ok" and pull.get("status") == "ok"
              and n_recalc == 3 and n_recalc_ok == 3)

        parts = []
        filled = fill.get("filled") or {}
        ref_d = fill.get("reference_date") or "-"
        if filled:
            parts.append(f"本机从源补抓 {len(filled)} 只（{ref_d}）")
        else:
            parts.append(f"本机源无新价可补（参考日 {ref_d}）")
        if fill.get("still_missing"):
            parts.append(f"仍缺: {'、'.join(fill['still_missing'])}")
        if fill.get("error"):
            parts.append(f"补抓失败({fill['error']})")
        parts.append(push.get("message") or "推送未执行")
        parts.append(f"ARM 重算 {n_recalc_ok}/{n_recalc} 只")
        parts.append(pull.get("message") or "拉回未执行")
        data["summary"] = "；".join(parts)
        return {"status": "ok" if ok else "error", "data": data}
    except Exception as e:
        logger.error(f"重抓美股价并推 ARM 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/fund/hedge_multipliers")
async def get_hedge_multipliers():
    """获取所有期货乘数配置（前端沙盘可调用）"""
    from arbcore.config.futures_multipliers import list_all_multipliers
    return {"status": "ok", "data": list_all_multipliers()}


@router.get("/api/fund/{code}/valuation_meta")
def get_fund_valuation_meta(code: str):
    """估值元数据 — 委托 get_container().fund_service.get_valuation_meta() [AI-2026-07-16 消除代码重复]"""
    try:
        return get_container().fund_service.get_valuation_meta(code)
    except Exception as e:
        logger.error(f"Error getting valuation meta for {code}: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return {"status": "error", "message": str(e)}

