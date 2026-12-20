"""
[2026-07-31] 收盘后冻结实时估值快照 + 最后有效估值缓存
[AI-2026-10-09 东哥拍板] 冻结机制已全面取消（本模块大幅精简）：
- 不再拍 15:00 快照、不再写 rt_cache.json，rt_frozen/rt_frozen_note 恒为 None（字段保留，前端兼容）。
- 程序估值与时间无关，行情展示走数据驱动：有真实盘口→显示，无推送/无数据→"等待数据"（禁兜底）。
- 仅保留「盘后现价收敛」apply_post_close_price_convergence：
  ≥15:00 时把 realtime_price 收敛到官方收盘价 price，根治白银 AG0 夜盘源盘后残留当日
  tick(如1.985)被当现价的问题（原 2026-08-21 冻结逻辑中唯一保留的段落，一处根治）。
- [2026-12-15 东哥拍板 · 推翻 12-11 采样表口径] 新增「盘后估值冻结」apply_post_close_valuation：
  ≥15:00 时 rt_val 冻结到**看板 15:00 那一刻显示的实时估值快照**（dashboard_1500_snapshot 表，
  由 get_unified_dashboard_data 在盘后收敛之前拍下），并对快照里的基金打 rt_frozen「冻」标记。
  🔴 数据源从 fund_intraday_quotes 分钟采样表改为看板快照：采样表只覆盖 ~20 只 target_codes、
  时刻是分钟级（13:11/13:35…），导致只有个别基金带「冻」，不符"全看板统一冻结 15:00 显示值"。
  🔴 与 §5.1 被禁的冻结兜底**本质不同**：那是拿缓存假值兜底；这是读 15:00 真实拍下的看板值，
  是真实历史数据、可回看。快照里没有的基金 → 不动、不标（fail-closed，绝不臆造）。
- [2026-12-14 东哥拍板] 新增「盘后溢价收敛」apply_post_close_premium_from_official_close：
  ≥15:00 时 rt_premium 统一 = DB 官方收盘价 price / 已收敛的 15:00 rt_val − 1，
  盘中不动（仍为卖一砸单口径），两页（主看板/ETF轮动）由此同源同值。
"""
# [AI-2026-10-09] 精简：删除 JSON 原子写/路径常量/进程锁（rt_freeze.json、rt_cache.json 写入已随冻结机制一并取消）
import logging
from datetime import datetime

from services.dashboard_1500_snapshot import read_snapshot, read_latest_snapshot

logger = logging.getLogger(__name__)




def apply_post_close_price_convergence(result: list) -> None:
    """[AI-2026-10-09] 在 get_unified_dashboard_data() 末尾调用：盘后（≥15:00）「现价」收敛到官方收盘价。

    冻结机制（15:00 快照 rt_freeze.json / 最后有效缓存 rt_cache.json / rt_frozen 标记）已全面取消：
    估值不再被冻结值覆盖——盘后有真实行情就显示，无数据就是 None（前端"等待数据"），绝不兜底。
    仅保留本段「盘后现价收敛」（原 2026-08-21 FIX 的核心，一处根治）：
      所有 A股LOF（含白银161226 / 黄金原油QDII欧美等）盘后 realtime_price 应=官方收盘(price)，
      杜绝白银 AG0 夜盘源盘后仍返当日残留 tick(如1.985)被当现价。
    前端 涨跌幅/实时溢价 列均用 curPrice(=realtime_price) 计算，故一处改动同步修好，不碰其它列。
    """
    if datetime.now().hour < 15:
        return
    for item in result:
        _p = item.get('price')
        if _p is not None and _p != 0:
            item['realtime_price'] = _p


