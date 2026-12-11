from datetime import datetime
import json
import logging
import os
import sqlite3
from fastapi import APIRouter, Body, File, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from core.container import get_container
from services.runtime_helpers import sync_config_to_db as _sync_config_to_db

logger = logging.getLogger("ArbTest")
router = APIRouter()

_BOND_MOVED = {"status": "moved", "message": "债券/货币 ETF（现金管理）估值已迁至 ETFarb（2026-09-18），LOFarb 侧接口停用"}

@router.get("/api/bond/bp-data")
async def get_bp_data(date: str = None):
    """[已停用] 国开债 BP 数据 → 见 ETFarb"""
    return _BOND_MOVED


@router.post("/api/bond/bp-data")
async def save_bp_data(request: Request):
    """[已停用] 保存国开债 BP 数据 → 见 ETFarb"""
    return _BOND_MOVED


@router.post("/api/bond/bp-override")
async def set_bp_override(request: Request):
    """[已停用] 511520 手动 BP 覆盖 → 见 ETFarb"""
    return _BOND_MOVED


@router.get("/api/bond/bp-override")
async def get_bp_override(code: str = "511520"):
    """[已停用] 读取手动 BP 覆盖 → 见 ETFarb"""
    return _BOND_MOVED


@router.post("/api/bond/bp-override/clear")
async def clear_bp_override(request: Request):
    """[已停用] 清除手动 BP 覆盖 → 见 ETFarb"""
    return _BOND_MOVED


@router.get("/api/config/funds")
async def get_all_fund_configs():
    """获取全部基金配置（DB 组装；lof_config.yaml 已于 2026-12-11 删除）"""
    cfg = get_container().config_manager_service.load_config()
    return {"status": "ok", "data": cfg.get('funds', [])}




@router.post("/api/config/funds/upsert")
async def upsert_fund_config(request: Request):
    """新增或修改基金配置，并自动同步数据库"""
    data = await request.json()
    success = get_container().config_manager_service.upsert_fund_config(data)
    if success:
        _sync_config_to_db()
    return {"status": "ok" if success else "error"}


@router.delete("/api/config/funds/{code}")
async def delete_fund_config(code: str):
    """从 YAML 中删除基金，并自动同步数据库"""
    success = get_container().config_manager_service.delete_fund_config(code)
    if success:
        _sync_config_to_db()
    return {"status": "ok" if success else "error"}


@router.get("/api/config/funds/export")
async def export_fund_config():
    """[已停用] 原导出 YAML；YAML 已删除，本接口会返回错误提示"""
    from fastapi.responses import Response
    try:
        yaml_content = get_container().config_manager_service.export_config()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"lof_config_{ts}.yaml"
        return Response(
            content=yaml_content,
            media_type="application/x-yaml",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )
    except Exception as e:
        logger.error(f"导出 YAML 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/api/config/funds/import")
async def import_fund_config(file: UploadFile = File(...)):
    """从上传的 YAML 文件导入基金配置，并自动同步数据库"""
    try:
        content = await file.read()
        yaml_text = content.decode('utf-8')
        get_container().config_manager_service.import_config(yaml_text)
        _sync_config_to_db()
        return {"status": "ok", "message": "导入成功，旧配置已备份为 .bak"}
    except Exception as e:
        logger.error(f"导入 YAML 失败: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/watchlist")
def get_watchlist():
    import sqlite3
    try:
        conn = sqlite3.connect(get_container().root_db_path, timeout=30)
        rows = conn.execute(
            "SELECT fund_code, fund_name, category, added_date, notes FROM fund_watchlist ORDER BY added_date, fund_code"
        ).fetchall()
        conn.close()
        return {"status": "ok", "data": [
            {"fund_code": r[0], "fund_name": r[1], "category": r[2], "added_date": r[3], "notes": r[4]}
            for r in rows
        ]}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/watchlist")
