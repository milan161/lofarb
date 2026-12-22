import asyncio
import importlib.util
import traceback
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime
from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse
from core.container import get_container
from core.arm_proxy import arm_api_via_ssh as _arm_api_via_ssh, is_arm as _is_arm
from services.fund_service import _get_ag0_future_quote, _get_m0_future_quote
from services.runtime_helpers import OIL_RT_FUNDS, _OIL_RT_LAST_GOOD, _OIL_RT_MAX_JUMP

logger = logging.getLogger("ArbTest")
router = APIRouter()

OIL_CL_TTL_S = 10.0
_OIL_CL_CACHE = {}
_OIL_CL_CACHE_LOCK = threading.Lock()

COMMODITY_RT_FUNDS = {
    '161226': {
        'symbol': 'AG0', 'name': '沪银',
        'settle_key': 'ag0_settlement', 'price_key': 'ag0_price', 'vwap_key': 'ag0_vwap',
        'quote_fn': _get_ag0_future_quote, 'quote_sym': 'nf_AG0',
    },
    '159985': {
        'symbol': 'M0', 'name': '豆粕',
        'settle_key': 'm0_settlement', 'price_key': 'm0_price', 'vwap_key': 'm0_vwap',
        'quote_fn': _get_m0_future_quote, 'quote_sym': 'nf_M0',
    },
}
AG0_RT_FUND = '161226'

def _cl_fetch_cached(contract: str):
    """H5 只读看板专用：同合约 10s 内复用现价，过期实时重抓（网络 IO 在锁外）。"""
    now = time.monotonic()
    with _OIL_CL_CACHE_LOCK:
        hit = _OIL_CL_CACHE.get(contract)
        if hit and now - hit[0] < OIL_CL_TTL_S:
            return hit[1]
    price_time = get_container().holding_service._fetch_cl_realtime(contract)
    with _OIL_CL_CACHE_LOCK:
        _OIL_CL_CACHE[contract] = (time.monotonic(), price_time)
    return price_time


def _oil_fund_names(codes) -> dict:
    """从 DB 权威表 unified_fund_list 读基金名称（取代硬编码字典，消除双重真相源）。

    返回值形如 {'161129': '易方达原油'}；DB 查不到该 code 时不返回条目（调用方显代码，不兜底假名）。
    """
    out = {}
    try:
        conn = get_container().holding_service._get_conn()
        try:
            q = ",".join("?" * len(codes))
            for c, n in conn.execute(
                    "SELECT fund_code, fund_name FROM unified_fund_list "
                    "WHERE fund_code IN (%s)" % q, tuple(codes)):
                if n:
                    out[str(c)] = n
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"读基金名称失败(降级为代码): {e}")
    return out


def _simplify_oil_contracts(contracts: dict) -> dict:
    """从 get_realtime_valuation 的 contracts 中提取 H5 页面所需精简字段。"""
    out = {}
    for k, c in (contracts or {}).items():
        if not isinstance(c, dict):
            continue
        out[k] = {
            "contract": c.get("contract"),
            "status": c.get("status"),
            "hrv": c.get("hrv"),
            "lof_price": c.get("lof_price"),
            "lof_price_source": c.get("lof_price_source"),
            "realtime_premium": c.get("realtime_premium"),
            "cl_now": c.get("cl_now"),
            "cl_time": c.get("cl_time"),
            "fx_now": c.get("fx_now"),
            "fx_status": c.get("fx_status"),
            "freeze_trade_date": c.get("freeze_trade_date"),
            "message": c.get("message"),
        }
    return out


def _oil_mixed_valuation(contracts: dict, hedge_plan: dict,
                         d: dict | None = None) -> dict | None:
    """混合估值（WTI 动态加权）：V_mix = Σ(weights[i]% × months[i].hrv)。

    [2026-12-22 东哥定] H5 估值 = HRV-leg，折溢价 = hrv_leg_premium，与本机 8000
    「持仓穿透 → 基金详情」同源同值。hrv_leg 缺失时返回 None（fail-closed），
    不再退回旧的「按 hedge_plan 两月加权」算法，避免 H5 与详情口径分叉。
    """
    if not d or not d.get("hrv_leg"):
        return None
    mix = {"hrv": d["hrv_leg"], "source": "leg_month",
           "stale": bool(d.get("hrv_leg_stale")),
           "missing": d.get("hrv_leg_missing"),
           "legs": d.get("hrv_leg_legs")}
    if d.get("hrv_leg_premium") is not None:
        mix["realtime_premium"] = d["hrv_leg_premium"]
    return mix