def apply_post_close_valuation(result: list, db=None) -> None:
    """[2026-12-15 东哥拍板 · 推翻 12-11 采样表口径] 盘后（≥15:00）把 rt_val 冻结到
    **看板 15:00 显示的实时估值快照**（dashboard_1500_snapshot 表）。

    🔴 数据源 = 看板自身在 15:00 那一刻显示的 rt_val（get_unified_dashboard_data 在
    盘后收敛之前拍下），不再从 fund_intraday_quotes 分钟采样表拼凑——后者只覆盖
    ~20 只 target_codes、时刻是分钟级（13:11/13:35…），导致只有个别基金带「冻」，
    与东哥要的「全看板统一冻结 15:00 显示值」不符。

    🔴 与 §5.1 被禁的"冻结兜底"本质不同：那是拿缓存旧值顶替；这是读 15:00 真实拍下的
    看板值，是真实历史数据、可回看。两页（主看板/ETF轮动）读同一张表 ⇒ 同源同值。

    fail-closed：当日无快照 / 快照里没这只基金 → 不动该基金 rt_val、不打「冻」，
    绝不臆造（东哥 12-15 拍板：今天 15:00 已过、没拍到 ⇒ 今天全部不冻）。

    就地修改 result；异常只 warning，绝不影响看板其它列。
    """
    now = datetime.now()
    if not result or db is None:
        return

    # [2026-12-20 东哥定] 非交易日（周末/节假日）全天显示「实时估值+冻」而非「休」：
    #   冻结值取最近一个交易日 15:00 真实拍下的看板估值（真实历史数据、可回看，
    #   与 §5.1 被禁的"缓存旧值兜底"本质不同）。冻结日写进 note，杜绝误当今日值。
    #   交易日盘中仍严格 hour<15 不冻，绝不用旧值冒充实时。
    try:
        from arbcore.utils import is_a_share_trading_day as _is_td
        _a_closed = not _is_td(now.date())
    except Exception:
        _a_closed = False  # 日历不可用 → 退回原口径（按 hour 判断）

    if _a_closed:
        today = now.strftime('%Y-%m-%d')
        try:
            snap_date, captured_at, by_code = read_latest_snapshot(db, before_date=today)
        except Exception as exc:
            logger.warning("[盘后冻结] 非交易日读最近快照失败（保留原值）: %s", exc)
            return
        if not by_code:
            logger.info("[盘后冻结] 非交易日无历史15:00快照 → 全部不冻（fail-closed）")
            return
        _freeze_note = (
            f"非交易日显示最近交易日 {snap_date} 15:00 的看板实时估值（拍于 {captured_at}），"
            f"非今日实时值，开市后自动恢复实时估值。"
        )
        _apply_frozen(result, by_code, _freeze_note, tag='非交易日')
        return

    # --- 交易日：仅盘后（≥15:00）冻结当日 15:00 看板快照（原逻辑不动） ---
    if now.hour < 15:
        return
    try:
        today = now.strftime('%Y-%m-%d')
        captured_at, by_code = read_snapshot(db, today)
    except Exception as exc:
        logger.warning("[盘后冻结] 读取当日15:00看板快照失败（本轮不冻结，保留原值）: %s", exc)
        return
    if not by_code:
        logger.info("[盘后冻结] 当日无15:00看板快照 → 全部不冻（fail-closed，不臆造）")
        return
    _freeze_note = (
        f"实时估值已冻结于当日 15:00 看板显示值（拍于 {captured_at}），"
        f"15:00 后不再随盘中行情变化。"
    )
    _apply_frozen(result, by_code, _freeze_note, tag='盘后')


def _apply_frozen(result: list, by_code: dict, note: str, tag: str = '盘后') -> None:
    """把快照里的 rt_val 就地冻结到 result 并打 rt_frozen 标记（两分支共用）。"""
    frozen = 0
    for item in result:
        code = str(item.get('fund_code') or '')
        snap = by_code.get(code)
        if not snap:
            continue  # 快照里没有 → fail-closed，不动不标
        try:
            _rt = float(snap.get('rt_val') or 0)
            if _rt <= 0:
                continue
            item['rt_val'] = round(_rt, 4)
            item['rt_frozen'] = True
            item['rt_frozen_note'] = note
            # [2026-12-20] 冻结成功 → 状态从 a_closed 升为 frozen：
            #   避免主看板顶部仍显示「休市」说明条、与表格里的「冻」值自相矛盾。
            item['rt_status'] = 'frozen'
            item['rt_status_text'] = '冻结估值'
            # 对冲腿 15:00 看板盘口（供展示/排障，不参与估值）
            for _key in ('etf_bid1', 'etf_ask1'):
                _v = snap.get(_key)
                if _v is not None and float(_v) > 0:
                    item[_key] = float(_v)
            frozen += 1
        except (TypeError, ValueError) as exc:
            logger.debug("[盘后冻结] %s 快照字段异常，跳过: %s", code, exc)
            continue
    if frozen:
        logger.info("[盘后冻结] %s: %d 只基金 rt_val 已冻结到15:00看板显示值", tag, frozen)


def apply_post_close_premium_from_official_close(result: list) -> None:
    """[2026-12-14 东哥拍板] 盘后（≥15:00）实时溢价统一按 DB 官方收盘价计算。

    口径（仅在盘后生效，盘中完全不动）：
      rt_premium = price / rt_val - 1
      · 分子 = DB official close（`unified_fund_history.price`，即主看板「收盘价」列）
      · 分母 = 已收敛到当日 15:00 真实采样的 rt_val（本函数在 apply_post_close_valuation 之后调用）

    为什么改：盘中 rt_premium = lof_ask1/rt_val−1（砸单开仓口径）；盘后 A 股无 live 盘口，
    `lof_ask1` 常缺失 ⇒ 后端 rt_premium=None ⇒ ETF轮动页显 '-'，而主看板屏幕用现价现算仍有值，
    两页分叉（实测 162411 卖一 1.664% vs 现价 1.421%）。盘后统一改用官方收盘价作分子，
    不依赖任何盘口字段：所有 price>0 且 rt_val>0 的基金都能出值，两页同源同值。

    🔴 盘中不调用本函数：盘中仍走卖一砸单口径，禁止用昨收冒充实时溢价。
    🔴 fail-closed：price 或 rt_val 缺失/非正 → 保持原值（None 显 '-'），绝不臆造。
    标记 `rt_premium_basis='close'` 供前端识别：盘后直接显示后端字段，不再用 realtime_price 现算。
    """
    if datetime.now().hour < 15:
        return
    if not result:
        return
    changed = 0
    for item in result:
        try:
            _p = float(item.get('price') or 0)
            _v = float(item.get('rt_val') or 0)
        except (TypeError, ValueError):
            continue
        if _p <= 0 or _v <= 0:
            continue
        item['rt_premium'] = round((_p / _v - 1) * 100, 3)
        item['rt_premium_basis'] = 'close'
        changed += 1
    if changed:
        logger.info("[盘后溢价] %d 只 rt_premium 已按官方收盘价/15:00估值计算", changed)
