# -*- coding: utf-8 -*-
"""[AI-2026-12-13 东哥需求] 8000 右下角提醒中心（逐步替代 Telegram bot）。

设计要点（东哥 12-13 定）：
  1. 单一表 `ops_alerts`，任何检查器（本机 / ARM）都往里 upsert，靠 `dedup_key` 去重。
     同一问题反复出现只刷新 `updated_at` 与 `detail`，不刷屏。
  2. **无事静默**：`merged()["alerts"]` 为空时前端整个卡片不渲染。
  3. ARM 的结果要进本机弹窗：ARM 侧检查器写完库后调用 `export_for_arm()` 导出
     `~/arbtest/logs/ops_alerts.json`；本机后端 `ssh arm cat` 读该文件（缓存 120s，
     失败静默降级为本机数据），**不在本机写 ARM 的库**。
  4. 端点全部用同步 `def`：FastAPI 丢线程池，不阻塞事件循环（红线 15）。

与既有 `services/alert_service.py` 的分工：
  · alert_service  = 老通道（Telegram 直连 + 经 ARM 转发），保留不动；
  · 本模块         = 页面内提醒中心，新增。两者可由调用方同时触发，也可只用本模块。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)

SEV_ORDER = {"error": 0, "warn": 1, "info": 2}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    source      TEXT NOT NULL,
    severity    TEXT NOT NULL,
    code        TEXT,
    title       TEXT NOT NULL,
    detail      TEXT,
    link        TEXT,
    dedup_key   TEXT NOT NULL,
    resolved    INTEGER NOT NULL DEFAULT 0,
    resolved_at TEXT,
    updated_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ops_alerts_dedup ON ops_alerts(dedup_key);
"""


def _get_db_path() -> str:
    """🔴 绝不可回落到 `ArbDashboard/database/arb_master.db`（0 字节空壳，见 000_3 §附C）。

    顺序：ARB_MASTER_DB → arbcore 解析 → 从本文件逐级向上找 `_shared/arb_master.db`
    或非空的 `database/arb_master.db`（>1MB 才算）。
    """
    p = os.environ.get("ARB_MASTER_DB")
    if p and os.path.exists(p):
        return p
    try:
        from arbcore.database.db_manager import _resolve_db_path
        cand = _resolve_db_path()
        if cand and os.path.exists(cand) and os.path.getsize(cand) > 1024 * 1024:
            return cand
    except Exception:
        pass
    d = BACKEND_DIR
    for _ in range(6):
        for rel in ("_shared/arb_master.db", "database/arb_master.db"):
            cand = os.path.join(d, rel)
            if os.path.exists(cand) and os.path.getsize(cand) > 1024 * 1024:
                return cand
        d = os.path.dirname(d)
    return os.path.join(PROJECT_ROOT, "database", "arb_master.db")


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(_get_db_path(), timeout=15)
    c.row_factory = sqlite3.Row
    return c


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_table() -> None:
    with _conn() as c:
        c.executescript(_SCHEMA)


def upsert(source: str, severity: str, title: str, dedup_key: str,
           detail: str = "", code: Optional[str] = None, link: str = "") -> None:
    """写一条提醒。同 dedup_key 已存在 ⇒ 覆盖内容并把 resolved 复位（问题又出现了）。"""
    ensure_table()
    now = _now()
    with _conn() as c:
        c.execute(
            """INSERT INTO ops_alerts (ts, source, severity, code, title, detail, link,
                                       dedup_key, resolved, resolved_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,0,NULL,?)
               ON CONFLICT(dedup_key) DO UPDATE SET
                 severity=excluded.severity, title=excluded.title, detail=excluded.detail,
                 link=excluded.link, code=excluded.code, resolved=0, resolved_at=NULL,
                 updated_at=excluded.updated_at""",
            (now, source, severity, code, title, detail, link, dedup_key, now))


def resolve_prefix(prefix: str) -> int:
    """问题消失时把该前缀下的提醒批量标记解决（如 'holding_integrity:'）。"""
    ensure_table()
    with _conn() as c:
        return c.execute("UPDATE ops_alerts SET resolved=1, resolved_at=? "
                         "WHERE resolved=0 AND dedup_key LIKE ?",
                         (_now(), prefix + "%")).rowcount


def list_alerts(limit: int = 30, include_resolved: bool = False) -> List[Dict[str, Any]]:
    try:
        ensure_table()
        sql = ("SELECT id, ts, source, severity, code, title, detail, link, resolved, updated_at "
               "FROM ops_alerts {} ORDER BY updated_at DESC LIMIT ?")
        sql = sql.format("" if include_resolved else "WHERE resolved=0")
        with _conn() as c:
            rows = [dict(r) for r in c.execute(sql, (limit,))]
    except Exception:
        return []
    rows.sort(key=lambda x: (x.get("resolved", 0), SEV_ORDER.get(x.get("severity"), 9)))
    return rows


