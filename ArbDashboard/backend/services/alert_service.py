#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""[AI-2026-10-11] 本机/ARM 告警通道（Telegram，支持经 ARM 转发）。

背景（东哥 2026-10-11 拍板）：
  本地/ARM 依赖东京 VPS 采集的历史数据；**失败即报警 + 人工介入，不做 fallback** ——
  兜底会掩盖 VPS 故障、并制造"第二个真相源"。故先建「告警」这一层。

通道拓扑（2026-10-11 实测）：
  · **ARM（美国）→ 直连 api.telegram.org ✅**（HTTP 302）
  · **本机（国内）→ 直连不通**（HTTP 000 超时）⇒ 自动回退「经 `ssh arm` 转发」；
    token 不落命令行（由 ARM 端自行读 secrets）。
  · 凭据走仓库外保险箱 account_info/secrets.py（ARM/Local 同一套读法），绝不硬编码。
  · 连续失败 → 5 分钟熔断（避免本机无通道时每条告警都干等）。
  · [AI-2026-11-29] 全程失败除记日志外，另落本地待发队列 alerts_pending.jsonl；
    下次任意告警触发时（熔断解除后）自动补发，根治「11-27 AG0 告警触发了但直连+ARM 双失败、
    无人收到」的静默丢失。落盘/补发均以 try 包裹，绝不影响主流程。

用法：
    from services.alert_service import send_alert
    send_alert("东京 VPS SSH 连不上", level="error", key="vps_fail_prices")
