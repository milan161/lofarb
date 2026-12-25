import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import time
from datetime import datetime
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from core.container import get_container
from core.arm_proxy import is_arm as _is_arm
from services.system_status_service import system_status
from arbcore.utils import silent_failures

logger = logging.getLogger("ArbTest")
router = APIRouter()

_GLOBAL_OVERVIEW_SYMBOLS = [
    ("commodity", "黄金",        "hf_GC"),
    ("commodity", "白银",        "hf_SI"),
    ("commodity", "WTI原油",     "hf_CL"),
    ("futures",   "标普500",     "hf_ES"),
    ("futures",   "纳斯达克100", "hf_NQ"),
    ("futures",   "日经225",     "hf_NK"),
]
_GLOBAL_OVERVIEW_CACHE: dict = {"ts": 0.0, "data": []}

_REMOTE_FRESHNESS_SCRIPT = r'''
import sqlite3, json, os
cands = [
    "/home/ubuntu/arbtest/database/arb_master.db",
    os.path.expanduser("~/arbtest/database/arb_master.db"),
    "/home/ubuntu/arbtest/ArbDashboard/../database/arb_master.db",
]
db = None
for c in cands:
    if c and os.path.exists(c):
        db = c
        break
out = {}
try:
    if not db:
        out["_error"] = "ARM DB not found"
    else:
        con = sqlite3.connect(db); cur = con.cursor()
        def mx(s):
            try:
                cur.execute(s); r = cur.fetchone(); return r[0] if r else None
            except Exception:
                return None
        out["lof_price"] = mx("SELECT MAX(date) FROM unified_fund_history")
        out["lof_nav"] = mx("SELECT MAX(nav_date) FROM unified_fund_history")
        out["static_val"] = mx("SELECT MAX(date) FROM unified_fund_history WHERE static_val IS NOT NULL")
        out["us_etf"] = mx("SELECT MAX(date) FROM usa_etf_daily_prices")
        out["fx_mid"] = mx("SELECT MAX(date) FROM exchange_rate")
        out["fx_spot"] = mx("SELECT MAX(updated_at) FROM exchange_rate WHERE usd_cny_spot IS NOT NULL")
        out["futures"] = mx("SELECT MAX(date) FROM futures_daily")
        out["fund_factors"] = mx("SELECT MAX(date) FROM fund_daily_factors")
        out["index_hist"] = mx("SELECT MAX(date) FROM index_history")
        # [2026-11-10 东哥拍板 / 2026-11-21 修正] 补 oil7 源；键名不变（前端契约），名单改为真实季报篮子：
        #   oil7 = 三原油基金季报篮子各标的最新日的最小值；任一缺失 → '0000-00-00' → 整行报缺失。
        #   旧硬编码 {CRUD,BRNT,03175,SLV,OILUSA,1671,1699} 抄自 ARM sampler 的「VPS 未覆盖 7 只」，
        #   混入白银 SLV（属 164701 汇添富贵金属 / 160216 国泰大宗商品，不在任何原油基金持仓），
        #   却漏掉真正的持仓腿 USO/OILK/BNO/DBO ⇒ 红灯误报 + 真实缺口漏报（11-21 实证）。
        #   临时锁 2026Q2（东哥 11-21 定；Q3 数据另路在补，入库后只改 _OIL_PERIOD 一处即可）。
        _OIL_PERIOD = "2026Q2"
        _OIL_ALIAS = {"BRNG": "BRNT", "BNQA": "BRNT"}  # 币种份额按 BRNT USD 价折算（同 holding_service）
        try:
            cur.execute("SELECT DISTINCT symbol FROM fund_report_holdings "
                        "WHERE fund_code IN ('160723','161129','501018') AND report_period=? "
                        "AND symbol IS NOT NULL", (_OIL_PERIOD,))
            _oil_syms = sorted({_OIL_ALIAS.get(str(r[0]).strip(), str(r[0]).strip())
                                for r in cur.fetchall() if r[0]})
        except Exception:
            _oil_syms = []
        if not _oil_syms:
            _oil_syms = ["CRUD", "BRNT", "USO", "OILK", "BNO", "DBO"]
        out["oil7_symbols"] = _oil_syms
        # 用 Python 侧 min（不依赖 VALUES 相关子查询，ARM 旧版 sqlite 执行该 SQL 会静默异常返回 None）
        _oil_maxes = [mx("SELECT MAX(date) FROM usa_etf_daily_prices WHERE symbol='%s'" % s) for s in _oil_syms]
        out["oil7"] = min([m if m else "0000-00-00" for m in _oil_maxes])
        out["cl_freeze"] = mx("SELECT MAX(trade_date) FROM futures_freeze_prices")
        # [2026-12-06 东哥拍板] Brent 独立线冻点（brent_freeze_sampler，11-30 起采，全年保留）。
        #   独立表 brent_freeze_prices，绝不与 futures_freeze_prices 混；表不存在时 mx 返回 None。
        out["brent_freeze"] = mx("SELECT MAX(trade_date) FROM brent_freeze_prices")
        out["eu_futures"] = mx("SELECT MAX(trade_date) FROM eu_futures_quotes")
        out["shares"] = mx("SELECT MAX(date) FROM unified_fund_history WHERE shares IS NOT NULL")
        # [2026-11-10 东哥拍板] 补 2 类 VPS 采集项（与前端 SOURCE_ORDER / docs/100_2 §十二 同口径）：
        #   etf_nav        = 美股ETF净值(雅虎/Invesco)，step5c 写入 usa_etf_daily_prices.netvalue（N225 已剔除）
        #   purchase_status = 申赎状态，落独立表 fund_purchase_status（ufh.purchase_status 列恒空，勿取）
        out["etf_nav"] = mx("SELECT MAX(date) FROM usa_etf_daily_prices WHERE netvalue IS NOT NULL")
        out["purchase_status"] = mx("SELECT MAX(date(updated_at)) FROM fund_purchase_status")
        # [2026-11-10 修复] access_sync_status.sync_date 实为复合串(如 TOPIX_2026-11-09/N225_2026-11-09)，
        # MAX(sync_date) 取到的是字符串而非日期，前端 new Date() 解析失败→误判「缺失」。
        # 改用真实的最后同步时间戳 MAX(sync_time)，再拆出 日期/时间 两部分。
        # [2026-11-10 修复] access_sync_status.sync_time 混存两种格式：
        #   新行=完整时间戳 'YYYY-MM-DD HH:MM:SS'；旧垃圾行=仅时间 'HH:MM:SS'(如 2026-06-06 那行)。
        # 旧 MAX(sync_time) 走字典序，'23:24:21' > '2026-...' ⇒ 误取旧值 → 前端 new Date() 解析失败误标「缺失」。
        # GLOB 的 '_' 是字面下划线(非通配)，故不能靠 SQL 过滤；改用 Python 侧判定：
        #   仅取长度≥19 且第5/8位是'-'、第11位是空格 的「YYYY-MM-DD HH:MM:SS」真实时间戳，再 max，拆日期/时间。
        cur.execute("SELECT sync_time FROM access_sync_status")
        _st_times = []
        for (_st_row,) in cur.fetchall():
            if _st_row and len(_st_row) >= 19 and _st_row[4] == '-' and _st_row[7] == '-' and _st_row[10] == ' ':
                _st_times.append(_st_row)
        _st = max(_st_times) if _st_times else None
        out["vps_sync_date"] = _st[:10] if _st else None
        out["vps_sync_time"] = _st[11:] if (_st and len(_st) > 10) else None
        # [AI-2026-11-11 东哥拍板] 两端估值对齐三层判据（唯一手册 100_7 §7.15）。
        #   ① 配置签名 = unified_fund_list 关键列 hash（根因层：两端 52/52 只曾系统性漂移）
        #   ② 代码集合 = 最新估值日两端各有哪些 fund_code（症状层：能定位差哪只）
        #   ③ 行数/日期 = COUNT(*) + MAX(date)
        # 纯只读，绝不写库；派生值不搬运，本机计算能力保留（下单时刻估值必须本地算）。
        # ⚠️ 与 _build_freshness_report() 内同名块必须逐字同步，否则 H5 缺键 ⇒ 前端误判「部分缺失」。
        import hashlib
        out["holding_static_val"] = mx("SELECT MAX(date) FROM unified_fund_history WHERE holding_static_val IS NOT NULL")
        def _coverage(col, d):
            if not d:
                return 0, []
            try:
                cur.execute("SELECT COUNT(*), GROUP_CONCAT(fund_code) FROM unified_fund_history "
                            "WHERE date=? AND %s IS NOT NULL" % col, (d,))
                r = cur.fetchone()
                codes = sorted(x for x in (r[1] or "").split(",") if x) if r else []
                return (r[0] if r else 0), codes
            except Exception:
                return 0, []
        out["static_val_count"], out["static_val_codes"] = _coverage("static_val", out.get("static_val"))
        out["hsv_count"], out["hsv_codes"] = _coverage("holding_static_val", out.get("holding_static_val"))
        try:
            cur.execute("SELECT fund_code, category, related_index, pos_ratio, data_source, paused, idx_code "
                        "FROM unified_fund_list ORDER BY fund_code")
            _fl = [[("" if v is None else str(v)) for v in row] for row in cur.fetchall()]
            out["fund_list_count"] = len(_fl)
            out["fund_list_sig"] = hashlib.sha256(json.dumps(_fl, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
        except Exception:
            out["fund_list_count"] = None
            out["fund_list_sig"] = None
        # [2026-11-22] ETF arb 采集表新鲜度（ARM 侧，与 _build_freshness_report 逐字同步）。
        def _etf_max_date(expr):
            try:
                cur.execute(expr); r = cur.fetchone(); v = r[0] if r else None
                if not v: return None
                s = str(v)
                if len(s) == 8 and s.isdigit(): return "%s-%s-%s" % (s[:4], s[4:6], s[6:])
                return s[:10]
            except Exception:
                return None
        out["etf_pcf_snapshot"] = _etf_max_date("SELECT MAX(trade_date) FROM pcf_snapshot")
        out["etf_pcf_component"] = _etf_max_date("SELECT MAX(trade_date) FROM pcf_component")
        out["etf_iopv_point"] = _etf_max_date("SELECT MAX(trade_date) FROM iopv_point")
        out["etf_iopv_close"] = _etf_max_date("SELECT MAX(trade_date) FROM iopv_close")
        out["etf_iopv_verify"] = _etf_max_date("SELECT MAX(trade_date) FROM iopv_verify")
        out["etf_fx_rate"] = _etf_max_date("SELECT MAX(rate_date) FROM fx_rate")
        out["etf_lcu_nav"] = _etf_max_date("SELECT MAX(date) FROM lcu_nav_history")
        out["etf_holding_checks"] = _etf_max_date("SELECT MAX(verified_at) FROM etf_holding_checks")
        con.close()
except Exception as e:
    out["_error"] = str(e)
print(json.dumps(out))
'''