def summary() -> Dict[str, Any]:
    out: Dict[str, Any] = {"error": 0, "warn": 0, "info": 0, "total": 0}
    try:
        ensure_table()
        with _conn() as c:
            for r in c.execute("SELECT severity, COUNT(*) n FROM ops_alerts "
                               "WHERE resolved=0 GROUP BY severity"):
                out[r["severity"]] = r["n"]
                out["total"] += r["n"]
    except Exception:
        pass
    return out


def ack(alert_id: int) -> bool:
    ensure_table()
    with _conn() as c:
        return c.execute("UPDATE ops_alerts SET resolved=1, resolved_at=? WHERE id=?",
                         (_now(), alert_id)).rowcount > 0


def ack_all() -> int:
    ensure_table()
    with _conn() as c:
        return c.execute("UPDATE ops_alerts SET resolved=1, resolved_at=? WHERE resolved=0",
                         (_now(),)).rowcount


# ---------------------------------------------------------------------------
# ARM 侧结果拉取（ssh 读导出文件；不写 ARM 库、不阻塞事件循环）
# ---------------------------------------------------------------------------
_ARM_CACHE: Dict[str, Any] = {"ts": 0.0, "data": [], "ok": False}
_ARM_TTL = 120.0
# [AI-2026-12-16 东哥拍板] ssh arm 实测约 30% banner 抖动。原逻辑一次失败即
# ok=False + 清空 data，页面闪「ARM 未连上」且 ARM 告警瞬间消失。改：单次强制
# 刷新内部重试 2 回；失败时保留上次成功数据/状态；连续失败 _ARM_FAIL_LIMIT 次
# （约 6 分钟）才判定真离线。偶发抖动不再误报，真断连仍会报。
_ARM_FAIL_STREAK = 0
_ARM_FAIL_LIMIT = 3


def fetch_arm_alerts(force: bool = False) -> List[Dict[str, Any]]:
    """读 ARM 导出的 ops_alerts.json。失败/超时保留上次缓存，绝不抛异常。"""
    global _ARM_FAIL_STREAK
    if os.environ.get("ARB_ARM_ALERTS", "1") in ("0", "false"):
        return []
    now = time.time()
    if not force and _ARM_CACHE["ts"] and now - _ARM_CACHE["ts"] < _ARM_TTL:
        return _ARM_CACHE["data"]
    data: List[Dict[str, Any]] = []
    got = False
    for attempt in range(2):
        try:
            p = subprocess.run(
                ["ssh", "-o", "ConnectTimeout=4", "-o", "BatchMode=yes", "arm",
                 "cat ~/arbtest/logs/ops_alerts.json 2>/dev/null"],
                capture_output=True, timeout=8)
            if p.returncode == 0:
                raw = p.stdout.decode("utf-8", "replace").strip()
                if raw:
                    obj = json.loads(raw)
                    data = obj if isinstance(obj, list) else []
                got = True
                break
        except Exception:
            pass
        if attempt == 0:
            time.sleep(0.4)
    if got:
        _ARM_FAIL_STREAK = 0
        _ARM_CACHE.update({"ts": now, "data": data, "ok": True})
    else:
        _ARM_FAIL_STREAK += 1
        # 抖动期保留上次成功 data + ok=True（页面不闪红字、告警不消失）；
        # 连续失败达阈值判真离线时，同步清空 data 与红字保持一致。
        if _ARM_FAIL_STREAK >= _ARM_FAIL_LIMIT:
            _ARM_CACHE.update({"ok": False, "data": []})
        _ARM_CACHE["ts"] = now
    return _ARM_CACHE["data"]


def export_for_arm(path: str, limit: int = 60) -> int:
    """ARM 侧检查器调用：把未解决清单导出成 JSON，供本机 ssh 读取。"""
    rows = list_alerts(limit=limit)
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return len(rows)


def merged(limit: int = 30) -> Dict[str, Any]:
    """本机 + ARM 合并视图（按 title+code 去重）。"""
    local = list_alerts(limit=limit)
    seen = {(a.get("title"), a.get("code")) for a in local}
    remote = [a for a in fetch_arm_alerts() if (a.get("title"), a.get("code")) not in seen]
    for a in remote:
        a["origin"] = "arm"
    for a in local:
        a["origin"] = a.get("origin") or "local"
    rows = local + remote
    rows.sort(key=lambda x: (x.get("resolved", 0), SEV_ORDER.get(x.get("severity"), 9)))
    rows = rows[:limit]
    return {
        "alerts": rows,
        "summary": {
            "error": sum(1 for a in rows if a.get("severity") == "error" and not a.get("resolved")),
            "warn": sum(1 for a in rows if a.get("severity") == "warn" and not a.get("resolved")),
            "info": sum(1 for a in rows if a.get("severity") == "info" and not a.get("resolved")),
            "total": sum(1 for a in rows if not a.get("resolved")),
            "arm_ok": bool(_ARM_CACHE.get("ok")),
            "arm_count": len(remote),
            "ts": _now(),
        },
    }
