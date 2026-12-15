"""
[2026-07-31] 收盘后冻结实时估值快照 + 最后有效估值缓存
[AI-2026-10-09 东哥拍板] 冻结机制已全面取消（本模块大幅精简）：
- 不再拍 15:00 快照、不再写 rt_cache.json，rt_frozen/rt_frozen_note 恒为 None（字段保留，前端兼容）。
- 程序估值与时间无关，行情展示走数据驱动：有真实盘口→显示，无推送/无数据→"等待数据"（禁兜底）。
- 仅保留「盘后现价收敛」apply_post_close_price_convergence：
  ≥15:00 时把 realtime_price 收敛到官方收盘价 price，根治白银 AG0 夜盘源盘后残留当日
  tick(如1.985)被当现价的问题（原 2026-08-21 冻结逻辑中唯一保留的段落，一处根治）。
- [2026-12-11 东哥拍板] 新增「盘后估值收敛」apply_post_close_valuation：
  ≥15:00 时把 rt_val/realtime_price 收敛到 fund_intraday_quotes 当日 15:00 的真实采样。
  🔴 与 §5.1 被禁的冻结兜底**本质不同**：那是拿缓存假值兜底；这是读数据库里 15:00 那一刻
  真实算出的估值（分母用当时 XOP 实时价，非昨收），是真实历史数据、可回看，与现价收敛同族。
- [2026-12-14 东哥拍板] 新增「盘后溢价收敛」apply_post_close_premium_from_official_close：
  ≥15:00 时 rt_premium 统一 = DB 官方收盘价 price / 已收敛的 15:00 rt_val − 1，
  盘中不动（仍为卖一砸单口径），两页（主看板/ETF轮动）由此同源同值。
"""
# [AI-2026-10-09] 精简：删除 JSON 原子写/路径常量/进程锁（rt_freeze.json、rt_cache.json 写入已随冻结机制一并取消）
import logging
from datetime import datetime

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
    """[2026-12-11 东哥拍板] 盘后（≥15:00）把 rt_val/现价收敛到 fund_intraday_quotes 当日 15:00 真实采样。

    🔴 与 §5.1 被禁的"冻结兜底"本质不同（东哥 12-11 明确拍板）：
      - 冻结兜底 = 把估值拍成快照缓存、拿旧值顶替 → 禁止；
      - 本函数   = 直接读数据库里 15:00 那一刻**真实算出的估值**（分母用当时 XOP/MCL 实时价，
        非昨收），是真实历史数据、可历史回看，与 apply_post_close_price_convergence 同族同调用点。

    为什么需要：美股 5×23 交易，A股 15:00 收盘后 XOP 仍在动（实测 15:00 bid=165.0 → 盘后 159.24）。
    若盘后估值引擎仍取实时 XOP，主看板与 ETF轮动会因两条数据路径算出不同的 rt_val（实测差 0.18%）。
    收敛到同一个 15:00 真实采样 ⇒ 两页逐字一致，且"跟着 LOF/ETF 收盘价走"（东哥口径）。

    取值优先级（每基金）：当日 time='15:00' 那条 > 当日最后一条有 rt_val 的分钟点。
    fail-closed：当日无采样（采样服务没跑/非交易日）→ 不动该基金，保留原值，绝不臆造。

    就地修改 result；异常只 warning，绝不影响看板其它列。
    """
    if datetime.now().hour < 15:
        return
    if not result or db is None:
        return
    try:
        today = datetime.now().strftime('%Y-%m-%d')
        conn = db._get_conn()
        try:
            # 一次查全部：当日每基金 15:00 优先、否则最后一条。用 time DESC 排序后按基金取第一条。
            rows = conn.execute(
                "SELECT fund_code, time, price, rt_val, etf_bid1, etf_ask1 "
                "FROM fund_intraday_quotes WHERE date=? AND rt_val>0 "
                "ORDER BY fund_code, (time='15:00') DESC, time DESC",
                (today,)).fetchall()
        finally:
            conn.close()
        # 每基金取第一条（15:00 命中则排最前，否则当日内最新）
        by_code = {}
        for r in rows:
            code = str(r[0]) if r[0] is not None else ''
            if code and code not in by_code:
                by_code[code] = r
    except Exception as exc:
        logger.warning("[盘后收敛] 读取当日15:00采样失败（本轮不收敛，保留原值）: %s", exc)
        return

    converged = 0
    for item in result:
        code = str(item.get('fund_code') or '')
        r = by_code.get(code)
        if not r:
            continue  # 当日无采样 → fail-closed，不动
        try:
            _rt = float(r[3]) if r[3] is not None else 0
            _px = float(r[2]) if r[2] is not None else 0
            if _rt > 0:
                item['rt_val'] = round(_rt, 4)
                # [2026-12-15 东哥定] 15:00 冻结标签：只在 rt_val 真正收敛到当日 15:00
                # 真实采样的行打标（估值逻辑一行不动，纯展示标记）。前端 Dashboard.vue
                # 已有 rt_frozen 渲染（"冻"徽标），后端此前恒 None 故一直不显示。
                item['rt_frozen'] = True
                item['rt_frozen_note'] = (
                    f"实时估值已冻结于当日 15:00 收盘（采样 {r[1]}），"
                    f"分母用当时真实行情，非昨收缓存；15:00 后不再随盘中行情变化。"
                )
                converged += 1
            if _px > 0:
                # 与现价收敛同口径：盘后现价 = 15:00 采样里的 LOF 收盘价
                item['realtime_price'] = round(_px, 4)
            # 对冲腿 15:00 价（供展示/排障；篮子主标的的买卖一）
            for _key, _idx in (('etf_bid1', 4), ('etf_ask1', 5)):
                _v = r[_idx]
                if _v is not None and float(_v) > 0:
                    item[_key] = float(_v)
            # 砸单口径 rt_premium = LOF卖一/rt_val−1（若该基金有 lof_ask1）
            _ask = item.get('lof_ask1')
            if _ask and float(_ask) > 0 and _rt > 0:
                item['rt_premium'] = round((float(_ask) / _rt - 1) * 100, 3)
        except (TypeError, ValueError) as exc:
            logger.debug("[盘后收敛] %s 采样字段异常，跳过: %s", code, exc)
            continue
    if converged:
        logger.info("[盘后收敛] %d 只基金 rt_val/现价已收敛到当日15:00真实采样", converged)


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