def _fund_hedge_plan(fund_code: str) -> dict | None:
    """取该基金的进阶对冲方案（hedge_plan，敞口前两月按比例），失败返回 None 不影响主流程。"""
    try:
        return get_container().holding_service.get_hedge_exposure(fund_code).get("hedge_plan")
    except Exception:
        return None


def _collect_oil_rt_funds():
    """[同步·阻塞] 逐只原油基金算 hrv，组装 H5 页精简结构；返回 (funds, overall_ok)。

    ⚠️ 只允许被**同步 def** 端点 /api/oil_rt 调用：get_realtime_valuation 内部是**同步**
    urlopen 抓 CL 实时价（timeout=8 × 最多 3 次重试 + 退避 0.9s ⇒ 单合约最坏 24.9s）。
    若改回 async def 直接调用，这段阻塞会压在单 worker 事件循环上，期间**所有接口全部无响应**
    （9-30 实测：主看板轮询 + 持仓静态估值全部排队，watchdog 卡顿 91→151→211s 单调递增
    直至死锁）。FastAPI 对非 async 端点自动丢线程池 ⇒ 一行治好。
    [2026-12-22 东哥定] 复用 /api/fund/{code}/holding-realtime 的 _oil_holding_rt_display：
    与基金详情共用 5s 展示缓存 + 10s CL 单飞取价，保证 H5 的 hrv_leg 与 hrv_leg_premium
    和本机持仓穿透详情页逐字节同源（先前各自抓 LOF 现价会错开一档 0.001 ⇒ 0.05pp 差）。
    """
    from api.fund import _oil_holding_rt_display
    names = _oil_fund_names(OIL_RT_FUNDS)  # [AI-2026-09-24] 名称读 DB 权威表
    funds = []
    overall_ok = True
    for code in OIL_RT_FUNDS:
        try:
            d = _oil_holding_rt_display(code)
            if d.get("status") == "ok":
                contracts = _simplify_oil_contracts(d.get("contracts", {}))
                hedge_plan = _fund_hedge_plan(code)
                simplified = {
                    "fund_code": code,
                    "fund_name": names.get(code) or code,
                    "base_date": d.get("base_date"),
                    "base_nav": d.get("base_nav"),
                    "selected_contract": d.get("selected_contract"),
                    "active_contracts": d.get("active_contracts"),
                    "hedge_plan": hedge_plan,
                    "mixed_valuation": _oil_mixed_valuation(contracts, hedge_plan, d),
                    "hrv_leg": d.get("hrv_leg"),
                    "hrv_leg_premium": d.get("hrv_leg_premium"),
                    "hrv_leg_stale": d.get("hrv_leg_stale"),
                    "hrv_leg_missing": d.get("hrv_leg_missing"),
                    "hrv_leg_legs": d.get("hrv_leg_legs"),
                    "status": "ok",
                    "contracts": contracts,
                }
            else:
                overall_ok = False
                simplified = {
                    "fund_code": code, "fund_name": names.get(code) or code,
                    "status": "error", "code": d.get("code"), "message": d.get("message"),
                    "contracts": {},
                }
            funds.append(simplified)
        except Exception as e:
            overall_ok = False
            funds.append({
                "fund_code": code, "fund_name": names.get(code) or code,
                "status": "error", "message": str(e)[:200], "contracts": {},
            })
    return funds, overall_ok


@router.get("/api/oil_rt")
def get_oil_rt():
    """H5 原油实时估值页（手机被动看板）：循环三只原油基金，ARM 自算，无定时任务。

    [AI-2026-09-30] 刻意声明为同步 `def`（**不是** `async def`）：让 FastAPI 把这段同步阻塞
    流程丢进线程池执行。写成 async 会焊死单 worker 事件循环（根因见 _collect_oil_rt_funds 注释）。
    """
    try:
        funds, overall_ok = _collect_oil_rt_funds()
        return {
            "status": "ok" if overall_ok else "partial",
            "data": {
                "funds": funds,
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "ARM 自算（CL/MCL 对冲口径）",
            },
        }
    except Exception as e:
        logger.error(f"oil_rt 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/oil/sync-report-holdings")