@router.get("/api/dashboard")
async def get_dashboard(watchlist: str = None, category: str = None):
    """Unified dashboard data for both LOF and JSL
    Reads a background snapshot so UI polling never performs slow valuation
    work inline.
    """
    try:
        import traceback
        requested_watchlist = [code.strip() for code in watchlist.split(',') if code.strip()] if watchlist else None
        snapshot = get_container().dashboard_snapshot_service.get_snapshot(
            watchlist=requested_watchlist,
            category=category,
        )
        return {
            "status": "ok",
            "data": snapshot.get("data", []),
            "updated_at": snapshot.get("updated_at"),
            "stale": snapshot.get("stale", False),
            "source_status": snapshot.get("source_status", {}),
            "compute_ms": snapshot.get("compute_ms", 0),
            "error": snapshot.get("error"),
        }
    except Exception as e:
        msg = f"Dashboard API Error: {e}"
        logger.error(msg)
        logger.error(traceback.format_exc())  # 添加详细堆栈跟踪
        system_status.add_milestone("ERROR", msg)
        return JSONResponse(status_code=500, content={"status": "error", "message": msg})


@router.post("/api/dashboard/refresh")
async def refresh_dashboard_snapshot():
    """[2026-12-15] 运维：强制重建主看板全量快照（异步 to_thread，不阻塞事件循环）。

    用途：盘后快照循环处于 idle（只在 DB 有新净值/期货结算时才重建），若后台服务在
    行情源就绪之前生成了首屏快照（如重启后富途尚未手动重连），快照会定格在空值。
    连上行情源后调本端点重建一次即可。不改任何估值口径，只重跑既有 refresh_once。
    """
    try:
        svc = get_container().dashboard_snapshot_service
        snap = await svc.refresh_once('_all', None, None)
        return {
            "status": "ok",
            "updated_at": snap.get("updated_at"),
            "compute_ms": snap.get("compute_ms"),
            "funds": len(snap.get("data") or []),
        }
    except Exception as e:
        logger.error(f"[dashboard refresh] 重建失败: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@router.get("/api/status")
async def get_status():
    """运维状态接口（东哥专用，不改东京程序）。
    返回：运行模式、估值快照时间、各行情源健康、上次推送东京时间、运行时长。
    用途：直接 curl <本机或ARM>:8000/api/status 即可知行情从哪来、新不新、对不对。
    """
    try:
        snapshot = get_container().dashboard_snapshot_service.get_snapshot()
        sources = snapshot.get("source_status", {}) or {}
        # 方案甲：ARM 部署目录的 .last_push 记录上次推送东京时间（本地主程序无此文件则为 None）
        last_push = None
        for cand in [
            os.path.expanduser("~/arbtest/deploy/.last_push"),
            os.path.join(get_container().repo_root, "deploy", ".last_push"),
        ]:
            try:
                if os.path.exists(cand):
                    with open(cand) as fh:
                        last_push = fh.read().strip()
                    break
            except Exception as e:
                silent_failures.note('api.dashboard.get_status', e)
        return {
            "status": "ok",
            "mode": "get_container().dashboard_mode" if get_container().dashboard_mode else "full",
            "dashboard_updated_at": snapshot.get("updated_at"),
            "stale": snapshot.get("stale", False),
            "sources": sources,
            "last_push_to_tokyo": last_push,
            "uptime_seconds": int(time.time() - get_container().start_time),
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@router.get("/api/system/warnings")
def get_warnings():
    """主看板右上角降级提示（东哥 2026-12-07 要求）。

    为什么用普通 def 而不是 async def：里面有一次 IB 端口探活（最长 0.3s，30s TTL 缓存），
    放 async 里会阻塞事件循环，拖慢同一个后端上的所有看板轮询。sync 定义走线程池，无此问题。

    返回 warnings 是**后端权威**的「现在哪一路降级了、降级成什么」，
    前端只负责按 short 渲染 chip、按 text 显示 tooltip，一律不在前端猜源。
    """
    try:
        from services import degrade_notice
        return {"status": "ok", "data": degrade_notice.collect(get_container())}
    except Exception as e:
        logger.warning(f"Warnings API Error: {e}")
        return {"status": "error", "message": str(e), "data": {"warnings": []}}


@router.get("/api/market/overview")
async def get_market():
    try:
        data = get_container().fund_service.get_market_overview(market_data_service=get_container().market_data_service)
        return {"status": "ok", "data": data}
    except Exception as e:
        logger.error(f"Market Overview Error: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/market/global-overview")
async def get_global_overview():
    import asyncio
    import requests as _requests
    now = time.time()
    if _GLOBAL_OVERVIEW_CACHE["data"] and now - _GLOBAL_OVERVIEW_CACHE["ts"] < 60:
        return {"status": "ok", "data": _GLOBAL_OVERVIEW_CACHE["data"]}
    symbols = ",".join(s for _, _, s in _GLOBAL_OVERVIEW_SYMBOLS)
    def _fetch():
        resp = _requests.get(
            f"http://hq.sinajs.cn/list={symbols}",
            headers={"Referer": "https://finance.sina.com.cn/"},
            timeout=8, proxies={"http": None, "https": None},
        )
        resp.encoding = "gbk"
        return resp.text
    try:
        text = await asyncio.to_thread(_fetch)
        raw: dict = {}
        for line in text.strip().split("\n"):
            if "=" not in line or '"' not in line:
                continue
            # [AI-2026-10-06 修] 行形如 var hq_str_hf_GC="..."；按"_"切[-1]只会得到"GC"，
            # 必须按 hq_str_ 前缀切，键才是完整的 hf_GC（修复后首版解析全空 bug）
            key = line.split("=")[0].split("hq_str_")[-1].strip()
            raw[key] = line.split('"')[1].split(",")
        items = []
        for group, name, sym in _GLOBAL_OVERVIEW_SYMBOLS:
            parts = raw.get(sym) or []
            # hf_ 字段（新浪外盘期货）：parts[0]=最新价，parts[7]=昨结算 → 涨跌幅基准
            if len(parts) < 8:
                continue
            try:
                price = float(parts[0])
                base = float(parts[7])
            except (ValueError, TypeError):
                continue
            if price <= 0 or base <= 0:
                continue
            items.append({
                "group": group,
                "name": name,
                "symbol": sym,
                # [AI-2026-10-08 东哥需求] 合约根代码（GC/SI/CL/ES/NQ/NK），前端在名称后跟一个灰色小字
                "code": sym.replace("hf_", ""),
                "price": price,
                "change_pct": round((price / base - 1) * 100, 2),
            })
        if items:
            _GLOBAL_OVERVIEW_CACHE.update(ts=now, data=items)
    except Exception as e:
        logger.error(f"global-overview 抓取失败（回退旧缓存）: {e}")
    return {"status": "ok", "data": _GLOBAL_OVERVIEW_CACHE["data"]}


@router.get("/api/system/milestones")
async def get_system_milestones():
    """获取系统运行里程碑日志"""
    return {"status": "ok", "data": system_status.get_milestones()}


def _build_freshness_report(db_path: str) -> dict:
    """读取单个库各数据源最新日期。缺失/异常字段返回 None（绝不兜底）。"""
    import sqlite3
    out = {}
    try:
        con = sqlite3.connect(db_path); cur = con.cursor()
        def mx(s):
            try:
                cur.execute(s); r = cur.fetchone(); return r[0] if r else None
            except Exception:
                return None
        out["lof_price"] = mx("SELECT MAX(date) FROM unified_fund_history")
        out["lof_nav"] = mx("SELECT MAX(nav_date) FROM unified_fund_history")
        out["static_val"] = mx("SELECT MAX(date) FROM unified_fund_history WHERE static_val IS NOT NULL")
        out["us_etf"] = mx("SELECT MAX(date) FROM usa_etf_daily_prices")
        out["fx_mid"] = mx("SELECT MAX(date) FROM exchange_rate")
        out["fx_spot"] = mx("SELECT MAX(updated_at) FROM exchange_rate WHERE usd_cny_spot IS NOT NULL")
        out["futures"] = mx("SELECT MAX(date) FROM futures_daily")
        out["fund_factors"] = mx("SELECT MAX(date) FROM fund_daily_factors")
        out["index_hist"] = mx("SELECT MAX(date) FROM index_history")
        # [2026-11-10 东哥拍板 / 2026-11-21 修正] 补 oil7 源；键名不变（前端契约），名单改为真实季报篮子：
        #   oil7 = 三原油基金季报篮子各标的最新日的最小值；任一缺失 → '0000-00-00' → 整行报缺失。
        #   旧硬编码 {CRUD,BRNT,03175,SLV,OILUSA,1671,1699} 抄自 ARM sampler 的「VPS 未覆盖 7 只」，
        #   混入白银 SLV（属 164701 汇添富贵金属 / 160216 国泰大宗商品，不在任何原油基金持仓），
        #   却漏掉真正的持仓腿 USO/OILK/BNO/DBO ⇒ 红灯误报 + 真实缺口漏报（11-21 实证）。
        #   临时锁 2026Q2（东哥 11-21 定；Q3 数据另路在补，入库后只改 _OIL_PERIOD 一处即可）。
        _OIL_PERIOD = "2026Q2"
        _OIL_ALIAS = {"BRNG": "BRNT", "BNQA": "BRNT"}  # 币种份额按 BRNT USD 价折算（同 holding_service）
        try:
            cur.execute("SELECT DISTINCT symbol FROM fund_report_holdings "
                        "WHERE fund_code IN ('160723','161129','501018') AND report_period=? "
                        "AND symbol IS NOT NULL", (_OIL_PERIOD,))
            _oil_syms = sorted({_OIL_ALIAS.get(str(r[0]).strip(), str(r[0]).strip())
                                for r in cur.fetchall() if r[0]})
        except Exception:
            _oil_syms = []
        if not _oil_syms:
            _oil_syms = ["CRUD", "BRNT", "USO", "OILK", "BNO", "DBO"]
        out["oil7_symbols"] = _oil_syms
        # 用 Python 侧 min（不依赖 VALUES 相关子查询，ARM 旧版 sqlite 执行该 SQL 会静默异常返回 None）
        _oil_maxes = [mx("SELECT MAX(date) FROM usa_etf_daily_prices WHERE symbol='%s'" % s) for s in _oil_syms]
        out["oil7"] = min([m if m else "0000-00-00" for m in _oil_maxes])
        out["cl_freeze"] = mx("SELECT MAX(trade_date) FROM futures_freeze_prices")
        # [2026-12-06 东哥拍板] Brent 独立线冻点（brent_freeze_sampler，11-30 起采，全年保留）。
        #   独立表 brent_freeze_prices，绝不与 futures_freeze_prices 混；表不存在时 mx 返回 None。
        out["brent_freeze"] = mx("SELECT MAX(trade_date) FROM brent_freeze_prices")
        out["eu_futures"] = mx("SELECT MAX(trade_date) FROM eu_futures_quotes")
        out["shares"] = mx("SELECT MAX(date) FROM unified_fund_history WHERE shares IS NOT NULL")
        # [2026-11-10 东哥拍板] 补 2 类 VPS 采集项（与前端 SOURCE_ORDER / docs/100_2 §十二 同口径）：
        #   etf_nav        = 美股ETF净值(雅虎/Invesco)，step5c 写入 usa_etf_daily_prices.netvalue（N225 已剔除）
        #   purchase_status = 申赎状态，落独立表 fund_purchase_status（ufh.purchase_status 列恒空，勿取）
        out["etf_nav"] = mx("SELECT MAX(date) FROM usa_etf_daily_prices WHERE netvalue IS NOT NULL")
        out["purchase_status"] = mx("SELECT MAX(date(updated_at)) FROM fund_purchase_status")
        # [2026-11-10 修复] access_sync_status.sync_date 实为复合串(如 TOPIX_2026-11-09/N225_2026-11-09)，
        # MAX(sync_date) 取到的是字符串而非日期，前端 new Date() 解析失败→误判「缺失」。
        # 改用真实的最后同步时间戳 MAX(sync_time)，再拆出 日期/时间 两部分。
        # [2026-11-10 修复] access_sync_status.sync_time 混存两种格式：
        #   新行=完整时间戳 'YYYY-MM-DD HH:MM:SS'；旧垃圾行=仅时间 'HH:MM:SS'(如 2026-06-06 那行)。
        # 旧 MAX(sync_time) 走字典序，'23:24:21' > '2026-...' ⇒ 误取旧值 → 前端 new Date() 解析失败误标「缺失」。
        # GLOB 的 '_' 是字面下划线(非通配)，故不能靠 SQL 过滤；改用 Python 侧判定：
        #   仅取长度≥19 且第5/8位是'-'、第11位是空格 的「YYYY-MM-DD HH:MM:SS」真实时间戳，再 max，拆日期/时间。
        cur.execute("SELECT sync_time FROM access_sync_status")
        _st_times = []
        for (_st_row,) in cur.fetchall():
            if _st_row and len(_st_row) >= 19 and _st_row[4] == '-' and _st_row[7] == '-' and _st_row[10] == ' ':
                _st_times.append(_st_row)
        _st = max(_st_times) if _st_times else None
        out["vps_sync_date"] = _st[:10] if _st else None
        out["vps_sync_time"] = _st[11:] if (_st and len(_st) > 10) else None
        # [AI-2026-11-11 东哥拍板] 两端估值对齐三层判据（唯一手册 100_7 §7.15）。
        #   ① 配置签名 = unified_fund_list 关键列 hash（根因层：两端 52/52 只曾系统性漂移）
        #   ② 代码集合 = 最新估值日两端各有哪些 fund_code（症状层：能定位差哪只）
        #   ③ 行数/日期 = COUNT(*) + MAX(date)
        # 纯只读，绝不写库；派生值不搬运，本机计算能力保留（下单时刻估值必须本地算）。
        # ⚠️ 与 _REMOTE_FRESHNESS_SCRIPT 内同名块必须逐字同步，否则 H5 缺键 ⇒ 前端误判「部分缺失」。
        import hashlib
        out["holding_static_val"] = mx("SELECT MAX(date) FROM unified_fund_history WHERE holding_static_val IS NOT NULL")
        def _coverage(col, d):
            if not d:
                return 0, []
            try:
                cur.execute("SELECT COUNT(*), GROUP_CONCAT(fund_code) FROM unified_fund_history "
                            "WHERE date=? AND %s IS NOT NULL" % col, (d,))
                r = cur.fetchone()
                codes = sorted(x for x in (r[1] or "").split(",") if x) if r else []
                return (r[0] if r else 0), codes
            except Exception:
                return 0, []
        out["static_val_count"], out["static_val_codes"] = _coverage("static_val", out.get("static_val"))
        out["hsv_count"], out["hsv_codes"] = _coverage("holding_static_val", out.get("holding_static_val"))
        try:
            cur.execute("SELECT fund_code, category, related_index, pos_ratio, data_source, paused, idx_code "
                        "FROM unified_fund_list ORDER BY fund_code")
            _fl = [[("" if v is None else str(v)) for v in row] for row in cur.fetchall()]
            out["fund_list_count"] = len(_fl)
            out["fund_list_sig"] = hashlib.sha256(json.dumps(_fl, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
        except Exception:
            out["fund_list_count"] = None
            out["fund_list_sig"] = None
        # [2026-11-22 东哥拍板] ETF arb 采集表新鲜度（本机侧，与 _REMOTE_FRESHNESS_SCRIPT 逐字同步）。
        def _etf_max_date(expr):
            try:
                cur.execute(expr); r = cur.fetchone(); v = r[0] if r else None
                if not v: return None
                s = str(v)
                if len(s) == 8 and s.isdigit(): return "%s-%s-%s" % (s[:4], s[4:6], s[6:])
                return s[:10]
            except Exception:
                return None
        out["etf_pcf_snapshot"] = _etf_max_date("SELECT MAX(trade_date) FROM pcf_snapshot")
        out["etf_pcf_component"] = _etf_max_date("SELECT MAX(trade_date) FROM pcf_component")
        out["etf_iopv_point"] = _etf_max_date("SELECT MAX(trade_date) FROM iopv_point")
        out["etf_iopv_close"] = _etf_max_date("SELECT MAX(trade_date) FROM iopv_close")
        out["etf_iopv_verify"] = _etf_max_date("SELECT MAX(trade_date) FROM iopv_verify")
        out["etf_fx_rate"] = _etf_max_date("SELECT MAX(rate_date) FROM fx_rate")
        out["etf_lcu_nav"] = _etf_max_date("SELECT MAX(date) FROM lcu_nav_history")
        out["etf_holding_checks"] = _etf_max_date("SELECT MAX(verified_at) FROM etf_holding_checks")
        con.close()
    except Exception as e:
        out["_error"] = str(e)
    return out


def _fetch_h5_report_via_ssh() -> tuple:
    """通过 ssh arm 查询 ARM(H5) 库。返回 (report_dict_or_None, error_or_None)。

    [AI-2026-11-11 根因修复] 原实现把 _REMOTE_FRESHNESS_SCRIPT 先写进
    tempfile.NamedTemporaryFile("w")、再 stdin=open(tmp, "r") 喂给 ssh。中文 Windows 下
    "w" 按系统 locale(GBK) 编码：脚本注释含 '⇒'(U+21D2) 时**写文件这一步就抛**
    UnicodeEncodeError ⇒ h5 恒为 null ⇒ 后台维护整列显「部分缺失」，而 ARM 数据其实一条没缺
    （接口 h5_error 里正是那条 GBK 报错）。读侧 open(tmp,"r") 同样按 GBK 解码，是第二个隐患。

    第一性原理：脚本本就该以 UTF-8 字节流直接进 ssh stdin，落临时文件是多余环节。
    改为 input=<str> + encoding="utf-8"（subprocess 按该编码写 stdin），与本文件
    _arm_api_via_ssh() 已验证过的正确做法一致；同时不再留临时文件。
    """
    cmd = 'ssh -o ConnectTimeout=8 -o StrictHostKeyChecking=no -o BatchMode=yes arm "python3 -"'
    last_err = None
    for attempt in range(3):  # 最多 3 次，任一次成功即返回；失败间隔 1s 再试
        try:
            proc = subprocess.run(cmd, shell=True, input=_REMOTE_FRESHNESS_SCRIPT,
                                  capture_output=True, encoding="utf-8", errors="replace", timeout=25)
            if proc.returncode == 0 and (proc.stdout or "").strip():
                report = json.loads((proc.stdout or "").strip().splitlines()[-1])
                get_container().h5_report_cache["report"] = report
                get_container().h5_report_cache["fetched_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                get_container().h5_report_cache["stale"] = False
                return report, None
            last_err = (proc.stderr or proc.stdout or "no output").strip()[:400]
        except subprocess.TimeoutExpired:
            last_err = "SSH 超时（arm 不可达 / 网络中断 / 不在可访问 arm 的网络）"
        except Exception as e:
            last_err = str(e)[:400]
        if attempt < 2:
            time.sleep(1)

    # 三次全失败：回退最近一次成功快照（绝不返回 None 让整列塌掉），但打 stale 标记不假装新鲜
    cached = get_container().h5_report_cache.get("report")
    if cached is not None:
        stale = dict(cached)
        stale["h5_stale"] = True
        stale["h5_stale_at"] = get_container().h5_report_cache.get("fetched_at")
        stale["h5_error"] = last_err
        return stale, last_err
    return None, last_err


@router.get("/api/system/maintenance-report")
async def get_maintenance_report():
    """后台维护：本地 vs H5(ARM) 各数据源最新日期 + 程序健康。供前端「后台维护」页使用。"""
    try:
        local = _build_freshness_report(get_container().root_db_path)
        if _is_arm():
            # [AI-2026-11-11 东哥拍板] ARM 自身即 H5 权威源。原实现无条件 ssh arm，在 ARM 上
            # 会连自己（arm 只是本机 Windows ~/.ssh/config 别名，ARM 无此解析）⇒ h5=null ⇒
            # 维护页整列「部分缺失」。此时 local 与 h5 本就是同一个库，直接复用，不再发 SSH。
            h5, h5_error = dict(local), None
        else:
            h5, h5_error = await asyncio.to_thread(_fetch_h5_report_via_ssh)
        # [AI-2026-11-11 东哥拍板] 两端估值「对齐机制」：不再只看 MAX(date)。
        # static_val 两端各算一遍是设计（本机下单时刻必须能本地算），不能靠搬值抹平差异；
        # 收敛 = 让差异可见、可定位到具体基金、并能追到配置根因。
        #   static_val / holding_static_val 各自按「最新估值日的基金代码集合」比差集，
        #   清单配置按签名比对；任何一侧缺数据都只报差异，绝不补默认值。
        alignment = None
        if h5:
            def _diff(a, b):
                sa, sb = set(a or []), set(b or [])
                return sorted(sa - sb), sorted(sb - sa)
            _sv_l, _sv_h = _diff(local.get("static_val_codes"), h5.get("static_val_codes"))
            _hsv_l, _hsv_h = _diff(local.get("hsv_codes"), h5.get("hsv_codes"))
            alignment = {
                "fund_list": ("一致" if local.get("fund_list_sig")
                              and local.get("fund_list_sig") == h5.get("fund_list_sig") else "漂移"),
                "fund_list_count_local": local.get("fund_list_count"),
                "fund_list_count_h5": h5.get("fund_list_count"),
                "static_val": {
                    "local_count": local.get("static_val_count", 0),
                    "h5_count": h5.get("static_val_count", 0),
                    "local_only": _sv_l, "h5_only": _sv_h,
                },
                "hsv": {
                    "local_count": local.get("hsv_count", 0),
                    "h5_count": h5.get("hsv_count", 0),
                    "local_only": _hsv_l, "h5_only": _hsv_h,
                },
            }
        return {
            "status": "ok",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "today": datetime.now().strftime("%Y-%m-%d"),
            "local_db": get_container().root_db_path,
            "uptime_seconds": int(time.time() - get_container().start_time),
            "local": local,
            "h5": h5,
            "h5_error": h5_error,
            # [2026-12-06 A方案] 缓存回退标记：h5 有值但非本次实拉（SSH 全失败回退快照）。
            #   True 时前端应提示「ARM 暂不可达，显示 HH:MM:SS 快照」，不可当实时值看待。
            "h5_stale": bool(h5 and h5.get("h5_stale")),
            "h5_stale_at": h5.get("h5_stale_at") if h5 else None,
            "alignment": alignment,
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

