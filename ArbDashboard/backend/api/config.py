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
    """获取 lof_config.yaml 中的所有基金配置"""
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
    """导出 lof_config.yaml 为文件下载（带时间戳文件名）"""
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


@router.get("/api/config/ib_core_symbols")
async def get_ib_core_symbols():
    """获取 IB 核心套利标的白名单"""
    from arbcore.config.source_routing import IB_CORE_ARBITRAGE_SYMBOLS
    return {"status": "ok", "data": IB_CORE_ARBITRAGE_SYMBOLS}


@router.post("/api/config/ib_core_symbols")
async def update_ib_core_symbols(request: Request):
    """更新 IB 核心套利标的白名单（写回 lof_config.yaml 持久化，重启不丢）"""
    from arbcore.config.source_routing import IB_CORE_ARBITRAGE_SYMBOLS, SOURCE_SYMBOL_MAP, US_ETF_MAP
    try:
        data = await request.json()
        symbols = data.get('symbols', [])
        
        if not symbols:
            return {"status": "error", "message": "标的列表不能为空"}
        
        # 验证：所有标的必须在 US_ETF_MAP 中
        for sym in symbols:
            if sym not in US_ETF_MAP:
                return {"status": "error", "message": f"标的 {sym} 不在美股 ETF 映射表中"}
        
        # 更新全局变量
        IB_CORE_ARBITRAGE_SYMBOLS.clear()
        IB_CORE_ARBITRAGE_SYMBOLS.extend(symbols)
        
        # 重建 SOURCE_SYMBOL_MAP
        SOURCE_SYMBOL_MAP['IB'] = list(symbols)
        SOURCE_SYMBOL_MAP['IB_CORE_ONLY'] = list(symbols)
        
        # 重新分流：非核心标的归入 FUTU
        for symbol, source in {**US_ETF_MAP}.items():
            if source == 'IB' and symbol not in symbols:
                if symbol not in SOURCE_SYMBOL_MAP['FUTU']:
                    SOURCE_SYMBOL_MAP['FUTU'].append(symbol)
        
        # 去重排序
        for source in SOURCE_SYMBOL_MAP:
            SOURCE_SYMBOL_MAP[source] = sorted(set(SOURCE_SYMBOL_MAP[source]))

        # [AI-2026-08-05] 持久化写回 lof_config.yaml 的 ib_core_symbols，避免重启丢失
        # 仅替换 ib_core_symbols 块内的列表项，保留文件其余部分与注释
        try:
            import os as _os
            _yaml_path = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), '..', '..', 'arbcore', 'config', 'lof_config.yaml'))
            with open(_yaml_path, encoding='utf-8') as _f:
                _lines = _f.readlines()
            _out, _i, _in_block = [], 0, False
            while _i < len(_lines):
                _line = _lines[_i]
                if _line.strip() == 'ib_core_symbols:' or _line.startswith('ib_core_symbols:'):
                    _out.append(_line)
                    _in_block = True
                    _i += 1
                    continue
                if _in_block:
                    if _line.strip().startswith('- '):
                        _i += 1
                        continue  # 跳过旧列表项
                    for _s in symbols:
                        _out.append(f'- {_s}\n')
                    _in_block = False
                _out.append(_line)
                _i += 1
            if _in_block:
                for _s in symbols:
                    _out.append(f'- {_s}\n')
            with open(_yaml_path, 'w', encoding='utf-8') as _f:
                _f.writelines(_out)
            logger.info(f"[AI-2026-08-05] IB核心标的已写回YAML: {symbols}")
        except Exception as _e:
            logger.warning(f"IB核心标的写回YAML失败(仅内存生效): {_e}")

        return {"status": "ok", "message": f"IB 核心标的已更新为 {len(symbols)} 只（已持久化）", "data": symbols}
    except Exception as e:
        logger.error(f"更新 IB 核心标的失败: {e}")
        return {"status": "error", "message": str(e)}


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