async def sync_oil_report_holdings_api():
    """手动触发：把本机三只原油基金的季报持仓同步到 ARM（季度更新自动同步能力）。

    部署后可由 daily_updater 季报解析步骤自动调用（需东哥授权挂接）；亦可手动点按钮触发。
    后台线程执行，不阻塞事件循环。
    """
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None, lambda: get_container().holding_service.sync_report_holdings_to_arm())
        return {"status": result.get("status", "error"), "data": result}
    except Exception as e:
        logger.error(f"同步季报持仓到 ARM 失败: {e}")
        return {"status": "error", "message": str(e)}


def _load_oil_quarter_module():
    """把 oil_quarter 目录加入 sys.path 并返回 fetch_fund_quarterly 模块。"""
    oq_dir = os.path.join(get_container().backend_dir, "oil_quarter")
    if oq_dir not in sys.path:
        sys.path.insert(0, oq_dir)
    import fetch_fund_quarterly as F
    return F


@router.post("/api/oil_quarter/refresh")
async def oil_quarter_refresh(code: str):
    """[AI-2026-11-21 东哥需求] 季报更新一键闭环（仅本机执行）。

    只取「比库内最新期更新」的未入库季报（不回补 2025 等历史期）。
    入库成功后自动推 ARM + 驱动 ARM 重算 holding_static_val + 拉回本地缓存，
    等价于 refetch_oil_prices 的闭环，只是数据源换成季报持仓。
    """
    if _is_arm():
        return {"status": "error", "message": "该操作仅在本机执行"}
    try:
        def _job():
            F = _load_oil_quarter_module()
            config = F.load_config()
            db = F.DB_PATH_ENV

            # ① 只找比库内最新期更新的未入库季报
            in_db = F.get_reported_periods_from_db(code, db)
            latest_in_db = max(in_db) if in_db else ""
            target = None
            for ann in F.detect_announcements(code):
                period = F.parse_period_from_title(ann["title"])
                if not period or period <= latest_in_db:
                    continue
                target = {"period": period, "an_id": ann["an_id"], "pub_date": ann["date"]}
                break  # JJGG 按日期倒序，第一个即最新
            if not target:
                return {"status": "up_to_date", "period": latest_in_db,
                        "message": f"已是最新（{latest_in_db or '无'}），暂无更新季报"}

            # ② 下载 + 解析 + 写本地（管道内含 symbol=null 断言 + 半自动补映射，
            #    真·新品种无法补全时才中止并回传 unmapped）
            res = F.process_fund(config, code, an_id=target["an_id"], period=target["period"],
                                 db_path=db, dry_run=False, no_arm_sync=True)
            if res.get("status") != "ok" or res.get("skipped"):
                res["period"] = res.get("period", target["period"])
                return res  # error / need_pdf / warn 原样回传（含 unmapped / auto_resolved）

            # ③ 推 ARM（fund_report_holdings）
            F.sync_to_arm([code], db)

            # ④ 驱动 ARM 自算 holding_static_val（现算并落 ARM 库）
            recalc = _arm_api_via_ssh(
                "GET", f"/api/fund/{code}/holding-recalc-detail",
                query={"start": target["period"][:4] + "-01-01"}, timeout=600)

            # ⑤ ARM 自算值拉回本地缓存（页面读本地 holding_static_val）
            pull = get_container().holding_service.pull_oil_static_from_arm()

            n_auto = len(res.get("auto_resolved") or [])
            msg = f"{code} {target['period']} 已入库并同步静态持仓估值"
            if n_auto:
                msg += f"（半自动补映射 {n_auto} 条）"
            return {"status": "ok", "period": target["period"], "count": res.get("count"),
                    "total_weight_pct": res.get("total_weight_pct"),
                    "auto_resolved": res.get("auto_resolved") or [],
                    "recalc_status": (recalc or {}).get("status"),
                    "pull_status": (pull or {}).get("status"),
                    "message": msg}

        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(None, _job)
        ok = data.get("status") in ("ok", "up_to_date")
        return {"status": "ok" if ok else "error", "data": data}
    except Exception as e:
        import traceback
        logger.error(f"oil_quarter_refresh {code} failed: {e}\n{traceback.format_exc()}")
        return {"status": "error", "message": str(e)}


