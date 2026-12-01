"""MCL 实时行情切换隔离测试（不连真实 IB、不碰真实行情/DB）。

覆盖：
  1. normalize_month 合约月转换（新浪 4 位 YYMM → IB 6 位 YYYYMM）
  2. 三处取价函数 IB 优先：mock ib_mcl_quote.get_levels 返回实时三档
  3. IB 失败回退新浪：mock 抛异常 → 原新浪路径被调用（用 mock 拦 urlopen）
  4. MGC/其他品种不受影响：ib_mcl_quote 白名单只 MCL，本测试不触碰它们
  5. ib_mcl_quote 硬保护：placeOrder/globalCancel 抛异常、非实时 mode 拒绝
"""
import os
import sys
from unittest import mock

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

passed = 0
failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name}")


def main():
    print("=" * 68)
    print("MCL 实时行情切换测试（IB 优先 / 新浪回退 / 不碰 MGC）")
    print("=" * 68)

    from services import ib_mcl_quote as ibq

    # ── 1. 合约月转换 ──
    print("\n[1] 合约月转换")
    check("2701 -> 202701", ibq.normalize_month("2701") == "202701")
    check("2612 -> 202612", ibq.normalize_month("2612") == "202612")
    check("6位原样 202701", ibq.normalize_month("202701") == "202701")
    check("空串 -> 空串", ibq.normalize_month("") == "")

    # ── 5. 硬保护（不连 IB 也能测：直接调客户端方法）──
    print("\n[5] 硬保护 / 白名单")
    c = ibq._QuoteClient.__new__(ibq._QuoteClient)
    for fn in ("placeOrder", "globalCancel"):
        try:
            getattr(c, fn)()
            check(f"{fn} 抛异常", False)
        except RuntimeError:
            check(f"{fn} 抛异常", True)
    check("白名单只有 MCL", ibq.REALTIME_ROOTS == {"MCL"})

    # ── 2/3. holding_service 两处取价函数 ──
    print("\n[2/3] holding_service._fetch_cl_realtime / fetch_cl_quote_levels")
    from services.holding_service import HoldingService
    IB_LEVELS = (84.50, 84.48, 84.51, "2026-12-01 21:30:00")

    # 2a. _fetch_cl_realtime：IB 优先 → 返回 (last, time)
    with mock.patch.object(HoldingService, "_ib_mcl_levels", return_value=IB_LEVELS), \
         mock.patch("urllib.request.urlopen", side_effect=AssertionError("不应走新浪")):
        r = HoldingService._fetch_cl_realtime("2701")
        check("real: IB优先返回last/time", r == (84.50, "2026-12-01 21:30:00"))

    # 2b. _fetch_cl_realtime：IB 失败 → 回退新浪（mock urlopen 返回新浪串）
    import io
    sina_body = ('var hq_str_hf_CL2701="84.20,,84.18,84.22,84.20,84.20,21:20:00,'
                 'x,x,x,x,2026-12-01,x,0";').encode("gbk")
    with mock.patch.object(HoldingService, "_ib_mcl_levels", return_value=None), \
         mock.patch("urllib.request.urlopen", return_value=io.BytesIO(sina_body)):
        r = HoldingService._fetch_cl_realtime("2701")
        check("real: IB失败回退新浪价", r[0] == 84.20)

    # 3a. fetch_cl_quote_levels：IB 优先 → 三档原样返回
    HoldingService._CL_LEVELS_CACHE.clear()
    with mock.patch.object(HoldingService, "_ib_mcl_levels", return_value=IB_LEVELS), \
         mock.patch("urllib.request.urlopen", side_effect=AssertionError("不应走新浪")):
        r = HoldingService.fetch_cl_quote_levels("2702")
        check("levels: IB优先返回三档", r == IB_LEVELS)
    HoldingService._CL_LEVELS_CACHE.clear()

    # ── 4. sampler_service 曲线取价 ──
    print("\n[4] sampler_service._fetch_cl_quote")
    from services.intraday import sampler_service as ss
    ss._OIL_CL_CACHE.clear()
    with mock.patch("services.ib_mcl_quote.get_levels", return_value=IB_LEVELS), \
         mock.patch("urllib.request.urlopen", side_effect=AssertionError("不应走新浪")):
        r = ss.IntradaySamplerService._fetch_cl_quote("2703")
        check("curve: IB优先返回三档", r == IB_LEVELS)
    ss._OIL_CL_CACHE.clear()

    # sampler 回退
    sina_body2 = ('var hq_str_hf_CL2703="83.10,,83.08,83.12,83.10,83.10,21:10:00,'
                  'x,x,x,x,2026-12-01,x,0";').encode("gbk")
    with mock.patch("services.ib_mcl_quote.get_levels", side_effect=RuntimeError("IB down")), \
         mock.patch("urllib.request.urlopen", return_value=io.BytesIO(sina_body2)):
        r = ss.IntradaySamplerService._fetch_cl_quote("2703")
        check("curve: IB失败回退新浪价", r[0] == 83.10)
    ss._OIL_CL_CACHE.clear()

    print("\n" + "=" * 68)
    print(f"结果: PASS={passed}  FAIL={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