async def add_watchlist(request: Request):
    import sqlite3
    try:
        data = await request.json()
        code = (data.get("fund_code") or "").strip()
        if not (code and code.isdigit() and len(code) == 6):
            return {"status": "error", "message": "fund_code 非法（需 6 位数字）"}
        conn = sqlite3.connect(get_container().root_db_path, timeout=30)
        conn.execute(
            "INSERT OR REPLACE INTO fund_watchlist (fund_code, fund_name, category, added_date, notes) VALUES (?,?,?,?,?)",
            (code, data.get("fund_name") or "", data.get("category") or "",
             data.get("added_date") or datetime.now().strftime("%Y-%m-%d"), data.get("notes") or ""))
        conn.commit()
        conn.close()
        return {"status": "ok", "fund_code": code}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.delete("/api/watchlist/{code}")
def delete_watchlist(code: str):
    import sqlite3
    if not (code and code.isdigit() and len(code) == 6):
        return {"status": "error", "message": "code 非法（需 6 位数字）"}
    try:
        conn = sqlite3.connect(get_container().root_db_path, timeout=30)
        conn.execute("DELETE FROM fund_watchlist WHERE fund_code=?", (code,))
        conn.commit()
        conn.close()
        return {"status": "ok", "fund_code": code}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/config/categories")
# [AI-2026-09-02] 改为同步 def：FastAPI 会自动把它丢进线程池执行，
# 同步 SQLite 调用因此永远不会阻塞 asyncio 事件循环（原 async def 会堵住整个 uvicorn）。
def get_fund_categories():
    """返回数据库中所有真实存在的基金分类（去重）"""
    try:
        conn = get_container().db._get_conn()
        rows = conn.execute(
            "SELECT DISTINCT category FROM unified_fund_list WHERE category IS NOT NULL AND category != ''"
        ).fetchall()
        conn.close()
        cats = sorted({r[0] for r in rows if r[0]})
        return {"status": "ok", "data": cats}
    except Exception as e:
        logger.error(f"获取基金分类失败: {e}")
        return {"status": "error", "message": str(e)}


# [2026-12-09 东哥定] 原此处有 GET/POST /api/config/ib_core_symbols —— 已删除。
# 那两个端点把「IB 订阅白名单」写回 lof_config.yaml，与「YAML 已淘汰、一切以数据库为准」
# 直接冲突，且 8000/8001 前端均已不再调用（LOFTrader 的「IB 核心套利标的」卡片已于
# 2026-12-09 删除）。现在 IB 订阅池 = SELECT symbol FROM quote_permission WHERE route='IB'
# 由前端「主标的取源」单选直接写库，见 arbcore/config/source_routing.py:get_ib_route_symbols()。


