"""IB 连接统一登记 + 进程退出全量断开。

[2026-12-25 东哥点名] 调试时 Ctrl+C 重启 8000，IB Gateway 里残留一堆连接不释放。
根因：8000 同时有 3 条 IB 连接（ib_reader=2 / gift=92 / mcl=96），生命周期各自为政：
  · ib_reader 只在 FastAPI lifespan 里断，Ctrl+C 打断 shutdown 就漏；
  · gift 短连接跑在 daemon 线程，进程退出时 finally 不一定执行；
  · mcl 长连接此前无 atexit；
  · 326 自动换号后每次泄漏的是不同 clientId ⇒ 看起来"很多"。

本模块只做登记与断开，不连 IB、不写库、不启停任何服务。
首次 `register()` 时自动装 atexit；`install_exit_handlers()` 额外挂钩 SIGINT/SIGTERM，
保证 Ctrl+C 的第一下就把 socket 关干净（比等 uvicorn 走完 lifespan 更早、更稳）。
"""
from __future__ import annotations

import atexit
import logging
import os
import signal
import threading

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_clients: list = []          # [(name, client), ...]，client 只要求有 .disconnect()
_installed = False
_handlers_installed = False


def register(client, name: str = "ib") -> None:
    """登记一个已（或即将）建连的 EClient 实例，进程退出时统一 disconnect。"""
    global _installed
    if client is None:
        return
    with _lock:
        for _, c in _clients:
            if c is client:
                return
        _clients.append((str(name or "ib"), client))
        if not _installed:
            _installed = True
            atexit.register(disconnect_all, "atexit")


def unregister(client) -> None:
    with _lock:
        _clients[:] = [(n, c) for n, c in _clients if c is not client]


def disconnect_all(reason: str = "exit", in_signal: bool = False) -> int:
    """断开所有已登记连接。返回成功断开条数。幂等、可重入。

    in_signal=True 时使用非阻塞 try-lock 并跳过 logging（防 SIGINT/SIGTERM 信号上下文死锁）。
    """
    if in_signal:
        if not _lock.acquire(blocking=False):
            return 0
        try:
            items = list(_clients)
            _clients.clear()
        finally:
            _lock.release()
    else:
        with _lock:
            items = list(_clients)
            _clients.clear()
    n = 0
    for name, c in items:
        try:
            c.disconnect()
            n += 1
            if not in_signal:
                logger.info("[ib-registry] 已断开 %s（%s）", name, reason)
        except Exception as e:
            if not in_signal:
                logger.debug("[ib-registry] 断开 %s 异常（忽略）: %s", name, e)
    return n


def snapshot() -> list:
    with _lock:
        return [(n, type(c).__name__) for n, c in _clients]


def install_exit_handlers() -> None:
    """挂钩 SIGINT/SIGTERM：先全量断 IB，再交给原 handler（uvicorn）。

    幂等；在非主线程或不支持的平台静默跳过（atexit 仍在兜底）。
    """
    global _handlers_installed
    if _handlers_installed:
        return
    if threading.current_thread() is not threading.main_thread():
        return
    for sig_name, label in (("SIGINT", "SIGINT"), ("SIGTERM", "SIGTERM")):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            orig = signal.getsignal(sig)
        except Exception:
            continue

        def _handler(signum, frame, _orig=orig, _label=label):
            disconnect_all(_label, in_signal=True)
            if callable(_orig):
                _orig(signum, frame)
            elif _orig == signal.SIG_DFL:
                signal.signal(signum, signal.SIG_DFL)
                try:
                    os.kill(os.getpid(), signum)
                except Exception:
                    pass
            # SIG_IGN：只断开，不中断进程

        try:
            signal.signal(sig, _handler)
        except Exception as e:
            logger.debug("[ib-registry] 挂 %s 失败（忽略）: %s", label, e)
            continue
    _handlers_installed = True
