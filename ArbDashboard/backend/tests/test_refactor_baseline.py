import inspect
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_ARB_DIR = os.path.abspath(os.path.join(_BACKEND_DIR, ".."))
_ROOT_DIR = os.path.abspath(os.path.join(_ARB_DIR, ".."))

for p in (_ROOT_DIR, _ARB_DIR, _BACKEND_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

_TMP_DIR = tempfile.mkdtemp(prefix="lofarb_test_")
_DB_PATH = os.path.join(_TMP_DIR, "arb_master.db")
os.environ["ARB_MASTER_DB"] = _DB_PATH
os.environ["ARB_SKIP_VENV_CHECK"] = "1"
os.environ["ARB_DASHBOARD_MODE"] = "1"

from arbcore.database.db_manager import DatabaseManager

DatabaseManager(_DB_PATH)
_conn = sqlite3.connect(_DB_PATH)
_conn.execute(
    "INSERT OR IGNORE INTO unified_fund_list (fund_code, fund_name) VALUES ('161129', 'TEST_OIL')"
)
_conn.execute(
    "INSERT OR IGNORE INTO fund_basket_weights (date, fund_code, underlying_symbol, weight) "
    "VALUES ('2026-12-01', '161129', 'USO', 1.0)"
)
_conn.commit()
_conn.close()

for _mod_name, _cls_name in (
    ("services.ledger_service", "LedgerService"),
    ("services.holding_service", "HoldingService"),
):
    if _mod_name not in sys.modules:
        _stub = types.ModuleType(_mod_name)
        setattr(_stub, _cls_name, MagicMock())
        sys.modules[_mod_name] = _stub

import backend.main as main_mod
import services.fund_service as fund_service_mod
from services.fund_service import FundService

EXPECTED_ROUTES = [
    (["GET"], "/api/bond/bp-data"),
    (["POST"], "/api/bond/bp-data"),
    (["GET"], "/api/bond/bp-override"),
    (["POST"], "/api/bond/bp-override"),
    (["POST"], "/api/bond/bp-override/clear"),
    (["GET"], "/api/config/categories"),
    (["GET"], "/api/config/data_sources"),
    (["POST"], "/api/config/data_sources/priority"),
    (["POST"], "/api/config/data_sources/update"),
    (["POST"], "/api/config/fees/upsert"),
    (["GET"], "/api/config/fees/{code}"),
    (["GET"], "/api/config/funds"),
    (["GET"], "/api/config/funds/export"),
    (["POST"], "/api/config/funds/import"),
    (["POST"], "/api/config/funds/upsert"),
    (["DELETE"], "/api/config/funds/{code}"),
    (["GET"], "/api/config/ib_core_symbols"),
    (["POST"], "/api/config/ib_core_symbols"),
    (["GET"], "/api/dashboard"),
    (["GET"], "/api/db/export_share"),
    (["GET"], "/api/etf-rotation/fx"),
    (["GET"], "/api/etf-rotation/history/{group_id}"),
    (["GET"], "/api/etf-rotation/list"),
    (["GET"], "/api/etf-rotation/prices"),
    (["GET"], "/api/exchange-rate"),
    (["GET"], "/api/fund/hedge_multipliers"),
    (["GET"], "/api/fund/oil-price-freshness"),
    (["POST"], "/api/fund/oil-refetch-prices"),
    (["POST"], "/api/fund/sync-freeze"),
    (["POST"], "/api/fund/sync-usa-etf"),
    (["GET"], "/api/fund/{code}/basket"),
    (["GET"], "/api/fund/{code}/hedge-exposure"),
    (["GET"], "/api/fund/{code}/history"),
    (["GET"], "/api/fund/{code}/holding-periods"),
    (["GET"], "/api/fund/{code}/holding-realtime"),
    (["GET"], "/api/fund/{code}/holding-recalc"),
    (["GET"], "/api/fund/{code}/holding-recalc-detail"),
    (["GET"], "/api/fund/{code}/holding-valuation"),
    (["GET"], "/api/fund/{code}/holding_rt_tick"),
    (["GET"], "/api/fund/{code}/holdings"),
    (["GET"], "/api/fund/{code}/intraday"),
    (["POST"], "/api/fund/{code}/reconcile_static_val"),
    (["GET"], "/api/fund/{code}/rt_premium_tick"),
    (["POST"], "/api/fund/{code}/sync-oil-static"),
    (["GET"], "/api/fund/{code}/valuation_meta"),
    (["GET"], "/api/funds/ag0_rt_val"),
    (["GET"], "/api/funds/commodity_rt_val"),
    (["GET"], "/api/funds/oil_rt_val"),
    (["GET"], "/api/funds/realtime_calc"),
    (["GET"], "/api/funds/realtime_detail"),
    (["GET"], "/api/funds/realtime_est"),
    (["GET"], "/api/funds/realtime_futures_calc"),
    (["GET"], "/api/market/global-overview"),
    (["GET"], "/api/market/historical/nav/{code}"),
    (["GET"], "/api/market/historical/price/{code}"),
    (["GET"], "/api/market/overview"),
    (["GET"], "/api/market/prev-close/{fund_code}"),
    (["GET"], "/api/market/realtime/{code}"),
    (["GET"], "/api/market/realtime_dual"),
    (["POST"], "/api/oil/sync-report-holdings"),
    (["POST"], "/api/oil_quarter/refresh"),
    (["GET"], "/api/oil_rt"),
    (["GET"], "/api/penetration/funds"),
    (["GET"], "/api/penetration/{fund_code}/{period}"),
    (["GET"], "/api/silver/ratio"),
    (["GET"], "/api/status"),
    (["POST"], "/api/sync/arm_intraday"),
    (["GET"], "/api/system/accounts"),
    (["POST"], "/api/system/accounts"),
    (["GET"], "/api/system/data-status"),
    (["GET"], "/api/system/maintenance-report"),
    (["GET"], "/api/system/milestones"),
    (["GET"], "/api/system/nav-status"),
    (["POST"], "/api/system/reconnect_engine"),
    (["POST"], "/api/system/reconnect_futu"),
    (["POST"], "/api/system/reconnect_galaxy"),
    (["POST"], "/api/system/reconnect_guojin"),
    (["POST"], "/api/system/reconnect_ib"),
    (["POST"], "/api/system/reconnect_tdx"),
    (["POST"], "/api/system/trigger/{task}"),
    (["GET"], "/api/tokyo/admin"),
    (["GET"], "/api/tokyo/diff"),
    (["POST"], "/api/tokyo/repush"),
    (["GET"], "/api/tokyo/status"),
    (["GET"], "/api/watchlist"),
    (["POST"], "/api/watchlist"),
    (["DELETE"], "/api/watchlist/{code}"),
]

EXPECTED_FUND_SERVICE_SIGS = {
    "__init__": "(self, db, market_data_service=None, config_service=None)",
    "_ensure_today_close_price": "(self) -> None",
    "_get_calculator": "(self)",
    "get_fund_basket": "(self, fund_code: str) -> List[Dict[str, Any]]",
    "get_fund_history": "(self, fund_code: str) -> List[Dict[str, Any]]",
    "get_fund_intraday": "(self, fund_code: str, date: str = None, days: int = 1) -> List[Dict[str, Any]]",
    "get_market_overview": "(self, market_data_service=None) -> Dict[str, Any]",
    "get_my_watchlist": "(self) -> List[str]",
    "get_realtime_valuation_detail": "(self, code: str) -> Optional[Dict[str, Any]]",
    "get_rt_premium_snapshot": "(self, code: str) -> Dict[str, Any]",
    "get_unified_dashboard_data": "(self, watchlist: List[str] = None, category: str = None) -> List[Dict[str, Any]]",
    "get_valuation_meta": "(self, code: str) -> dict",
}


class TestRefactorBaseline(unittest.TestCase):
    def test_all_http_routes_preserved(self):
        actual = sorted(
            [
                (sorted(getattr(r, "methods", []) or []), r.path)
                for r in main_mod.app.routes
                if getattr(r, "path", None) and getattr(r, "methods", None)
            ],
            key=lambda x: (x[1], tuple(x[0])),
        )
        self.assertEqual(actual, EXPECTED_ROUTES)

    def test_static_routes_precede_dynamic_routes(self):
        paths = [
            getattr(r, "path", "")
            for r in main_mod.app.routes
            if getattr(r, "path", None) and getattr(r, "methods", None)
        ]
        self.assertLess(
            paths.index("/api/fund/hedge_multipliers"),
            paths.index("/api/fund/{code}/valuation_meta"),
        )
        # /api/penetration/funds must not be shadowed by /api/penetration/{fund_code}/{period}
        # (different segment counts, both must exist)
        self.assertIn("/api/penetration/funds", paths)
        self.assertIn("/api/penetration/{fund_code}/{period}", paths)

    def test_fund_service_signatures_preserved(self):
        actual = {
            name: str(inspect.signature(fn))
            for name, fn in inspect.getmembers(FundService, predicate=inspect.isfunction)
        }
        self.assertEqual(actual, EXPECTED_FUND_SERVICE_SIGS)

    def test_fund_service_module_exports(self):
        for sym in (
            "FundService",
            "DashboardCache",
            "SSEFuturesReader",
            "_get_ag0_future_quote",
            "_get_m0_future_quote",
            "_fetch_realtime_indices",
            "prefetch_index_changes",
            "_ensure_daily_snapshot",
            "_get_realtime_spot_fx",
            "_get_realtime_jpy_spot_fx",
            "_get_realtime_eur_spot_fx",
        ):
            self.assertTrue(
                hasattr(fund_service_mod, sym),
                f"services.fund_service missing exported symbol: {sym}",
            )

    def test_attach_trade_side_degrades_gracefully_when_8001_offline(self):
        with patch("requests.post", side_effect=ConnectionError("8001 offline")), patch("core.middleware.is_dashboard_denied", return_value=False):
            payload = {"status": "ok", "message": "行情已连"}
            res = main_mod._attach_trade_side(dict(payload), "galaxy")
            self.assertEqual(res["status"], "ok")
            self.assertIn("trade_side", res)
            self.assertFalse(res["trade_side"]["ready"])
            self.assertEqual(res["trade_side"]["channel"], "galaxy")


    def test_all_routes_smoke_no_name_or_unbound_error(self):
        import re as _re
        from fastapi.testclient import TestClient

        client = TestClient(main_mod.app, raise_server_exceptions=True)
        bad = []
        with patch("requests.post", side_effect=ConnectionError("8001 offline")), patch("core.middleware.is_dashboard_denied", return_value=False):
            for methods, path in EXPECTED_ROUTES:
                url = _re.sub(r"\{[^}]+\}", "161129", path)
                for m in methods:
                    try:
                        if m == "GET":
                            resp = client.get(url, params={"code": "161129", "fund_code": "161129"})
                        elif m == "POST":
                            resp = client.post(url, json={})
                        elif m == "DELETE":
                            resp = client.delete(url)
                        else:
                            resp = client.request(m, url)
                        txt = resp.text
                        if "NameError" in txt or "is not defined" in txt or "has no attribute 'get_container'" in txt:
                            bad.append((m, path, f"SWALLOWED: {txt[:200]}"))
                    except (NameError, UnboundLocalError) as e:
                        bad.append((m, path, f"{type(e).__name__}: {e}"))
                    except Exception:
                        # 沙盒无外网/无私有模块或缺少真实数据导致的业务异常属预期
                        pass
        self.assertEqual(bad, [], f"Routes with NameError/UnboundLocalError: {bad}")

    def test_ast_zero_undefined_symbols(self):
        import ast
        import builtins
        import glob

        builtin_names = set(dir(builtins)) | {"__file__", "__name__", "__package__", "__doc__", "__spec__"}

        def collect_assigned(stmts):
            bound = set()
            def _walk(node):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    bound.add(node.name)
                    return
                if isinstance(node, (ast.Lambda, ast.Global)):
                    return
                if isinstance(node, ast.Import):
                    for a in node.names:
                        bound.add(a.asname or a.name.split(".")[0])
                    return
                if isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        if a.name != "*":
                            bound.add(a.asname or a.name)
                    return
                if isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        for n in ast.walk(tgt):
                            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                                bound.add(n.id)
                elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                    if isinstance(node.target, ast.Name):
                        bound.add(node.target.id)
                elif isinstance(node, (ast.For, ast.AsyncFor)):
                    for n in ast.walk(node.target):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            bound.add(n.id)
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        if item.optional_vars:
                            for n in ast.walk(item.optional_vars):
                                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                                    bound.add(n.id)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    bound.add(node.name)
                elif isinstance(node, ast.NamedExpr):
                    bound.add(node.target.id)
                for child in ast.iter_child_nodes(node):
                    _walk(child)
            for s in stmts:
                _walk(s)
            return bound

        all_issues = []
        patterns = ("main.py", "api/*.py", "core/*.py", "scheduler/runtime_tasks.py",
                    "services/runtime_helpers.py", "services/fund_service.py", "services/fund/*.py")
        for pat in patterns:
            for path in sorted(glob.glob(os.path.join(_BACKEND_DIR, pat))):
                with open(path, "r", encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), filename=path)
                mod_bound = builtin_names | collect_assigned(tree.body)
                def _check(node, env, comp_env=frozenset()):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for d in node.decorator_list:
                            _check(d, env, comp_env)
                        for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                            _check(d, env, comp_env)
                        args = {a.arg for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs}
                        if node.args.vararg: args.add(node.args.vararg.arg)
                        if node.args.kwarg: args.add(node.args.kwarg.arg)
                        fn_env = env | args | collect_assigned(node.body)
                        for s in node.body:
                            _check(s, fn_env, comp_env)
                        return
                    if isinstance(node, ast.ClassDef):
                        for b in node.bases + node.keywords:
                            _check(b, env, comp_env)
                        cls_env = env | collect_assigned(node.body)
                        for s in node.body:
                            _check(s, cls_env, comp_env)
                        return
                    if isinstance(node, ast.Lambda):
                        la = {a.arg for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs}
                        if node.args.vararg: la.add(node.args.vararg.arg)
                        if node.args.kwarg: la.add(node.args.kwarg.arg)
                        _check(node.body, env | la, comp_env)
                        return
                    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                        cv = set(comp_env)
                        for g in node.generators:
                            _check(g.iter, env, cv)
                            for n in ast.walk(g.target):
                                if isinstance(n, ast.Name):
                                    cv.add(n.id)
                            for cond in g.ifs:
                                _check(cond, env, cv)
                        if isinstance(node, ast.DictComp):
                            _check(node.key, env, cv)
                            _check(node.value, env, cv)
                        else:
                            _check(node.elt, env, cv)
                        return
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                        if node.id not in env and node.id not in comp_env:
                            all_issues.append((os.path.relpath(path, _BACKEND_DIR), node.lineno, node.id))
                        return
                    for child in ast.iter_child_nodes(node):
                        _check(child, env, comp_env)
                for s in tree.body:
                    _check(s, mod_bound)
        self.assertEqual(all_issues, [], f"AST undefined symbols found: {all_issues}")

    def test_ensure_daily_snapshot_loads_rates(self):
        from services.fund.cache_store import _daily_snapshot, _ensure_daily_snapshot
        _daily_snapshot["loaded"] = False
        conn = sqlite3.connect(_DB_PATH)
        conn.execute(
            "INSERT OR REPLACE INTO exchange_rate (date, usd_cny_mid, jpy_cny_mid, eur_cny_mid) "
            "VALUES ('2026-12-05', 7.25, 0.048, 7.65)"
        )
        conn.commit()
        try:
            with patch("services.fund.fx_quotes._get_realtime_spot_fx", return_value=7.26),                  patch("services.fund.fx_quotes._get_realtime_jpy_spot_fx", return_value=0.049),                  patch("services.fund.fx_quotes._get_realtime_eur_spot_fx", return_value=7.66):
                _ensure_daily_snapshot(conn)
        finally:
            conn.close()
        self.assertTrue(_daily_snapshot["loaded"])
        self.assertAlmostEqual(_daily_snapshot["usd_cny_mid"], 7.25)

if __name__ == "__main__":
    unittest.main()
