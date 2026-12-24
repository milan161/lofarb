#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[2026-08-27] 从 ARM 同步当日分时数据到本地数据库。

背景（东哥口径）：
- 分时价格数据全部由 ARM / AMD 采集，回传到本地；本地程序不采分时。
- 本地库在下午才开机时，当日上午分时缺失 → 分时图上午空白。
- 因此：页面启动 / 当日首次分时请求时，通过 ssh 在 ARM 端直连主库拉取当日关注基金分时（不再 SCP 整库）。

仅同步关注基金（与 H5 一致）：162411 / 164701 / 161116 / 513350 / 159518。
其它基金不在此同步范围（东哥 2026-08-27：其它基金不需要；2026-11-13 扩 2 只 XOP 跟踪 ETF）。

设计原则（第一性原理，非打补丁）：
- 通过 ssh 在 ARM 端直接 SELECT 当日关注基金分时并以 CSV 流式拉回（不再 SCP 整库）。
  整库约 87MB 在慢链路会超 30s 而静默失败 → 本地永远缺当日数据（2026-11-12 已复现）。
  改为 ssh 取数仅当日 5 只几十 KB，秒回，彻底摆脱"超时才失败"。
- 以 ARM 为准：拉到数据才 DELETE 本地当日关注基金行再整批 INSERT；ARM 不可达/无数据绝不空清本地。
- 幂等：先删后插，本地与 ARM 当日完全一致。
- 刷新策略：TTL 幂等（成功后再过 _SYNC_TTL_SEC 秒才允许下一次），失败退避 _RETRY_BACKOFF_SEC。
  [2026-11-13 修] 原「当天只同步一次」导致下午打开页面曲线永远停在上午最后一次同步点
  （11:52 同步完 → 之后全部 skipped，实测 162411 停在 11:30）。
