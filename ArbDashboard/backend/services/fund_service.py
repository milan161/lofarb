import logging
import threading
from services.fund.http_clients import (
    _SinaForceIPv4Adapter,
    _sina_session,
    _HOLDING_NAME_LOCK,
    _HOLDING_NAME_CACHE,
    _sanitize_json_floats,
    _scalar_level,
    _tencent_symbol_code,
    _fetch_holding_names,
    _EX_LABEL,
    _ZNB_EX,
    _rt_blank_reason,
    _fund_requires_futu,
    _normalize_empty_symbol,
)
from services.fund.yaml_registry import (
    _CONFIG_YAML_PATH,
    _FUNDS_WITH_SPOT_RATE,
    _FUNDS_SUB_CATEGORY,
    _YAML_TRADE_ETF,
    _YAML_TRADE_FUTURE,
    _YAML_VALUATION_PORTFOLIO,
    _DB_TRADE_ETF,
    _DB_TRADE_FUTURE,
    _TRADE_COLS_READY,
    _ensure_trade_columns,
    _ensure_holding_kind_column,
    _holding_kind_of,
    _trade_etf_of,
    _trade_future_of,
)
from services.fund.cache_store import (
    _FUTURES_CACHE_TTL,
    _futures_cache,
    BOND_ETF_CODES,
    DashboardCache,
    _dashboard_cache,
    _valuation_meta_cache,
    _daily_snapshot,
    _ensure_daily_snapshot,
)
from services.fund.fx_quotes import (
    _get_realtime_spot_fx,
    _get_realtime_jpy_spot_fx,
    _get_realtime_eur_spot_fx,
    _get_db_latest_spot,
)
from services.fund.futures_quotes import (
    _is_trading_day,
    _sina_field,
    _nk_quote_date,
    _quote_newer_than_base,
    SSEFuturesReader,
    _sse_reader,
    _get_ag0_future_quote,
    _get_m0_future_quote,
    _extract_sina_vwap,
    _futures_session_open,
    _in_day_session_window,
    _futures_row_stale,
    _get_futures_official_price,
    _FUTURES_DISPLAY_NAMES,
)
from services.fund.index_repo import (
    _clean_index_symbol,
    _is_hk_index_symbol,
    _is_a_share_index_symbol,
    _classify_index_symbol,
    _build_index_daily_backup,
    prefetch_index_changes,
    _fetch_realtime_indices,
)
from services.fund.close_price_guard import ClosePriceGuardMixin
from services.fund.history_and_meta import HistoryAndMetaMixin
from services.fund.dashboard_aggregator import DashboardAggregatorMixin

logger = logging.getLogger(__name__)


class FundService(
    ClosePriceGuardMixin,
    HistoryAndMetaMixin,
    DashboardAggregatorMixin,
):
    def __init__(self, db, market_data_service=None, config_service=None):
        self.db = db
        self.market_data_service = market_data_service
        self.config_service = config_service
        self._calculator = None
        # [AI-2026-08-26] 盘后兜底防并发锁（防 _step4_fetch_prices 子进程风暴）
        self._ensure_close_lock = threading.Lock()
        # [AI-2026-10-11 方案A·东哥拍板] 进程内「当日收盘价已补齐」记忆：拉齐后当天不再查 DB。
        #   本方法由**每次看板刷新**调用，原实现每次刷新都查一次 DB；跨天自动失效（比对日期字符串）。
        self._ensure_close_done_date = None
        # [2026-11-26 东哥定] trade_etf/trade_future DB 权威化：启动时幂等补列 + YAML 灌空列。
        #   一次性开销（模块级 flag 守），失败自动降级为读 YAML，不阻塞服务。
        _ensure_trade_columns(db)
        # [2026-11-28 东哥定] holding_kind 持仓穿透种类：幂等补列 + 灌值 + 缓存。
        _ensure_holding_kind_column(db)

    def _get_calculator(self):
        """懒加载估值计算器"""
        if self._calculator is None:
            try:
                from arbcore.calculators.dynamic_valuation import DynamicValuationCalculator
                self._calculator = DynamicValuationCalculator(self.db)
            except Exception as e:
                logger.error(f"初始化估值计算器失败: {e}")
        return self._calculator

