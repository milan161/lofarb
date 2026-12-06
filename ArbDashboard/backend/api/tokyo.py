import json
import logging
import os
import sys
import subprocess
from datetime import datetime
from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse, HTMLResponse
from core.container import get_container
from arbcore.utils.tokyo_client import (
    TOKYO_BASE,
    fetch_tokyo_json as _tokyo_fetch,
    age_minutes as _age_min,
)

logger = logging.getLogger("ArbTest")
router = APIRouter()
H5WEB_DIR = os.path.join(get_container().repo_root, "deploy", "H5web") if False else None


def _h5web_dir():
    return os.path.join(get_container().repo_root, "deploy", "H5web")


def _root_db_path():
    return get_container().root_db_path


def _fund_service():
    return get_container().fund_service

@router.get("/api/tokyo/status")
def tokyo_status():
    """东京 H5 当前对外提供的数据是什么、什么时候生成的、新不新鲜。

    [AI-2026-09-30] 同步 `def`：_tokyo_fetch(fetch_tokyo_json, timeout=20s) 本函数调 2 次
    （最坏 40s），写 async 会焊死单 worker 事件循环 → 交给 FastAPI 丢线程池。
    """
    out = {
        "status": "ok",
        "tokyo_base": TOKYO_BASE,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        d = _tokyo_fetch("fund_data.json")
        tabs = d.get("tabs") or {}
        out["fund_data"] = {
            "ok": True,
            "generated_at": d.get("generated_at"),
            "age_minutes": _age_min(d.get("generated_at")),
            "source": (d.get("meta") or {}).get("source"),
            "tabs": {k: len(v or []) for k, v in tabs.items()},
            "total": sum(len(v or []) for v in tabs.values()),
        }
    except Exception as e:
        out["fund_data"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    try:
        d = _tokyo_fetch("fund_rt.json")
        out["fund_rt"] = {
            "ok": True,
            "generated_at": d.get("generated_at"),
            "age_minutes": _age_min(d.get("generated_at")),
            "count": len(d.get("funds") or []),
            "note": (d.get("meta") or {}).get("note"),
        }
    except Exception as e:
        out["fund_rt"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    try:
        snap = get_container().dashboard_snapshot_service.get_snapshot()
        out["local"] = {
            "updated_at": snap.get("updated_at"),
            "stale": snap.get("stale", False),
            "count": len(snap.get("data") or []),
        }
    except Exception as e:
        out["local"] = {"error": f"{type(e).__name__}: {e}"}
    return out


@router.get("/api/tokyo/diff")
def tokyo_diff(tol: float = 0.5):
    """东京当前数据 vs 本机现算估值，逐只比对。

    [AI-2026-09-30] 同步 `def`：_tokyo_fetch 为同步 HTTP（timeout=20s），同 /api/tokyo/status。

    tol: 静态估值相对偏差阈值(%)，超过则标记 deviate。
    """
    try:
        d = _tokyo_fetch("fund_data.json")
    except Exception as e:
        return JSONResponse(status_code=502, content={
            "status": "error", "message": f"读取东京 fund_data.json 失败: {e}"})

    tokyo = {}
    for cat, items in (d.get("tabs") or {}).items():
        for it in (items or []):
            tokyo[str(it.get("code"))] = dict(it, cat=cat)

    try:
        snap = get_container().dashboard_snapshot_service.get_snapshot()
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"读取本机快照失败: {e}"})
    local = {str(f.get("fund_code")): f for f in (snap.get("data") or [])}

    # [AI-2026-08-02] 本机快照还没算出来时直接说清楚，不要把 30 只全标成 extra_tokyo 误导人
    if not local:
        return {
            "status": "local_not_ready",
            "message": "本机估值快照尚未生成（主程序刚启动或未到刷新点），暂无法比对。等本机算出一轮再点「重新比对」。",
            "tokyo_generated_at": d.get("generated_at"),
            "tokyo_source": (d.get("meta") or {}).get("source"),
            "tokyo_total": len(tokyo),
            "local_updated_at": snap.get("updated_at"),
            "total": 0,
            "problem": 0,
            "rows": [],
        }

    rows, n_bad = [], 0
    for code in sorted(set(tokyo) | set(local)):
        t = tokyo.get(code)
        l = local.get(code)
        tsv = (t or {}).get("static_val")
        lsv = (l or {}).get("static_val")
        dev = round((tsv / lsv - 1) * 100, 3) if (tsv and lsv) else None
        if t is None:
            flag = "missing_tokyo"      # 本机有、东京没有（东京数据缺只）
        elif l is None:
            flag = "extra_tokyo"        # 东京有、本机没有（可能是已下架/分类变更）
        elif tsv is None or lsv is None:
            flag = "no_static_val"
        elif abs(dev) > tol:
            flag = "deviate"            # 估值对不上，重点看
        else:
            flag = "ok"
        if flag != "ok":
            n_bad += 1
        rows.append({
            "code": code,
            "name": (t or {}).get("name") or (l or {}).get("fund_name"),
            "cat": (t or {}).get("cat") or (l or {}).get("category"),
            "tokyo_static_val": tsv,
            "local_static_val": round(lsv, 4) if lsv is not None else None,
            "dev_pct": dev,
            "tokyo_price": (t or {}).get("price"),
            "local_price": (l or {}).get("price"),
            "tokyo_static_val_date": (t or {}).get("static_val_date"),
            "tokyo_nav_date": (t or {}).get("nav_date"),
            "flag": flag,
        })
    return {
        "status": "ok",
        "tol_pct": tol,
        "tokyo_generated_at": d.get("generated_at"),
        "tokyo_source": (d.get("meta") or {}).get("source"),
        "local_updated_at": snap.get("updated_at"),
        "total": len(rows),
        "problem": n_bad,
        "rows": rows,
    }


@router.post("/api/tokyo/repush")
async def tokyo_repush(request: Request):
    """用【本机】数据重推东京（export -> upload[-> push_rt]）。

    需要 body {"confirm": true}，避免误触。
    注意：这会把东京上 ARM 推的数据覆盖成本机数据；下次 ARM timer 到点(每10分钟)
    又会推回 ARM 版本。所以这是"人工干预/救火"手段，不是常态。
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not body.get("confirm"):
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "需要 confirm=true 才执行重推"})

    steps = [
        ("export 本机估值", os.path.join(_h5web_dir(), "export_fund_data_json.py")),
        ("upload 东京", os.path.join(_h5web_dir(), "upload_fund_data.py")),
    ]
    if body.get("include_rt"):
        steps.append(("push_rt 实时快照", os.path.join(_h5web_dir(), "push_rt.py")))

    results = []
    for name, script in steps:
        if not os.path.exists(script):
            results.append({"step": name, "ok": False, "output": f"脚本不存在: {script}"})
            break
        try:
            p = subprocess.run(
                [sys.executable, script],
                cwd=os.path.normpath(os.path.join(get_container().backend_dir, "..", "..")), capture_output=True, text=True,
                timeout=180, encoding="utf-8", errors="replace",
            )
            ok = (p.returncode == 0)
            results.append({
                "step": name, "ok": ok, "returncode": p.returncode,
                "output": ((p.stdout or "") + (p.stderr or ""))[-3000:],
            })
            if not ok:
                break
        except Exception as e:
            results.append({"step": name, "ok": False, "output": f"{type(e).__name__}: {e}"})
            break

    all_ok = bool(results) and all(r["ok"] for r in results)
    logger.info(f"[东京维护] 手动重推结果 all_ok={all_ok} steps={[r['step'] for r in results]}")
    return {"status": "ok" if all_ok else "error", "results": results}


@router.get("/api/tokyo/admin")
async def tokyo_admin_page():
    """东京 H5 后台维护面板（自包含单页，无需前端构建）。"""
    from fastapi.responses import HTMLResponse
    page_path = os.path.join(_h5web_dir(), "tokyo_admin.html")
    if os.path.exists(page_path):
        with open(page_path, "r", encoding="utf-8") as fh:
            return HTMLResponse(fh.read())
    return HTMLResponse("<h3>缺少 deploy/H5web/tokyo_admin.html</h3>", status_code=404)

