# -*- coding: utf-8 -*-
"""取价降级事件登记簿 —— 让「程序偷偷降级」变成主看板上一句人话。

[2026-12-07 东哥要求]
原状：IB Gateway 没开时，程序每合约白等 3s 建连 + 3s 等 tick，然后**静默**回退新浪。
东哥的话是「程序太傻了啊，应该试了几次之后，一看 IB 没开，给我就要提示」。
白等已由 `holding_service._ib_mcl_levels` 的两道闸门解决；本文件解决**看不见**：
主看板右上角直接写「IB 未连 → 期货走新浪延迟价」，不用再去猜为什么数字不动。

设计（四条，别改）：
  1. **事件驱动，展示层不猜**：谁降级谁 note()，恢复正常谁 clear()。前端只渲染后端给的话。
  2. **TTL 自过期**：默认 1800s。避免三天前的事件一直挂着骗人（与 rt_status「宁缺毋假」同源）。
  3. **线程安全**：取价发生在采样线程 / HTTP 线程 / IB 回调里，锁必须取。
  4. **云端（ARM）不报 IB**：`207_a §22.3` 明确 —— ARM/AMD 上没有 IB Gateway，
     期货走新浪是**设计不是故障**。云端模式下 IB/富途相关提示整体跳过，
     只剩业务侧显式 note() 的条目（如数据源降级）。

code 命名约定（必须稳定，前端按 code 去重/抑制）：
    'mcl_ib_fallback'   IB 取不到 MCL/CL 实时价 → 新浪延迟价（业务侧登记）
    'ib_gateway_down'   IB Gateway 4001 无监听（本模块探活判定，不靠业务侧）
    'ib_quote_stale'    IB 端口通但行情没 tick（业务侧登记）
    'futu_down'         富途 OpenD 未连（本模块读 reader 状态判定）
    'etf_no_quote'      IB 与富途都不可用 → 美股 ETF 无实时价（组合判定）
    'ib_quote_fail'     [2026-12-15] route=IB 标的取不到 IB 真价 → error（业务侧登记，
                        已禁富途兜底：宁可没价也不让富途价误导 IB 下单）
    'futu_quote_fail'   [2026-12-15] route=FUTU 标的取不到价 → warning（业务侧登记）
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("ArbTest")

# code -> {"code","level","text","short","detail","ts"}
_items: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()

DEFAULT_TTL = 1800.0        # 业务侧登记默认 30 分钟
# IB 端口探活：主看板 30s 轮询一次，30s 内复用结果 ⇒ 平均每 30s 才付一次 0.3s。
# [2026-12-20 东哥需求] 下周可能从 IB Gateway 实盘(4001) 改开 TWS 实盘(7496)，
#   两者都是同一套实盘账户，门禁/自动连接/降级提示必须都能认。顺序与 ib_reader.target_ports 一致：
#   4001 Gateway实盘 > 7496 TWS实盘 > 4002 Gateway模拟 > 7497 TWS模拟。
IB_PROBE_TTL = 30.0
IB_PROBE_TIMEOUT = 0.25
IB_CLIENT_PORTS = (4001, 7496, 4002, 7497)
_ib_probe: Dict[str, Any] = {"ts": 0.0, "alive": None, "port": None, "key": None}


def note(code: str, text: str, short: str = "", level: str = "warning",
         ttl: float = DEFAULT_TTL, detail: str = "") -> None:
    """登记一条降级提示。同 code 覆盖（不叠加），避免每轮取价各存一条。"""
    now = time.time()
    with _lock:
        old = _items.get(code)
        _items[code] = {
            "code": code,
            "level": level,
            "text": text,
            "short": short or text,
            "detail": detail,
            "ts": old["ts"] if old else now,   # 保留首次发生时间，方便看「挂了多久」
            "ttl": float(ttl),
        }


def clear(code: str) -> None:
    """恢复正常时清账。幂等（不存在也不报错）。"""
    with _lock:
        if _items.pop(code, None) is not None:
            logger.info("[degrade] 提示解除: %s", code)


def snapshot() -> List[Dict[str, Any]]:
    """未过期的登记条目（按首次发生时间排序，老的在前）。"""
    now = time.time()
    expired = []
    with _lock:
        for code, it in list(_items.items()):
            if now - it["ts"] > it["ttl"]:
                expired.append(code)
        for code in expired:
            _items.pop(code, None)
        out = [{k: v for k, v in it.items() if k != "ttl"} for it in _items.values()]
    out.sort(key=lambda x: x.get("ts", 0))
    for it in out:
        it["age_sec"] = int(time.time() - it.get("ts", time.time()))
        it["since"] = time.strftime("%H:%M", time.localtime(it.get("ts", time.time())))
    return out


def ib_gateway_port(host: Optional[str] = None, port: Optional[int] = None,
                    ttl: float = IB_PROBE_TTL, ports: Optional[tuple] = None) -> Optional[int]:
    """返回第一个在听的 IB 客户端端口（Gateway 实盘 / TWS 实盘 / 模拟盘），没有则 None。

    只测 TCP 可连，不代表行情订阅正常 —— 后者由业务侧 note('ib_quote_stale')。
    带 TTL 缓存，缓存键含端口列表，避免门禁(5s)/看板(30s)/行情守护(0s)互相踩。
    """
    if port is not None:
        candidates = (int(port),)
    else:
        candidates = tuple(int(p) for p in (ports if ports is not None else IB_CLIENT_PORTS))
    if host is None:
        try:
            import services.ib_mcl_quote as _mcl
            host = getattr(_mcl, "HOST", "127.0.0.1")
        except Exception:
            host = "127.0.0.1"
    host = str(host)
    key = (host, candidates)
    now = time.time()
    if (_ib_probe.get("alive") is not None and _ib_probe.get("key") == key
            and (now - _ib_probe["ts"]) < ttl):
        return _ib_probe.get("port")

    alive_port = None
    for p in candidates:
        try:
            with socket.create_connection((host, p), timeout=IB_PROBE_TIMEOUT):
                alive_port = p
                break
        except OSError:
            continue
    _ib_probe.update({"ts": now, "alive": alive_port is not None,
                      "port": alive_port, "key": key})
    return alive_port


def ib_gateway_alive(host: Optional[str] = None, port: Optional[int] = None,
                     ttl: float = IB_PROBE_TTL, ports: Optional[tuple] = None) -> bool:
    """IB Gateway / TWS 端口是否在听（带 TTL 缓存）。保留旧签名，语义扩为多端口。"""
    return ib_gateway_port(host=host, port=port, ttl=ttl, ports=ports) is not None


def _futu_state(container: Any) -> Dict[str, Any]:
    """富途 OpenD 连接状态（只读 reader 属性，不改市场数据服务）。"""
    reader = None
    try:
        reader = getattr(getattr(container, "market_data_service", None), "futu_reader", None)
    except Exception:
        reader = None
    if reader is None:
        return {"available": False, "reason": "no_reader",
                "disabled": True, "connected": False}
    disabled = bool(getattr(reader, "disabled", True))
    connected = bool(getattr(reader, "connected", False))
    return {"available": (not disabled) and connected,
            "reason": "" if connected else ("disabled" if disabled else "disconnected"),
            "disabled": disabled, "connected": connected}


def collect(container: Any = None) -> Dict[str, Any]:
    """汇总主看板要显示的提示。

    返回 {"warnings": [...], "mode": "local|cloud", "ib_alive": bool|None, "futu": {...}}
    - 本地模式：探活 IB + 读富途状态，与登记簿合并去重。
    - 云端模式：只返回登记簿（IB/富途在 ARM 上本就不存在，报了是噪音）。
    """
    cloud = False
    if container is not None:
        cloud = bool(getattr(container, "dashboard_mode", False))
    if not cloud:
        cloud = os.environ.get("ARB_DASHBOARD_MODE", "0") == "1"

    items = snapshot()
    if cloud:
        # 云端（ARM）没有富途 OpenD，正常态提示也不给（前端 v-if 自然不渲染）。
        return {"warnings": items, "mode": "cloud", "ib_alive": None,
                "futu": None, "futu_ok": None}

    ib_alive = ib_gateway_alive()
    futu = _futu_state(container)
    by_code = {it["code"]: it for it in items}

    def _add(code: str, level: str, short: str, text: str) -> None:
        if code in by_code:
            # 登记簿里已有一条（业务侧知道更多细节），保留它，不覆盖。
            return
        by_code[code] = {"code": code, "level": level, "short": short,
                         "text": text, "detail": "", "ts": time.time(),
                         "age_sec": 0, "since": time.strftime("%H:%M")}

    if not ib_alive:
        _add("ib_gateway_down", "warning", "IB 未连",
             "IB Gateway 4001 / TWS 7496 均无监听：期货（MCL/CL）实时价改用新浪延迟价；"
             "走 IB 的 30 只美股 ETF（含 GLD/SPY/USO 等）无实时价、实时估值会为空——"
             "已停用富途兜底，避免富途价误导 IB 下单。请登录 IB Gateway 实盘(4001) 或 TWS 实盘(7496)，"
             "程序检测到端口后会自动连接。")
        # 端口都没开，业务侧的「MCL 走新浪」是同因重复，抑制掉。
        by_code.pop("mcl_ib_fallback", None)
        if not futu["available"]:
            _add("etf_no_quote", "error", "ETF 无实时价",
                 "IB 与富途 OpenD 均未连接：美股 ETF 全部无实时价，实时估值会为空"
                 "（fail-safe 不给假价，不是程序坏了）。")
        # [2026-12-15] 原「IB未连→ETF走富途」提示已删禁兜底后不再成立（IB 标的不会切富途）。
    else:
        if not futu["available"]:
            _add("futu_down", "info", "富途未连",
                 "富途 OpenD 未连接：走富途的标的（QQQ 系等）无实时价、对应基金估值会为空；"
                 "走 IB 的 30 只不受影响。要恢复请点侧栏「富途」。")

    out = list(by_code.values())
    # info 排最后（warning/error 优先占屏位）
    order = {"error": 0, "warning": 1, "info": 2}
    out.sort(key=lambda x: (order.get(x.get("level", "warning"), 9), x.get("ts", 0)))

    # [2026-12-15 东哥要求] 富途正常态提示：只在「确实连上」且没有富途取价故障登记时给，
    # 与 warnings 数组分离（那是降级登记簿，塞正常态既污染语义又会被前端 slice(0,2) 截掉）。
    # 口径宁缺毋假：connected 但未真正取到价（futu_quote_fail 挂着）→ 不给正常提示。
    futu_ok = None
    if futu["available"] and "futu_quote_fail" not in by_code:
        futu_ok = {
            "short": "富途已连·正常取价",
            "text": "富途 OpenD 已连接、正常返回实时盘口价（当前看板行情全部走富途）。"
                    "实盘下单才走 IB，与看板取价无关；IB 未连不影响这里。",
        }
    return {"warnings": out, "mode": "local", "ib_alive": ib_alive,
            "futu": futu, "futu_ok": futu_ok}