"""
import base64
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from arbcore.utils import silent_failures

log = logging.getLogger("alert")

# [AI-2026-10-14] 冷却窗口默认 6h（21600s），可用环境变量 LOFARB_ALERT_COOLDOWN 覆盖。
# 6h 既能瞬间压住「15 分钟 40+ 条」的突发轰炸，又保留持续故障的每日心跳提醒。
COOLDOWN = int(os.environ.get("LOFARB_ALERT_COOLDOWN", "21600"))

# [AI-2026-10-14] 持久化去重中继：跨进程/跨后端重启生效，根治 40+ 条轰炸。
# alert_service 是所有 LOFarb Telegram 告警的唯一出口，去重在此处做最彻底。
try:
    from services.alert_dedup import (
        is_allowed as _dd_allowed,
        mark_sent as _dd_mark,
        dedup_key as _dd_key,
    )
except Exception:  # pragma: no cover - 兜底：去重模块缺失时绝不吞掉告警
    try:
        from .alert_dedup import (
            is_allowed as _dd_allowed,
            mark_sent as _dd_mark,
            dedup_key as _dd_key,
        )
    except Exception:
        def _dd_allowed(k, c=21600):
            return True
        def _dd_mark(k):
            pass
        def _dd_key(pk=None, t=None):
            return pk or "h:unknown"
SSH_ALIAS = "arm"       # 本机 ~/.ssh/config 别名（免密）
ARM_SECRETS = "/home/ubuntu/account_info/secrets.py"
# [AI-2026-10-11 东哥要求] 本机(Windows/国内) 直连 Telegram 必然失败（被墙）
# ⇒ 直接走 ARM 转发，不再白等 6s 超时。ARM(Linux) 上仍先试直连。
_IS_LOCAL = (os.name == "nt")

_broken_until = 0.0     # 熔断截止 ts
_direct_ok = None       # None=未知 / True=直连可用 / False=直连不通（改走 ARM 转发）

# [AI-2026-11-29] 本地待发队列：告警双通道都失败时落盘，下次成功后补发。
def _pending_path() -> Path:
    """待发队列落盘路径：优先仓库根/logs（对齐 daily_updater 日志目录），
    环境变量可覆盖；任一路径不可写时退回用户主目录，绝不因落盘失败影响主流程。"""
    env = os.environ.get("LOFARB_ALERT_PENDING_FILE")
    if env:
        return Path(env)
    base = Path(__file__).resolve()
    # services → backend → ArbDashboard → src → <repo根>，日志在 <repo根>/logs
    for p in (base.parents[4] / "logs", base.parents[3] / "logs", Path.home()):
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".alert_write_test"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
            return p / "alerts_pending.jsonl"
        except Exception:
            continue
    return Path.home() / "alerts_pending.jsonl"


_PENDING_FILE = _pending_path()
_pending_lock = None
try:
    import threading as _threading
    _pending_lock = _threading.Lock()
except Exception as e:
    silent_failures.note('services.alert_service.<module>', e)


def _load_secrets_module():
    """从仓库外 account_info/secrets.py 加载统一凭据读取器（跨机：ARM/Local）。"""
    import importlib.util as ilu
    for cand in (Path("/home/ubuntu/account_info/secrets.py"),
                 Path(r"D:\Study\ARB\account_info\secrets.py")):
        if cand.exists():
            spec = ilu.spec_from_file_location("_unified_secrets", str(cand))
            m = ilu.module_from_spec(spec)
            spec.loader.exec_module(m)
            return m
    return None


_SECRETS = _load_secrets_module()
TELEGRAM_BOT_TOKEN = _SECRETS.get_secret("TELEGRAM_BOT_TOKEN", "") if _SECRETS else ""
TELEGRAM_CHAT_ID = _SECRETS.get_secret("TELEGRAM_CHAT_ID", "") if _SECRETS else ""


def _enabled() -> bool:
    return bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)


def _post_direct(text: str) -> bool:
    """本机/ARM 直连 Telegram。本机（国内）通常失败（返回 False）。"""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    cmd = ["curl", "-s", "--max-time", "6", "-X", "POST", url,
           "--data-urlencode", f"chat_id={TELEGRAM_CHAT_ID}",
           "--data-urlencode", "parse_mode=Markdown",
           "--data-urlencode", f"text={text}"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        resp = json.loads(r.stdout) if r.stdout else {}
        return bool(resp.get("ok"))
    except Exception as e:
        log.warning("直连 Telegram 异常: %s", e)
        return False


def _post_via_arm(text: str) -> bool:
    """经 ARM（美国，可直连）转发。token 由 ARM 端自行读 secrets，不落命令行。"""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    remote_py = (
        "import base64,subprocess,importlib.util as iu;"
        f"sp=iu.spec_from_file_location('sec','{ARM_SECRETS}');"
        "m=iu.module_from_spec(sp);sp.loader.exec_module(m);"
        "tok=m.get_secret('TELEGRAM_BOT_TOKEN','');cid=m.get_secret('TELEGRAM_CHAT_ID','');"
        f"t=base64.b64decode('{b64}').decode('utf-8');"
        "u='https://api.telegram.org/bot'+tok+'/sendMessage';"
        "print(subprocess.run(['curl','-s','--max-time','8','-X','POST',u,"
        "'--data-urlencode','chat_id='+cid,'--data-urlencode','parse_mode=Markdown',"
        "'--data-urlencode','text='+t],capture_output=True,text=True).stdout)"
    )
    try:
        r = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", SSH_ALIAS,
             'python3 -c "' + remote_py + '"'],
            capture_output=True, text=True, timeout=45)
        out = (r.stdout or "").strip()
        if out:
            return bool(json.loads(out).get("ok"))
        log.warning("ARM 转发无输出: %s", (r.stderr or "")[:200])
    except Exception as e:
        log.warning("ARM 转发异常: %s", e)
    return False


def _deliver(text: str) -> bool:
    """底层两路投递（直连 → ARM 转发），不含去重/熔断/落盘，供 send_alert 与补发共用。"""
    ok = False
    if not _IS_LOCAL and _direct_ok is not False:   # 本机跳过直连（明知被墙，不等超时）
        ok = _post_direct(text)
        _direct_ok = ok
    if not ok:                            # 直连不通（本机被墙）→ 经 ARM 转发
        ok = _post_via_arm(text)
    return ok


def _pending_append(msg: str, level: str, key: str) -> None:
    """双通道都失败时落本地待发队列（append-only，绝不抛错）。"""
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "msg": msg,
           "level": level, "key": key, "tries": 0}
    try:
        if _pending_lock:
            with _pending_lock:
                with open(_PENDING_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        else:
            with open(_PENDING_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log.warning("告警已落本地待发队列(%s)，下次通道恢复后补发: %s", _PENDING_FILE, msg)
    except Exception as e:
        log.error("告警落盘失败(不影响主流程): %s", e)


def flush_pending(max_batch: int = 20) -> int:
    """补发本地待发告警：通道恢复后由 send_alert 触发，或开机/人工调用。
    成功发送的记录从队列移除；失败的保留并累加 tries（上限后仍保留、不再重试避免死循环）。
    返回本次成功补发条数。用 _deliver 直投，**不递归 send_alert**。"""
    if not _PENDING_FILE.exists():
        return 0
    sent, kept = 0, []
    try:
        if _pending_lock:
            _pending_lock.acquire()
        try:
            lines = _PENDING_FILE.read_text(encoding="utf-8").splitlines()
        finally:
            if _pending_lock:
                _pending_lock.release()
        for ln in lines:
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            if sent >= max_batch:
                kept.append(json.dumps(rec, ensure_ascii=False))
                continue
            if int(rec.get("tries", 0)) >= 10:   # 超过 10 次不再重试，保留供人工查看
                kept.append(json.dumps(rec, ensure_ascii=False))
                continue
            icon = {"info": "ℹ️", "warn": "⚠️", "error": "🚨"}.get(rec.get("level"), "⚠️")
            text = f"{icon} [LOFarb·补发] {rec.get('msg', '')}"
            ok = _deliver(text)
            if ok:
                sent += 1
            else:
                rec["tries"] = int(rec.get("tries", 0)) + 1
                kept.append(json.dumps(rec, ensure_ascii=False))
        # 原子写回：仅保留未成功的
        tmp = str(_PENDING_FILE) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for r in kept:
                f.write(r + "\n")
        if _pending_lock:
            with _pending_lock:
                os.replace(tmp, _PENDING_FILE)
        else:
            os.replace(tmp, _PENDING_FILE)
        if sent:
            log.info("本地待发告警补发成功 %d 条", sent)
    except Exception as e:
        log.error("补发本地待发告警异常(不影响主流程): %s", e)
    return sent


def send_alert(msg: str, level: str = "warn", key: str = None) -> bool:
    """发送告警到 Telegram。返回是否已发送。

    链路：① 直连 → ② 失败则经 ARM 转发 → ③ 都失败则熔断 5 分钟。
    被防刷 / 未配置凭据 / 发送失败 → 返回 False（均只记日志，绝不抛错）。
    level: info | warn | error；key: 防刷键（COOLDOWN 秒内只发一次），None 按正文 hash 兜底。
    去重状态落盘（alert_dedup），跨进程/跨重启生效，根治 40+ 条轰炸。
    """
    global _broken_until, _direct_ok
    icon = {"info": "ℹ️", "warn": "⚠️", "error": "🚨"}.get(level, "⚠️")
    text = f"{icon} [LOFarb·{level.upper()}] {msg}"

    # [AI-2026-12-16 东哥拍板] BOT 只保留 ARM/AMD 保活巡检(Hermes #Oracle)。
    # 本机事件告警(daily_updater/ops_daily/roll_guard)改走 8000 右下角系统提醒：
    # 写本机 ops_alerts 表（dedup 沿用现有 6h 冷却），不再发 Telegram/ARM 转发。
    # 任何写库异常都不影响主流程；下方 Telegram 投递保留但本路径已提前返回。
    try:
        from services import ops_alert_service as _oas
        # [AI-2026-12-16 东哥反馈] VPS 同步失败曾一早刷 7 条（每个标的一个 key）+ 跨天不复消。
        # ① 三类 VPS 失败 key(vps_fail_*/vps_miss_*/vps_gap_*)收敛为单一前缀，7 条并成 1 条；
        # ② detail 去掉与 title 重复的首行，前端 white-space:pre-line 正确展示后续分行。
        _k = key or ""
        for _pfx in ("vps_fail_", "vps_miss_", "vps_gap_"):
            if _k.startswith(_pfx):
                _k = "vps_sync_" + _pfx[4:-1]   # vps_fail_* -> vps_sync_fail
                break
        dedup = "event:" + (_k or dk_local)
        dk_local = _dd_key(dedup, text)
        if not _dd_allowed(dk_local, COOLDOWN):
            log.info("系统提醒被防刷跳过(key=%s): %s", dk_local, msg)
            return False
        _lines = msg.strip().splitlines()
        _title = _lines[0][:120] if _lines else text[:120]
        _detail = "\n".join(_lines[1:])[:900] if len(_lines) > 1 else msg[:900]
        _oas.upsert(source="event", severity=level, title=_title,
                    detail=_detail, dedup_key=dedup, link="")
        _dd_mark(dk_local, COOLDOWN)
        log.info("系统提醒已写入: %s", text)
        return True
    except Exception as e:
        log.error("系统提醒写入失败(不影响主流程): %s", e)
        return False

    if time.time() < _broken_until:
        log.warning("告警通道熔断中(剩余%ds)，跳过: %s", int(_broken_until - time.time()), msg)
        return False
    # [AI-2026-10-14] 持久化去重：跨进程/跨重启生效，根治 40+ 条轰炸
    dk = _dd_key(key, text)
    if not _dd_allowed(dk, COOLDOWN):
        log.info("告警被防刷跳过(持久去重 key=%s): %s", dk, msg)
        return False
    if not _enabled():
        log.warning("告警未配置 Telegram 凭据，仅记日志: %s", text)
        return False

    ok = _deliver(text)
    if ok:
        log.info("告警已发送: %s", text)
        _dd_mark(dk, COOLDOWN)
        # 通道畅通 → 顺带补发本地待发队列（本次告警已成功，不递归、不影响返回）
        try:
            if _PENDING_FILE.exists():
                flush_pending()
        except Exception as e:
            silent_failures.note('services.alert_service.send_alert', e)
        return True

    _broken_until = time.time() + 300
    log.error("告警发送失败（直连 + ARM 转发均失败，已熔断 5 分钟）: %s", text)
    _pending_append(msg, level, key)
    return False