@router.get("/api/funds/realtime_est")
def get_funds_realtime_est():
    """批量实时估值快照 —— [AI-2026-08-26] 优先读快照服务缓存（内存合并，毫秒级稳定）。

    旧实现直接调 get_container().fund_service.get_unified_dashboard_data() 全量现算：缓存 TTL 仅 5s，
    push_rt 每 15s 来一次必触发重算，ARM 弱机上 30~60s 算不完 → 25s 超时 → H5 实时估值
    时有时无（实测 36 只 ↔ 0 只反复横跳）。快照服务交易时段本就按分类持续刷新，
    这里直接合并其内存快照，与主面板 /api/dashboard 完全同源同新鲜度。
    快照完全为空（服务刚启动未算完）时才回退现算兜底。
    返回: {status, funds: {code: {price, rt_val, rt_premium, category, name}}}
    """
    data = None
    # ── 首选：读快照服务内存缓存（按分类循环持续刷新，纯内存读取） ──
    try:
        with get_container().dashboard_snapshot_service._lock:
            snaps = dict(get_container().dashboard_snapshot_service._snapshots)
        merged: list = []
        seen_codes: set = set()
        for snap in snaps.values():
            for r in (snap.get("data") or []):
                code = r.get("fund_code")
                if not code or code in seen_codes:
                    continue
                seen_codes.add(code)
                merged.append(r)
        if merged:
            data = merged
    except Exception as e:
        logger.warning(f"[realtime_est] 读快照缓存失败，回退现算: {e}")
    # ── 兜底：快照为空（刚启动未算完）才现算 ──
    if data is None:
        try:
            data = get_container().fund_service.get_unified_dashboard_data()
        except Exception as e:
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})
    out = {}
    for r in (data or []):
        code = r.get("fund_code")
        if not code:
            continue
        out[code] = {
            "price": r.get("price"),
            # [AI-2026-08-03] realtime_price 是盘中 LOF 实时价（腾讯/新浪），与 DB 收盘价(price) 不同。
            # H5 "现价"字段应优先用 realtime_price（src=realtime 时），否则显示昨收价误导用户。
            "realtime_price": r.get("realtime_price"),
            "rt_val": r.get("rt_val"),
            "rt_premium": r.get("rt_premium"),
            "category": r.get("category"),
            "name": r.get("fund_name"),
            # [AI-2026-10-09] 冻结机制已取消（东哥拍板：程序估值与时间无关）：get_unified_dashboard_data()
            # 不再调 apply_freeze_to_dashboard()，rt_frozen / rt_frozen_note 恒不写入 ⇒ 本透传恒 None。
            # 字段保留仅为 H5 消费端兼容（Dashboard.vue / H5 卡片仍读该键，无值即不画「冻」徽章）。
            "rt_frozen": r.get("rt_frozen"),
            "rt_frozen_note": r.get("rt_frozen_note"),
        }
    return {"status": "ok", "funds": out}


@router.get("/api/funds/realtime_detail")
def get_fund_realtime_detail(code: str = Query(..., description="基金代码")):
    """单只基金实时估值明细（H5 详情页计算依据）。"""
    try:
        detail = get_container().fund_service.get_realtime_valuation_detail(code)
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})
    if not detail:
        return JSONResponse(status_code=404, content={"status": "error", "message": f"未找到 {code} 的实时估值明细"})
    return {"status": "ok", "data": detail}