@router.get("/api/config/quote_coverage")
async def get_quote_coverage():
    """行情取源基础数据库：逐只基金判定「该用 IB 还是富途」。

    [2026-12-09 东哥定] 数据全部来自库（unified_fund_list / fund_basket_weights /
    quote_permission / fund_quote_override），口径见 arbcore/config/quote_coverage.py。
    权限实测结果由 arbcore/database/seed_quote_permission.py 灌入 —— 改完 IB 订阅要重跑它。
    """
    from arbcore.config.quote_coverage import build_rows, build_summary, get_matrix
    try:
        rows = build_rows()
        return {
            "status": "ok",
            "data": {
                "rows": rows,
                "summary": build_summary(rows),
                "matrix": get_matrix(),
            },
        }
    except Exception as e:
        logger.error(f"获取行情取源矩阵失败: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}


@router.patch("/api/config/quote_route")
async def patch_quote_route(request: Request):
    """改某只标的的取价通道 —— 前端「主标的取源」单选框的后端。

    body: {"symbol": "GLD", "route": "IB"}      route ∈ IB / FUTU

    [2026-12-09 东哥定] 这一列取代了原来的两个东西：
      · lof_config.yaml 的 `ib_core_symbols` 白名单（已删）
      · market_data_service.USE_FUTU_FOR_US_QUOTES 全局开关（已删）
    为什么要校验 venue：venue 是**实测**能不能拿到（IB 权限事实），route 是**选用**哪条。
    venue='NONE' 的标的（17 只 NASDAQ + TSM）选了 IB 也拿不到价，只会静默落富途，
    与其让人以为"我明明点了 IB"，不如直接拒绝。
    写完立刻让 route 缓存失效，下一轮取价就用上新值，**不用重启 8000**。
    """
    import sqlite3
    from arbcore.database.db_manager import _resolve_db_path
    from arbcore.config.source_routing import invalidate_route_cache

    try:
        data = await request.json()
    except Exception:
        return {"status": "error", "message": "请求体必须是 JSON"}

    sym = str(data.get('symbol') or '').strip().upper()
    route = str(data.get('route') or '').strip().upper()
    if not sym:
        return {"status": "error", "message": "symbol 不能为空"}
    if route not in ('IB', 'FUTU'):
        return {"status": "error", "message": f"route 只能是 IB / FUTU，收到 {route!r}"}

    con = sqlite3.connect(_resolve_db_path(), timeout=15)
    try:
        row = con.execute('SELECT venue, state, exchange FROM quote_permission WHERE symbol=?',
                          (sym,)).fetchone()
        if not row:
            return {"status": "error",
                    "message": f"{sym} 不在 quote_permission 表里，不能直接设取源"}
        venue, state, exchange = row[0], row[1], row[2] or ''
        if route == 'IB' and venue != 'IB':
            return {"status": "error",
                    "message": f"{sym} 实测 IB 无权限（venue={venue}, state={state}），"
                               f"选 IB 也拿不到价；请先买对应交易所行情再重测"}
        con.execute("UPDATE quote_permission SET route=?, "
                    "updated_at=datetime('now','localtime') WHERE symbol=?", (route, sym))
        con.commit()
    finally:
        con.close()

    invalidate_route_cache()
    logger.info(f"[quote_route] {sym} 取源 → {route}（交易所 {exchange or '—'}），缓存已失效")
    return {"status": "ok", "data": {"symbol": sym, "route": route, "exchange": exchange}}


# [2026-12-07 东哥确认后删除] 原此处有 3 个账本端点：#   GET  /api/config/fees/{code}     -> ledger_service.get_fund_fees
#   GET  /api/exchange-rate          -> ledger_service._get_usd_rate
#   POST /api/config/fees/upsert     -> ledger_service.upsert_fund_fee
# 依据：账本功能已整体搬到 8001（LOFTrader），这 3 个端点在 8000 侧零调用——
#   前端 src / dist 均无引用，后端无内部 HTTP 调用；
#   而 8001 的 trading_router 有同名端点且 8001 前端在用（ledgerApi.ts / Ledger.vue）。
#   对应的 services/ledger_service.py（1356 行）已一并删除。


@router.get("/api/config/data_sources")
async def get_data_sources(module: str = "realtime_market"):
    data = get_container().config_service.get_data_sources(module)
    return {"status": "ok", "data": data}


@router.post("/api/config/data_sources/update")
async def update_data_source(request: Request):
    data = await request.json()
    res = get_container().config_service.update_source_config(
        module=data.get('module', 'realtime_market'),
        source_name=data.get('source_name'),
        priority=data.get('priority'),
        is_active=data.get('is_active'),
        config=data.get('config')
    )
    return res


@router.post("/api/config/data_sources/priority")
async def update_priorities(request: Request):
    data = await request.json()
    res = get_container().config_service.update_priorities(
        module=data.get('module', 'realtime_market'),
        priorities=data.get('priorities', [])
    )
    # [2026-08-24] 取消实时行情优先级功能：注释掉引擎重启，避免阻塞事件循环导致请求超时
    # get_container().market_data_service.restart_realtime_engine()
    return res

