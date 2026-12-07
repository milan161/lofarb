# -*- coding: utf-8 -*-
"""静默异常记账 —— 让 `except ...: pass` 不再隐形。

[2026-12-07 东哥定 · 异常治理]

本文件是 **arbcore 版**：8000（LOFarb 看板）与 arbcore 内部共用这一份。
8001（LOFTrader）有自己的一份 `services/silent_failures.py`（两个独立仓库，
各存一份，行为一致）。改这里时记得同步那边，反之亦然。

现状（实测，AST 扫描，严格判据：except 体里除了 pass/`...` 没有任何语句）：
  · LOFarb/src 共 139 处，已全部改造（ib_reader.py 按禁改铁律保留 6 处）
  · 其中 18 处是 `ALTER TABLE ADD COLUMN` 的幂等写法，改成带守卫的形式，
    只有**非** duplicate column 才记账 —— 否则每次启动都报警，等于制造噪音

这类"看不见的故障源"不报错、不记日志，等**账对不上**才回头追。

为什么不一律改成 logger.warning：
  这些位置多半在 3 秒轮询、IB 回调、成交回执里。一旦真出问题就是**每次触发打一行**，
  把日志刷爆，反而盖住真正要看的那条 —— 12-04 那次 IB `error` 刷 76 行就是这么来的。

做法：只**记账**，不打印。
  - 按 where 聚合计数（进程级，永不清零）
  - 保留最近 MAX_KEEP 条 (时间 / where / 异常类型 / 消息尾部)
  - 同一 where **首次**出现时打一条 INFO，之后静默只计数
  - 想看时：GET /api/system/silent_failures（含 top 排行 + 最近明细）

where 命名约定：`模块.场景`，保持稳定，否则计数会被拆散。
    'ib_commission_capture.persist'       佣金落盘失败（钱）
    'ib_commission_capture.accumulate'    佣金归集失败（钱）
    'ledger_service.ensure_open_premium'  ALTER TABLE 建列失败（账）
    'auto_direct_watcher.audit'           自动砸单留痕失败

本模块的写入必须**绝不抛错**：记账本身挂了不能影响下单/对账主链路。
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import Counter, deque
from typing import Any, Dict, Iterator, Optional

logger = logging.getLogger(__name__)

MAX_KEEP = 200          # 最近明细保留条数

_lock = threading.RLock()
_counts: Counter = Counter()          # where -> 累计次数
_first: Dict[str, Dict[str, Any]] = {}  # where -> 首次出现信息
_recent: deque = deque(maxlen=MAX_KEEP)
_total = 0


def note(where: str, exc: Optional[BaseException] = None, detail: str = '') -> None:
    """记一笔被吞掉的异常。绝不抛错。"""
    global _total
    try:
        now = time.time()
        et = type(exc).__name__ if exc is not None else ''
        msg = (str(exc) if exc is not None else detail) or ''
        msg = msg.strip().replace('\n', ' ')[:200]
        with _lock:
            _total += 1
            _counts[where] += 1
            first = where not in _first
            if first:
                _first[where] = {'ts': round(now, 3), 'exc': et, 'msg': msg}
            _recent.append({
                'ts': round(now, 3),
                'time': time.strftime('%H:%M:%S', time.localtime(now)),
                'where': where,
                'exc': et,
                'msg': msg,
                'n': _counts[where],
            })
            n = _counts[where]
        if first:
            logger.info("[silent] %s 首次静默失败: %s: %s（后续只计数，不再打印）",
                        where, et or '-', msg or '-')
        elif n in (10, 100, 1000, 10000):
            logger.info("[silent] %s 累计已 %d 次（最近: %s: %s）", where, n, et or '-', msg or '-')
    except BaseException:
        # 记账自身出问题也绝不能冒泡到业务代码
        pass


@contextlib.contextmanager
def swallow(where: str) -> Iterator[None]:
    """替代 `try: ... except Exception: pass` 的写法（只吞 Exception，不吞 BaseException）。

        with silent_failures.swallow('ledger_service.ensure_open_premium'):
            conn.execute('ALTER TABLE ...')
    """
    try:
        yield
    except Exception as e:      # noqa: BLE001 —— 这里就是要吞
        note(where, e)


def snapshot(top: int = 30, recent: int = 30) -> Dict[str, Any]:
    """给接口/巡检用的快照。"""
    with _lock:
        total = _total
        distinct = len(_counts)
        ranked = sorted(_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
        firsts = dict(_first)
        tail = list(_recent)[-recent:]
    return {
        'total': total,
        'distinct': distinct,
        'top': [
            {'where': w, 'count': c, 'first': firsts.get(w, {})}
            for w, c in ranked
        ],
        'recent': tail,
        'note': '这些是"被吞掉的异常"计数。total 只增不减，重启进程才清零。',
    }


def reset() -> None:
    """仅测试用。"""
    global _total
    with _lock:
        _total = 0
        _counts.clear()
        _first.clear()
        _recent.clear()