@router.get("/api/funds/realtime_calc")
def calc_realtime_valuation(
    code: str = Query(..., description="基金代码"),
    lof_price: float = Query(0.0, description="LOF 实时价（默认0→用基准收盘）"),
    fx: float = Query(0.0, description="当前汇率（默认0→用基准汇率）"),
    etfs: str = Query("", description="各成分实时价 JSON，如 {\"GLD\":381.4,\"^GLD-EU\":381.0}"),
    lof_qty: float = Query(0.0, description="LOF 股数（>0 才返回对冲数量）"),
):
    """单只实时估值（生产封装 analyze_realtime）—— 前端实时估值统一入口。"""
    try:
        import json
        etf_map = json.loads(etfs) if etfs else {}
        from arbcore.analysis import analyze_realtime as _ar
        r = _ar(
            code,
            current_price=lof_price if lof_price > 0 else None,
            current_fx=fx if fx > 0 else None,
            current_etfs=etf_map,
            lof_qty=lof_qty if lof_qty > 0 else None,
        )
        if not r:
            return JSONResponse(status_code=422, content={"status": "error", "message": f"{code} 实时估值计算失败（数据缺失）"})
        return {
            "status": "ok",
            "code": code,
            "rt_val": r.get("rt_val"),
            "premium": r.get("premium"),
            "quantity": r.get("quantity"),
        }
    except Exception as e:
        logger.error(f"[{code}] /api/funds/realtime_calc 异常: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@router.get("/api/funds/oil_rt_val")
def calc_oil_rt_val(
    code: str = Query(..., description="原油基金代码（160723/161129/501018）"),
    contract: str = Query(None, description="对冲/展示合约月（如2702）；不传则用近月。仅影响标题行 CL 价，不影响 hrv_leg 分母"),
):
    if code not in OIL_RT_FUNDS:
        return JSONResponse(status_code=422, content={
            "status": "error", "message": "仅原油三只基金走 hrv_leg 逐腿真实月口径"})
    try:
        def _fetch_with(level):
            def _f(c):
                q = get_container().holding_service.fetch_cl_quote_levels(c)
                return (q[level], q[3])
            return _f

        results = {}
        selected = None
        active_contracts: list = []
        all_months: list = []   # 本基金本次可取的合约月（前端选择器选项，随换月自动更新）
        for level in (0, 1, 2):  # last / bid / ask
            r = get_container().holding_service.get_realtime_valuation(code, cl_fetcher=_fetch_with(level))
            if not r or r.get("status") not in ("ok", "partial"):
                return JSONResponse(status_code=422, content={
                    "status": "error",
                    "message": f"{code} hrv_leg[{level}] 基准不可用: {(r or {}).get('message')}"})
            if r.get("stale_base"):
                return JSONResponse(status_code=422, content={
                    "status": "error",
                    "message": f"{code} hrv_leg[{level}] 基准日 {r.get('base_date')} < 应有 "
                               f"{r.get('expected_base_date')}（T-1 hsv 未就绪），拒绝交易分母"})
            if selected is None:
                # [2026-12-16 东哥] 前端可指定对冲合约月（谁用谁选，不依赖会过期的配置表）；
                # 校验该月在 get_realtime_valuation 算出的 contracts 里，非法则回退近月 active[0]。
                # 🔴 [2026-12-20 东哥定] 该月现在只用于「标题行 CL 买/卖一展示 + 实盘对冲月」，
                #    估值分母统一用 hrv_leg（逐腿真实月，Brent 腿用 BZ），不再按单月全腿换算。
                active_contracts = r.get("active_contracts") or []
                all_months = [m for m in (r.get("contracts") or {}).keys()
                              if (r["contracts"][m] or {}).get("status") == "ok"]
                default_c = r.get("selected_contract")
                selected = contract if (contract and contract in all_months) else default_c
                if contract and selected != contract:
                    logger.warning("[%s] oil_rt_val 请求合约 %s 不在可算月份 %s，回退 %s",
                                   code, contract, all_months, selected)
            hrv_leg = r.get("hrv_leg")
            if not hrv_leg or hrv_leg <= 0:
                return JSONResponse(status_code=422, content={
                    "status": "error",
                    "message": f"{code} hrv_leg[{level}] 失败: 穿透逐腿真实月不可用"
                               f"（missing={r.get('hrv_leg_missing')}）"})
            results[level] = hrv_leg

        # [2026-11-30] 单帧脏分母护栏：三档 hrv 与上一轮有效值偏差 >5% ⇒ 拒绝本轮，
        # 让前端沿用上次成功值（曲线/盘口都不画假尖峰）。不对 CL 原始价做硬编码区间，
        # 用「上一有效值」自适应，避免换月/行情level变化误杀。
        vals = {"last": results[0], "safe": results[1], "peg": results[2]}
        prev = _OIL_RT_LAST_GOOD.get(code)
        if prev:
            for k, v in vals.items():
                old = prev.get(k)
                if old and old > 0 and abs(v / old - 1.0) > _OIL_RT_MAX_JUMP:
                    logger.warning("[%s] hrv_leg[%s] 单帧跳变 %.2f%%（%.6f → %.6f），拒绝本轮",
                                   code, k, (v / old - 1.0) * 100, old, v)
                    return JSONResponse(status_code=422, content={
                        "status": "error",
                        "message": f"{code} hrv_leg[{k}] 单帧跳变超 {_OIL_RT_MAX_JUMP*100:.0f}%，拒绝"})
        _OIL_RT_LAST_GOOD[code] = vals

        q = get_container().holding_service.fetch_cl_quote_levels(selected) if selected else None
        return {
            "status": "ok",
            "code": code,
            "selected_contract": selected,
            "active_contracts": active_contracts,  # 前端合约月选择器渲染用
            "available_contracts": all_months,     # 本次可取合约月（前端下拉选项，随换月自动更新）
            "requested_contract": contract,        # 前端这次请求的月（便于核对是否被回退）
            # [2026-12-20 东哥定] safe/peg/last 三档均为 hrv_leg：
            #   CL 腿用对应档位（buy1/ask1/last），Brent 腿当前只有新浪 hf_OIL 成交价（无 bid/ask），三档共用。
            "safe": results[1],
            "peg": results[2],
            "last": results[0],
            "cl_bid": q[1] if q else None,
            "cl_ask": q[2] if q else None,
            "cl_time": q[3] if q else None,
            "hrv_leg_missing": (r.get("hrv_leg_missing") if r else None),
            "hrv_leg_stale": bool(r.get("hrv_leg_stale")) if r else False,
            "source": "hrv_leg 逐腿真实月（含BZ）三档，与分时曲线/下单判据同口径",
        }
    except Exception as e:
        logger.error(f"[{code}] /api/funds/oil_rt_val 异常: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


def _calc_commodity_rt_val(code: str):
    """商品期货基金曲线/盘口取价共用实现（白银 AG0 / 豆粕 M0 同口径，仅期货源不同）。"""
    meta = COMMODITY_RT_FUNDS.get(code)
    if not meta:
        return JSONResponse(status_code=422, content={
            "status": "error",
            "message": f"仅商品基金 {list(COMMODITY_RT_FUNDS)} 走商品估值口径，{code} 不支持"})
    try:
        rows = get_container().fund_service.get_unified_dashboard_data([code])
        row = next((r for r in (rows or []) if r.get('fund_code') == code), None)
        if not row:
            return JSONResponse(status_code=422, content={
                "status": "error", "message": f"{code} 主看板估值不可用"})

        nav = float(row.get('nav') or 0)
        settle = float(row.get(meta['settle_key']) or 0)
        ref_val = row.get('rt_val')       # 参考估值（主看板口径）
        off_val = row.get('static_val')   # 官方估值 VWAP（主看板口径）
        if not (nav > 0 and settle > 0) or not ref_val or float(ref_val) <= 0:
            return JSONResponse(status_code=422, content={
                "status": "error", "message": f"{code} NAV/昨结算/参考估值缺失（休市或源未连）"})

        # 对应期货 bid/ask 两档：白银=东财 SSE 真盘口优先+新浪兜底；豆粕=新浪 nf_M0（东财无 DCE 通道）
        quote = meta['quote_fn']() or {}
        fut_bid = float(quote.get('bid') or 0)
        fut_ask = float(quote.get('ask') or 0)
        fut_price = float(row.get(meta['price_key']) or quote.get('price') or 0)
        # 休市时返回陈旧价：主看板 rt_val 会走盘后官方收盘口径，
        # 此时 bid/ask 是隔夜档位，不能当"现档"算折价——缺一档或现价非正即不画。
        if not (fut_bid > 0 and fut_ask > 0 and fut_price > 0):
            return JSONResponse(status_code=422, content={
                "status": "error", "message": f"{code} {meta['symbol']} bid/ask 缺档（非交易时段或源未连）"})

        safe = round(nav * (fut_bid / settle), 4)
        peg = round(nav * (fut_ask / settle), 4)
        return {
            "status": "ok",
            "code": code,
            "symbol": meta['symbol'],
            # 曲线分母 / 盘口标题行（统一字段名，前端不再区分 AG0/M0）
            "safe": safe,                       # 开仓侧：期货买一档估值
            "peg": peg,                         # 平仓侧：期货卖一档估值
            "ref_val": round(float(ref_val), 4),  # 参考估值线（主看板 rt_val）
            "off_val": round(float(off_val), 4) if off_val else None,  # 官方估值 VWAP 线
            "fut_bid": fut_bid,
            "fut_ask": fut_ask,
            "fut_price": fut_price,
            "fut_vwap": row.get(meta['vwap_key']),
            "fut_settlement": settle,
            "nav": nav,
            "source": f"{meta['symbol']} 商品估值：主看板 rt_val/static_val + {quote.get('source', meta['quote_sym'])} bid/ask 两档",
            # 旧字段名兼容：旧 ag0_rt_val 消费者仍读 ag0_*（白银时同值；豆粕时同值不同名）
            "ag0_bid": fut_bid, "ag0_ask": fut_ask, "ag0_price": fut_price,
            "ag0_vwap": row.get(meta['vwap_key']), "ag0_settlement": settle,
        }
    except Exception as e:
        logger.error(f"[{code}] /api/funds/commodity_rt_val 异常: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@router.get("/api/funds/commodity_rt_val")
def calc_commodity_rt_val(code: str = Query(..., description="商品期货基金代码：161226白银 / 159985豆粕")):
    """[2026-11-29 东哥定] 白银/豆粕统一商品通道：同估值办法、同返回字段，仅期货源不同。"""
    return _calc_commodity_rt_val(code)


@router.get("/api/funds/ag0_rt_val")
def calc_ag0_rt_val(code: str = Query(..., description="兼容旧前端：商品期货基金代码")):
    """兼容别名：旧前端仍请求此路径；新前端走 /api/funds/commodity_rt_val。"""
    return _calc_commodity_rt_val(code)


def _dividend_affected_funds(conn, symbol: str):
    """分红事件影响的 LOF 基金：季报持仓 ∪ 篮子权重 ∪ 单 ETF trade_etf（DB 权威）。"""
    aff = set()
    for sql in (
        "SELECT DISTINCT fund_code FROM fund_report_holdings WHERE symbol=?",
        "SELECT DISTINCT fund_code FROM fund_basket_weights WHERE underlying_symbol=?",
        "SELECT DISTINCT fund_code FROM unified_fund_list WHERE trade_etf=?",
    ):
        try:
            for (fc,) in conn.execute(sql, (symbol,)):
                aff.add(str(fc))
        except Exception:
            pass
    return sorted(aff)


@router.get("/api/dividends/status")
def get_dividend_status(days: int = Query(45, ge=1, le=365)):
    """[2026-12-22 东哥拍板] 成分 ETF 分红事件 + 同步健康状态（持仓穿透入口页横幅数据源）。

    数据源：etf_dividends（官方逐笔入表）+ etf_dividend_sync_log（ARM 09:35 timer 留痕）。
    红档：同步器超 24h 未跑 / 全部官方源失败 / 疑似除息待核；绿档：近 30 天已入表分红。
    """
    try:
        conn = get_container().holding_service._get_conn()
        try:
            cutoff = (datetime.now() - __import__("datetime").timedelta(days=days)).strftime("%Y-%m-%d")
            recent = []
            for sym, ex, amt, ccy, src in conn.execute(
                "SELECT symbol, ex_date, amount, currency, source FROM etf_dividends "
                "WHERE ex_date>=? ORDER BY ex_date DESC, symbol", (cutoff,)
            ):
                recent.append({"symbol": sym, "ex_date": ex, "amount": amt,
                               "currency": ccy or "USD", "source": src,
                               "funds": _dividend_affected_funds(conn, sym)})
            log = None
            try:
                row = conn.execute(
                    "SELECT run_at, host, status, official_rows, changed, source_errors, "
                    "suspects_pending, detail FROM etf_dividend_sync_log ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if row:
                    log = {
                        "run_at": row[0], "host": row[1], "status": row[2],
                        "official_rows": row[3], "changed": row[4],
                        "source_errors": json.loads(row[5]) if row[5] else [],
                        "suspects_pending": json.loads(row[6]) if row[6] else [],
                        "detail": row[7],
                    }
            except Exception:
                pass
        finally:
            conn.close()

        stale_hours = None
        if log and log.get("run_at"):
            try:
                stale_hours = round((datetime.now() -
                                     datetime.strptime(log["run_at"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600, 1)
            except Exception:
                pass
        bad = (log is None) or (log.get("status") == "error") or \
              (stale_hours is not None and stale_hours > 26)
        alert_level = "error" if bad else (
            "warn" if (log.get("suspects_pending") or log.get("source_errors") or stale_hours is None) else "info")
        return {"status": "ok", "recent": recent, "sync": log,
                "stale_hours": stale_hours, "alert_level": alert_level}
    except Exception as e:
        logger.error(f"/api/dividends/status 异常: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