- 所有异常就地捕获返回 dict，绝不抛给调用方（不阻塞 API / 启动）。
"""

import csv
import io
import sqlite3
import subprocess
import threading
import time
from datetime import datetime

from arbcore.database.db_manager import _resolve_db_path

# 主库唯一：与 backend/main.py 同款，走 arbcore 统一解析
LOCAL_DB = _resolve_db_path()
# ARM 端分时主库绝对路径（ssh 内联命令直连，避免 SCP 整库超时）
ARM_REMOTE_DB = '/home/ubuntu/arbtest/database/arb_master.db'

# 关注基金：仅这些做分时同步（与 H5 intradayCodes 一致；2026-11-13 扩 513350/159518 两只 XOP 跟踪 ETF；2026-11-20 扩 161127 XBI 跟踪 LOF）
# [AI-2026-11-21 东哥拍板 B] 扩三只原油基金（160723/161129/501018），走 hrv/CL 链路，
# 分时数据由 ARM sampler 落库后同步回本机供折溢价曲线展示。
# [2026-11-30 东哥定] 164824 加入：本机 IB clientId=92 每 5 分钟把真 GIFT Nifty 延迟快照
#   增量推 ARM，ARM sampler 用 HRV=HSV(T−1)×(1+GIFT当日涨跌) 落分钟线（无 β、绝不用 INDA 代理）。
#   从此 5/10/20 日历史曲线可回看；11-30 之前无数据属预期，不回填。
# [2026-12-07 东哥定] 160719 嘉实黄金加入：ARM 分钟采样落库后同步回本机，供折溢价曲线与雷达历史统计。
# [2026-12-10 修] 4 只日经225 ETF (513000/513520/159866/513880) 自 12-08 起 ARM 已采分钟点，
#   但本清单漏加 ⇒ 本机库一直 0 行、跨日历史拉不回。现补入（曲线白名单同步补）。
#   513800=TOPIX 不采，不加。
# [2026-12-12 东哥定] 补 7 只纳指/标普/生物科技基金的分时同步（否则 sampler 采了本机也拉不回、
#   fund_intraday_quotes 永远 0 行、跨日回测读不到）：
#   - 4 只 12-12 加采样的 ETF：513500/159612→SPY、513100/159513→QQQ（此前只改 sampler 漏了本清单）；
#   - 3 只本次加采样的基金：161125→SPY、161130→QQQ(LOF,中间价)、159502→XBI(ETF,spot在岸价)；
#   - 161127(XBI跟踪LOF) 本就在清单内，不重复。XBI 是美股标的走富途订阅池、不进本基金清单。
ARM_SYNC_FUNDS = ['162411', '164701', '161116', '160719', '513350', '159518', '161127',
                  '160723', '161129', '501018', '161226', '159985', '164824',
                  '513000', '513520', '159866', '513880',
                  '513500', '159612', '513100', '159513', '161125', '161130', '159502']

# 与 fund_intraday_quotes 表列顺序严格一致（SELECT 与本地 INSERT 共用）
_INTRADAY_COLS = [
    'fund_code', 'date', 'time', 'price', 'rt_val', 'premium',
    'open_premium', 'close_premium', 'lof_bid1', 'lof_ask1',
    'etf_bid1', 'etf_ask1', 'off_val',  # [2026-11-29] 商品官方估值线
    # [2026-12-10 东哥定] woody 三列必须随同步带回本机：图1详情页对四只穿透基金
    # (三原油+164824)只读 woody_val/woody_open_premium/woody_close_premium。此前同步
    # 漏带这三列 → 本机全 NULL → 图1「ARM分钟数据加载中」永久空白（holding 图2正常）。
    'woody_val', 'woody_open_premium', 'woody_close_premium',
]
# 数值列索引（CSV 文本化后需转回 float，None/空串 → None）
_NUMERIC_IDX = {3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}  # +off_val +woody三列
# ssh 取数超时：
# [2026-12-04 根因修复] 原 25s 按「5只几十KB秒回」设定，但关注基金已扩到 12 只
#   （新增 161226/159985/164824/161127/160723/161129/501018），当日约 2500 行 CSV。
#   实测跨境 ssh 全量取数需 28~36s，25s 超时 ⇒ 自动同步每次超时失败 ⇒ 退避 300s ⇒
#   循环失败，本地库永远停在最后一次成功点（12-04 卡在 14:16，ARM 源库一直采到实时）。
#   提到 60s 覆盖实际链路耗时（仍远小于原 SCP 整库 30s+ 静默失败的量级）。
_SSH_TIMEOUT = 60

_sync_lock = threading.Lock()
# [2026-11-13] 由「当天一次」改为 TTL 刷新：分时是每分钟 1 条，TTL 也取 60s；
# 失败退避 5 分钟，避免 ssh 不通时每次点开页面都卡在超时上。
_last_ok_ts = 0.0          # 上次成功同步的 monotonic 时间戳（0 = 从未成功）
_fail_until_ts = 0.0       # 失败退避截止（monotonic）
_SYNC_TTL_SEC = 60
_RETRY_BACKOFF_SEC = 300

# [2026-12-04 东哥定] 历史分钟数据就绪 FLAG：
#   进程启动时判断一次本地是否已有「非今天」的分钟行，有则设 FLAG 后永不再连 ARM。
#   当天曲线纯本机 3s tick，不依赖 ARM 分钟；故交易时段零 ssh、零同步、零告警。
_history_ready = False


def _has_local_history() -> bool:
    """本地库是否已有非今天的历史分钟行（东哥：有历史即认为已同步，不再连 ARM）。"""
    try:
        today = datetime.now().strftime('%Y-%m-%d')
        conn = sqlite3.connect(LOCAL_DB)
        row = conn.execute(
            "SELECT 1 FROM fund_intraday_quotes WHERE date < ? LIMIT 1", (today,)
        ).fetchone()
        conn.close()
        return bool(row)
    except Exception:
        return False


def _is_a_share_session() -> bool:
    """A股交易时段 9:15-15:00（工作日，含午休）：零 ssh、零同步。"""
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= m < 15 * 60


def _arm_latest_history_date() -> str:
    """ssh 查 ARM 最近一个有分钟数据的历史日期（非今天），供本地无历史时补一次。"""
    today = datetime.now().strftime('%Y-%m-%d')
    remote = (
        "python3 -c 'import sqlite3;"
        'c=sqlite3.connect("' + ARM_REMOTE_DB + '");'
        'print(c.execute("SELECT MAX(date) FROM fund_intraday_quotes WHERE date<?",("' + today + '",)).fetchone()[0] or "")' + "'"
    )
    proc = subprocess.run(['ssh', 'arm', remote], capture_output=True, text=True, timeout=_SSH_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(f'ARM 查历史日失败: {proc.stderr.strip()[:200]}')
    return proc.stdout.strip()


def _arm_history_dates():
    """[2026-12-04 东哥定] ssh 查 ARM 端所有「非今天」有分钟数据的日期（升序）。
    供本地无历史时补齐「缺失日期」用——只补本地缺的，不是补全量、也不是只补最近一天。"""
    today = datetime.now().strftime('%Y-%m-%d')
    remote = (
        "python3 -c 'import sqlite3;"
        'c=sqlite3.connect("' + ARM_REMOTE_DB + '");'
        'print(chr(10).join(r[0] for r in c.execute('
        '"SELECT DISTINCT date FROM fund_intraday_quotes WHERE date<? ORDER BY date",("' + today + '",))))' + "'"
    )
    proc = subprocess.run(['ssh', 'arm', remote], capture_output=True, text=True, timeout=_SSH_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(f'ARM 查历史日期列表失败: {proc.stderr.strip()[:200]}')
    return [d.strip() for d in proc.stdout.splitlines() if d.strip()]


def _local_dates():
    """[2026-12-04 东哥定] 本地库已有分钟数据的日期集合，用于与 ARM 取差集。"""
    try:
        conn = sqlite3.connect(LOCAL_DB)
        dates = {r[0] for r in conn.execute('SELECT DISTINCT date FROM fund_intraday_quotes')}
        conn.close()
        return dates
    except Exception:
        return set()


def _fetch_from_arm(fund_codes, date):
    """通过 ssh 在 ARM 端直连主库 SELECT 当日关注基金分时，CSV 流式拉回本地。

    不 SCP 整库：原方案 SCP 整个 arb_master.db（约 87MB）在慢链路会超 30s 而
    静默失败，导致本地永远缺当日分时（2026-11-12 已复现）。改为 ssh 取数仅
    当日 5 只几十 KB，秒回，彻底摆脱"超时才失败"。
    返回 list[list]（12 列，数值列仍为字符串），失败时抛 RuntimeError。"""
    codes_arg = ','.join(fund_codes)
    ph = ','.join('?' * len(fund_codes))
    cols = ','.join(_INTRADAY_COLS)
    # 外层单引号保护整段 -c 脚本，脚本内部一律双引号字符串，远程 shell 不破坏
    remote_py = (
        "python3 -c '"
        "import sys,sqlite3,csv;"
        'codes="' + codes_arg + '".split(",");'
        'd="' + date + '";'
        'c=sqlite3.connect("' + ARM_REMOTE_DB + '");'
        'ph=",".join("?"*len(codes));'
        'q="SELECT ' + cols + ' FROM fund_intraday_quotes WHERE date=? AND fund_code IN ("+ph+") ORDER BY rowid";'
        'w=csv.writer(sys.stdout);'
        '[w.writerow(["" if v is None else v for v in r]) for r in c.execute(q,[d]+codes)]'
        "'"
    )
    try:
        proc = subprocess.run(
            ['ssh', 'arm', remote_py],
            capture_output=True, text=True, timeout=_SSH_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'ssh 取数超时（>{_SSH_TIMEOUT}s）')
    if proc.returncode != 0:
        raise RuntimeError(f'ARM 取数失败: {proc.stderr.strip()[:300]}')
    rows = []
    for line in csv.reader(io.StringIO(proc.stdout)):
        if len(line) < len(_INTRADAY_COLS):
            continue
        row = []
        for i, val in enumerate(line):
            row.append(None if val == '' else float(val) if i in _NUMERIC_IDX else val)
        rows.append(row)
    return rows


def _fetch_from_arm_multi(fund_codes, dates):
    """[2026-12-04] ssh 一次拉回「多个历史日期」的关注基金分钟线（CSV 流式）。
    与 _fetch_from_arm 同款，只是 date=? 改成 date IN (?...)，一次 ssh 补齐所有缺失日期，
    避免逐日 ssh 的 N 次往返。返回 list[list]（13 列），失败抛 RuntimeError。"""
    dates = list(dates)
    codes_arg = ','.join(fund_codes)
    dates_arg = ','.join(dates)
    cols = ','.join(_INTRADAY_COLS)
    remote_py = (
        "python3 -c '"
        "import sys,sqlite3,csv;"
        'codes="' + codes_arg + '".split(",");'
        'ds="' + dates_arg + '".split(",");'
        'c=sqlite3.connect("' + ARM_REMOTE_DB + '");'
        'ph=",".join("?"*len(codes));'
        'dph=",".join("?"*len(ds));'
        'q="SELECT ' + cols + ' FROM fund_intraday_quotes WHERE date IN ("+dph+") AND fund_code IN ("+ph+") ORDER BY rowid";'
        'w=csv.writer(sys.stdout);'
        '[w.writerow(["" if v is None else v for v in r]) for r in c.execute(q,ds+codes)]'
        "'"
    )
    try:
        proc = subprocess.run(
            ['ssh', 'arm', remote_py],
            capture_output=True, text=True, timeout=_SSH_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'ssh 补历史日期超时（>{_SSH_TIMEOUT}s，{len(dates)} 天）')
    if proc.returncode != 0:
        raise RuntimeError(f'ARM 补历史日期失败: {proc.stderr.strip()[:300]}')
    rows = []
    for line in csv.reader(io.StringIO(proc.stdout)):
        if len(line) < len(_INTRADAY_COLS):
            continue
        row = []
        for i, val in enumerate(line):
            row.append(None if val == '' else float(val) if i in _NUMERIC_IDX else val)
        rows.append(row)
    return rows


def sync_missing_history_dates(fund_codes=None):
    """[2026-12-04 东哥定] 只补「本地缺失日期」的分钟线，不补全量、不删本地已有行。

    用于「本地完全无历史」兜底：ssh 查 ARM 全部历史日期 → 与本地日期取差集 →
    一次 ssh 拉回缺失日期数据 → INSERT OR IGNORE 写入（幂等，已有行不覆盖）。
    返回 dict(status, updated, dates, message)。失败不抛异常。"""
    fund_codes = fund_codes or ARM_SYNC_FUNDS
    try:
        arm_dates = _arm_history_dates()
        local_dates = _local_dates()
        missing = [d for d in arm_dates if d not in local_dates]
        if not missing:
            return {'status': 'ok', 'updated': 0, 'dates': [], 'message': '本地历史日期无缺失'}
        rows = _fetch_from_arm_multi(fund_codes, missing)
        if not rows:
            return {'status': 'ok', 'updated': 0, 'dates': missing, 'message': 'ARM 缺失日期无数据，跳过'}
        conn = sqlite3.connect(LOCAL_DB)
        cur = conn.cursor()
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        updated = 0
        for row in rows:
            cur.execute('''
                INSERT OR IGNORE INTO fund_intraday_quotes
                (fund_code, date, time, price, rt_val, premium, open_premium, close_premium,
                 lof_bid1, lof_ask1, etf_bid1, etf_ask1, off_val,
                 woody_val, woody_open_premium, woody_close_premium, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (*row, now))
            updated += max(0, cur.rowcount)
        conn.commit()
        conn.close()
        return {'status': 'ok', 'updated': updated, 'dates': missing,
                'message': f'补 {len(missing)} 个缺失日期 {updated} 条'}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


def _arm_dates_by_fund(fund_codes, include_today=False):
    """[2026-12-22 重构] 一次 ssh 查回「每只基金各自」在 ARM 端有分钟数据的历史日期。

    与 _arm_history_dates（全局日期并集）的本质区别：
    - 全局并集：只要有任意基金某日有数据，该日就算存在 → 对只采了几天的基金，会算出几十个
      假缺失日（其实 ARM 端该基金那些日根本没数据）→ 日志虚报「补 46 日」、且 ssh 白拉。
    - 本函数：GROUP BY fund_code，返回 {code: [该基金自己的日期…]}，缺失判断只用基金自己的日期。

    默认排除今天（date < today），与 _arm_history_dates 同规；
    include_today=True 仅供盘后手动同步按钮使用（[2026-12-24 东哥定] 当天数据也要提前拉回本机，
    否则次日启动仍要补「昨天」⇒ 省不了开盘前 1-2 分钟）。
    返回 dict[str, list[str]]（升序）。"""
    today = datetime.now().strftime('%Y-%m-%d')
    codes_arg = ','.join(fund_codes)
    where = ('WHERE fund_code IN ("+ph+")' if include_today
             else 'WHERE date<? AND fund_code IN ("+ph+")')
    params = ('codes' if include_today else '["' + today + '"]+codes')
    remote = (
        "python3 -c '"
        "import sys,sqlite3;"
        'codes="' + codes_arg + '".split(",");'
        'c=sqlite3.connect("' + ARM_REMOTE_DB + '");'
        'ph=",".join("?"*len(codes));'
        'q="SELECT fund_code,date FROM fund_intraday_quotes ' + where + ' GROUP BY fund_code,date ORDER BY fund_code,date";'
        'w=sys.stdout.write;'
        '[w(r[0]+","+r[1]+chr(10)) for r in c.execute(q,' + params + ')]'
        "'"
    )
    proc = subprocess.run(['ssh', 'arm', remote], capture_output=True, text=True, timeout=_SSH_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(f'ARM 查分基金历史日期失败: {proc.stderr.strip()[:200]}')
    out = {}
    for line in proc.stdout.splitlines():
        if ',' not in line:
            continue
        code, date = line.rsplit(',', 1)
        out.setdefault(code.strip(), []).append(date.strip())
    for code in out:
        out[code].sort()
    return out


def sync_funds_recent_days(fund_codes, days, include_today=False, arm_by_fund=None):
    """[2026-12-22 东哥定 B 方案] 批量版：一次 ssh 查分基金日期 → 各按自己日期算缺失 →
    一次 ssh 拉回全部基金的所有缺失日 → 分开 INSERT OR IGNORE。

    语义与单基金版完全一致（默认排除今天、幂等、不删不覆盖），但：
    - ssh 从「24 只 × 2 次 ≈ 48 次」降到「固定 2 次」；
    - 缺失判断用各基金自己的 ARM 日期，不再虚报「补 46 日」。

    include_today=True 仅供盘后手动同步按钮（见 sync_arm_intraday_after_close）；
    启动脚本 sync_arm_intraday_startup.py 保持默认 False，行为零变化。

    arm_by_fund: 可选，复用 probe_arm_intraday() 已探测到的 ARM 日期字典，
    跳过 ssh #1（[2026-12-24] 对齐 ETFarb「复用探测结果，不重复 SSH」）。

    返回 dict(code -> {status, updated, dates, message})，另含 '_summary' 汇总。失败不抛异常。"""
    codes = list(dict.fromkeys(fund_codes or ARM_SYNC_FUNDS))  # 去重保序
    days = max(1, min(int(days or 1), 120))
    res = {c: {'status': 'ok', 'updated': 0, 'dates': [], 'message': ''} for c in codes}
    try:
        if arm_by_fund is None:
            arm_by_fund = _arm_dates_by_fund(codes, include_today=include_today)  # ssh #1：每基金自己的 ARM 日期
            ssh_probe_n = 1
        else:
            ssh_probe_n = 0  # 复用弹窗第一步探测结果，不重复 ssh
        local_by_fund = {}
        conn = sqlite3.connect(LOCAL_DB)
        try:
            ph = ','.join('?' * len(codes))
            for code, date in conn.execute(
                f'SELECT fund_code, date FROM fund_intraday_quotes WHERE fund_code IN ({ph})', codes):
                local_by_fund.setdefault(code, set()).add(date)
        finally:
            conn.close()

        all_missing = []                                   # 所有基金缺失日期的并集（去重保序）
        missing_seen = set()
        for code in codes:
            recent = arm_by_fund.get(code, [])[-days:]     # 该基金最近 N 个「自己的」交易日
            local = local_by_fund.get(code, set())
            miss = [d for d in recent if d not in local]
            res[code]['dates'] = miss
            for d in miss:
                if d not in missing_seen:
                    missing_seen.add(d)
                    all_missing.append(d)
            if not miss:
                res[code]['message'] = '本基金最近日期无缺失'

        if not all_missing:
            res['_summary'] = {'funds': len(codes), 'ssh': ssh_probe_n, 'rows': 0, 'missing_days': 0}
            return res

        rows = _fetch_from_arm_multi(codes, all_missing)    # ssh #2：一次拉回全部基金全部缺失日
        if not rows:
            for code in codes:
                if res[code]['dates']:
                    res[code]['message'] = 'ARM 缺失日期无数据'
            res['_summary'] = {'funds': len(codes), 'ssh': ssh_probe_n + 1,
                               'rows': 0, 'missing_days': len(all_missing)}
            return res

        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        conn = sqlite3.connect(LOCAL_DB)
        cur = conn.cursor()
        ins = 0
        try:
            for row in rows:
                # [2026-12-22 修复] _fetch_from_arm_multi(codes, all_missing) 会交叉拉回
                # 「非缺口基金 × 缺口日期」的行（如 161226×12-18 本就有）。fund_intraday_quotes
                # 无唯一约束，INSERT OR IGNORE 挡不住 → 重复写入。只写 (code,date) 真正缺的配对。
                if row[0] not in res or row[1] not in res[row[0]]['dates']:
                    continue
                cur.execute('''
                    INSERT OR IGNORE INTO fund_intraday_quotes
                    (fund_code, date, time, price, rt_val, premium, open_premium, close_premium,
                     lof_bid1, lof_ask1, etf_bid1, etf_ask1, off_val,
                     woody_val, woody_open_premium, woody_close_premium, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (*row, now))
                n = max(0, cur.rowcount)
                ins += n
                if row[0] in res:
                    res[row[0]]['updated'] += n
            conn.commit()
        finally:
            conn.close()
        for code in codes:
            if res[code]['dates']:
                res[code]['message'] = f'本基金补 {len(res[code]["dates"])} 日 {res[code]["updated"]} 条'
        res['_summary'] = {'funds': len(codes), 'ssh': ssh_probe_n + 1,
                           'rows': ins, 'missing_days': len(all_missing)}
        return res
    except Exception as e:
        for code in codes:
            res[code]['status'] = 'error'
            res[code]['message'] = str(e)
        res['_summary'] = {'funds': len(codes), 'ssh': '?', 'rows': 0, 'error': str(e)}
        return res


# [2026-12-24 东哥定] 弹窗第一步 SSH 探测结果短时缓存（复用探测结果，第二步不重复 SSH）。
# 对齐 ETFarb broad_db_sync.py 的「probe 复用」口径；单次探测结果 180s 内有效。
_probe_cache = {}
_PROBE_TTL_SEC = 180


def probe_arm_intraday():
    """[2026-12-24 东哥定] 弹窗第一步：单次 SSH 探测 ARM 可达性 + 分钟采样日期。

    绝不静默重试（单次 ssh 超时 _SSH_TIMEOUT=60s）：ssh 失败如实回报，
    由用户决定是否再点「重试」（对齐 ETFarb 交互）。
    成功时把每只基金的 ARM 日期字典缓存到 _probe_cache，供第二步复用、不重复 ssh。"""
    t0 = time.monotonic()
    try:
        arm_by_fund = _arm_dates_by_fund(ARM_SYNC_FUNDS, include_today=True)
    except Exception as e:  # noqa: BLE001
        return {'ssh_ok': False, 'ms': int((time.monotonic() - t0) * 1000),
                'remote': {}, 'probe_id': '', 'error': str(e)[:300]}
    all_dates = [d for ds in arm_by_fund.values() for d in ds]
    remote = {
        'latest_date': max(all_dates) if all_dates else '—',
        'funds': len(arm_by_fund),
        'dates_total': len(set(all_dates)),
    }
    probe_id = __import__('uuid').uuid4().hex[:12]
    now = time.monotonic()
    for k in list(_probe_cache):
        if now - _probe_cache[k]['ts'] > _PROBE_TTL_SEC:
            _probe_cache.pop(k, None)
    _probe_cache[probe_id] = {'ts': now, 'arm_by_fund': arm_by_fund, 'remote': remote}
    return {'ssh_ok': True, 'ms': int((time.monotonic() - t0) * 1000),
            'remote': remote, 'probe_id': probe_id, 'error': ''}


def _local_intraday_summary():
    """本地分钟采样的最新日期与覆盖基金数，供弹窗结论展示。"""
    try:
        conn = sqlite3.connect(LOCAL_DB)
        try:
            row = conn.execute(
                'SELECT MAX(date), COUNT(DISTINCT fund_code) FROM fund_intraday_quotes'
            ).fetchone()
            return {'latest_date': row[0] or '—', 'funds': row[1] or 0}
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return {'latest_date': '—', 'funds': 0}


def sync_arm_intraday_after_close(days=120, probe_id=None):
    """[2026-12-24 东哥定] 弹窗第二步：把 ARM 最近 N 个交易日【含当天】分钟线补回本机。

    probe_id 命中第一步探测缓存 ⇒ 复用 ARM 日期字典，跳过 ssh #1（仅拉缺口时 1 次 ssh）；
    未命中则自行查一次。与启动期 sync_arm_intraday_startup.py 复用同一套差集实现，
    唯一区别 include_today=True：盘后提前把当天拉回，次日启动 [1.2/3] 差集为空。

    返回 dict(ok, synced, up_to_date, rows, missing_days, ssh, elapsed_sec, reason, remote, local)，
    区分「已是最新 / 已更新 / 失败」三种结果，绝不抛异常。"""
    t0 = time.monotonic()
    try:
        cached = _probe_cache.get(probe_id) if probe_id else None
        if cached and time.monotonic() - cached['ts'] <= _PROBE_TTL_SEC:
            arm_by_fund = cached['arm_by_fund']
            remote = cached['remote']
        else:
            arm_by_fund = None
            remote = None
        res = sync_funds_recent_days(ARM_SYNC_FUNDS, days, include_today=True,
                                     arm_by_fund=arm_by_fund)
        s = res.get('_summary', {})
        err = s.get('error')
        rows = s.get('rows', 0)
        missing_days = s.get('missing_days', 0)
        local = _local_intraday_summary()
        base = {
            'ok': not bool(err), 'rows': rows, 'missing_days': missing_days,
            'ssh': s.get('ssh', '?'), 'elapsed_sec': round(time.monotonic() - t0, 1),
            'remote': remote or {}, 'local': local,
        }
        if err:
            return {**base, 'synced': False, 'up_to_date': False, 'reason': str(err)}
        if rows:
            return {**base, 'synced': True, 'up_to_date': False,
                    'reason': f'已补齐 {missing_days} 个缺失日、{rows} 条分钟线'}
        return {**base, 'synced': False, 'up_to_date': True,
                'reason': '本地已是最新，无需补数'}
    except Exception as e:  # noqa: BLE001
        return {'ok': False, 'synced': False, 'up_to_date': False, 'rows': 0,
                'missing_days': 0, 'ssh': '?', 'elapsed_sec': round(time.monotonic() - t0, 1),
                'reason': str(e), 'remote': {}, 'local': _local_intraday_summary()}


def sync_fund_recent_days(fund_code, days):
    """[2026-12-10 东哥定] 曲线「N 日视图」专用：按【单基金】补最近 N 个交易日缺失的分钟点。

    与 sync_missing_history_dates 的区别：后者按「全局日期差集」判断缺失（本机只要有任何基金
    有某日即不算缺），补不到「本基金缺、别的基金有」的日期——日本 4 只 12-08/09 正是这种情况
    （本机 161226 等有这些日，但日本基金只同步了 12-10）。本函数按本基金自己的日期判断，
    一次 ssh 拉回缺失日期，INSERT OR IGNORE 幂等、不删本机已有行、不覆盖。
    今天的点由现有单日按需同步负责（本函数查询窗口排除今天，与 _arm_history_dates 同规）。

    返回 dict(status, updated, dates, message)，失败不抛异常。

    [2026-12-22 B 重构] 内部改调批量版 sync_funds_recent_days([code], days)：
    - 缺失判断从「全局日期并集」改为「该基金自己的 ARM 日期」，不再虚报补 N 日；
    - 保持本函数签名与返回 dict 格式不变，兼容 dashboard_aggregator.py 曲线视图调用。"""
    try:
        code = str(fund_code)
        res = sync_funds_recent_days([code], days)
        out = res.get(code) or {'status': 'error', 'message': '批量同步未返回该基金结果'}
        # 去掉批量版私有键，保持返回 only status/updated/dates/message
        return {k: out.get(k) for k in ('status', 'updated', 'dates', 'message')}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


def sync_arm_intraday_to_local(fund_codes=None, date=None):
    """执行一次同步：ssh 在 ARM 端直连主库拉取当日关注基金分时 → 合并到本地。
    返回 dict(status, updated, message)。失败不抛异常。"""
    fund_codes = fund_codes or ARM_SYNC_FUNDS
    date = date or datetime.now().strftime('%Y-%m-%d')
    try:
        rows = _fetch_from_arm(fund_codes, date)
        # ARM 无当日数据时不删本地（避免误清空），直接返回
        if not rows:
            return {'status': 'ok', 'updated': 0, 'message': 'ARM 无当日数据，跳过'}

        # 以 ARM 为准：先删本地当日关注基金行，再整批写入，保证本地与 ARM 完全一致
        # （仅当 ARM 已拉到数据才执行删除，ARM 不可达时绝不清空本地）
        conn = sqlite3.connect(LOCAL_DB)
        cur = conn.cursor()
        placeholders = ','.join('?' * len(fund_codes))
        cur.execute(
            f'DELETE FROM fund_intraday_quotes WHERE date=? AND fund_code IN ({placeholders})',
            (date, *fund_codes)
        )
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        for row in rows:
            cur.execute('''
                INSERT INTO fund_intraday_quotes
                (fund_code, date, time, price, rt_val, premium, open_premium, close_premium,
                 lof_bid1, lof_ask1, etf_bid1, etf_ask1, off_val,
                 woody_val, woody_open_premium, woody_close_premium, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (*row, now))
        updated = len(rows)
        conn.commit()
        conn.close()
        return {'status': 'ok', 'updated': updated, 'message': f'同步 {updated} 条'}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


def sync_nifty_index_today(date=None):
    """[2026-12-18 东哥定] ARM nifty_index_quotes（Yahoo ^NSEI，ARM 采集）当日增量 → 本机。

    8000 图2 用它与 GIFT 期货同轴对照（期货=USD 合约，与现货有基差/时段/延迟差）。
    只 INSERT OR IGNORE（按 quote_ts_bj 去重），不删不覆盖；ARM 表未建/不可达 ⇒ 静默返回，不阻断曲线。
    """
    date = date or datetime.now().strftime('%Y-%m-%d')
    remote_py = (
        "python3 -c '"
        "import sys,sqlite3,csv;"
        'd="' + date + '";'
        'c=sqlite3.connect("' + ARM_REMOTE_DB + '");'
        'w=csv.writer(sys.stdout);'
        'q="SELECT quote_ts_bj,price,source,fetched_at FROM nifty_index_quotes WHERE substr(quote_ts_bj,1,10)=? ORDER BY quote_ts_bj";'
        '[w.writerow(["" if v is None else v for v in r]) for r in c.execute(q,[d])]'
        "'"
    )
    try:
        proc = subprocess.run(['ssh', 'arm', remote_py], capture_output=True, text=True,
                              timeout=_SSH_TIMEOUT)
        if proc.returncode != 0:
            return {'status': 'error', 'message': (proc.stderr or '').strip()[:200]}
        rows = [l for l in csv.reader(io.StringIO(proc.stdout)) if len(l) >= 4]
        if not rows:
            return {'status': 'ok', 'updated': 0}
        conn = sqlite3.connect(LOCAL_DB)
        try:
            cur = conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS nifty_index_quotes ("
                        "quote_ts_bj TEXT PRIMARY KEY, price REAL, source TEXT, fetched_at TEXT)")
            cur.executemany(
                "INSERT OR IGNORE INTO nifty_index_quotes(quote_ts_bj,price,source,fetched_at) "
                "VALUES (?,?,?,?)",
                [(r[0], float(r[1]) if r[1] else None, r[2], r[3]) for r in rows])
            conn.commit()
        finally:
            conn.close()
        return {'status': 'ok', 'updated': len(rows)}
    except Exception as e:  # noqa: BLE001
        return {'status': 'error', 'message': str(e)}


def ensure_history_ready(force: bool = False):
    """[2026-12-04 东哥定 架构级重构] 一次性「历史就绪」判断，取代原每 60s 反复同步当天。

    东哥口径（原话）：
    - 当天行情全部来自本机 3s tick，A股交易时段根本不需要 ARM 的当天分钟线；
    - 每天第一次启动时判断本地库是否已有基金的「历史（非今天）」分钟行情（=是否已从 ARM 同步过）：
      有 → 设 FLAG，永不再连 ARM；没有 → 从 ARM 补一次历史；
    - 确保 A股交易期间不会从 ARM 同步、不会报警影响交易。

    实现：
    - _history_ready FLAG 进程内一次置位（重启后重新判断），置位后所有调用秒回 skipped。
    - 交易时段（9:15-15:00 工作日）即使 FLAG 未置也直接跳过，零 ssh。
    - 本地已有任意非今天分钟行 → 直接置位（东哥选「本地有历史行即算已同步」）。
    - 本地完全无历史 → [2026-12-04 东哥补] ssh 查 ARM 全部历史日期，与本地取差集，
      只补本地缺失的那些日期（不补全量、不删本地已有行），一次 ssh 拉回缺失日期。
    - force=True 仅供手动「同步ARM」按钮绕过 FLAG 补数（此时已是人工确认，非自动行为）。
    """
    global _history_ready
    with _sync_lock:
        if _history_ready and not force:
            return {'status': 'skipped', 'message': '本地历史已就绪(FLAG)，不再连ARM'}
        if _is_a_share_session() and not force:
            return {'status': 'skipped', 'message': 'A股交易时段不连ARM（当天用本机3s tick）'}
        if _has_local_history() and not force:
            _history_ready = True
            return {'status': 'ok', 'message': '本地已有历史分钟数据，设FLAG不再同步'}
        try:
            # [2026-12-04 东哥定] 不再补「最近一天全量」，改为只补本地缺失日期的差集
            res = sync_missing_history_dates()
        except Exception as e:
            _fail_until_ts = time.monotonic() + _RETRY_BACKOFF_SEC
            return {'status': 'error', 'message': str(e)}
        if res.get('status') == 'ok':
            _history_ready = True
        return res


def ensure_synced_today():
    """[兼容别名] 旧调用点仍指向此函数；语义已改为一次性历史就绪判断。"""
    return ensure_history_ready()


def trigger_sync_async(fund_codes=None):
    """后台线程触发同步，不阻塞调用方。供启动钩子 / 路由内 fire-and-forget 使用。"""
    def _run():
        sync_arm_intraday_to_local(fund_codes)
    t = threading.Thread(target=_run, daemon=True)
    t.start()


