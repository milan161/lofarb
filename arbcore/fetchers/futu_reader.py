# -*- coding: utf-8 -*-
"""
futu_reader.py - 富途行情读取器模块

复用自 LOFarb 项目，已稳定运行
功能：通过富途 OpenD 获取美股/港股实时行情
"""

import time
import threading
import logging
from arbcore.utils import silent_failures

logger = logging.getLogger(__name__)

# 尝试导入富途API
try:
    from futu import OpenQuoteContext, SubType, Session
    FUTU_AVAILABLE = True
except ImportError:
    FUTU_AVAILABLE = False
    logger.warning("[WARNING] 未安装 futu-api 库，富途读取器不可用 (pip install futu-api)")


# [AI-2026-08-06] 把 futu SDK 自带的文件日志从 DEBUG 降到 WARNING。
# 根因：futu/common/ft_logger.py 中 FTLog.__init__ 默认 _file_level=logging.DEBUG，
# 每次行情 tick 都往 ~/.com.futunn.FutuOpenD/Log/py_YYYY_MM_DD.log 写 DEBUG，
# 且其 TimedRotatingFileHandler(backupCount=20) 最坏可留 20 份 GB 级文件。
# ARM 上 5 天累积到 5.2G（单文件最大 2.4G），磁盘 7%→21%，故在此源头降级。
# 只降"写文件"级别，控制台 (FTConsoleLog) 保持原样，不影响任何行情功能与错误可见性。
def _silence_futu_sdk_file_log():
    if not FUTU_AVAILABLE:
        return
    try:
        # 标准 logging 层面拦截（即使 SDK 内部 gate 放行，这里也会过滤掉）
        logging.getLogger('FTFileLog').setLevel(logging.WARNING)
        # SDK 内部 gate + handler 层面同步降级，省掉字符串格式化开销
        from futu.common.ft_logger import logger as _ft_logger
        _ft_logger._file_level = logging.WARNING
        file_handler = getattr(_ft_logger, 'fileHandler', None)
        if file_handler is not None:
            file_handler.setLevel(logging.WARNING)
    except Exception as exc:
        # 仅日志降噪失败，不能影响主流程
        logger.warning(f"[FUTU] SDK 文件日志降级失败（不影响行情）: {exc}")


_silence_futu_sdk_file_log()


class FutuReader:
    """富途行情长连接读取器
    
    复用自 LOFarb 项目的稳定实现
    支持夜盘、盘前、盘后行情获取
    """

    # [AI-2026-09-22] 订阅标的硬上限（额度收口）。
    # [AI-2026-10-10] 东哥拍板：砍掉 QUOTE 订阅（不需要"最新价" last），只保留 ORDER_BOOK
    # 取真实买卖盘口（bid/ask 五档）。每标的额度从 2（QUOTE+ORDER_BOOK）降到 1（仅 ORDER_BOOK），
    # 故硬上限从 50 升至 100，对齐富途平台 100 额度上限。
    FUTU_MAX_SUBSCRIBABLE = 100

    # [2026-12-09 东哥定·残档 fail-closed] 同一标的两次"报价是否还活着"的校验间隔。
    # 判据见 _fetch_snapshot_sanity 的 docstring。60s 意味着最坏 60s 后才发现某标的变残档，
    # 相比"残档能骗 10 小时"已经是数量级改善；再短就纯烧接口额度了。
    STALE_CHECK_INTERVAL = 60.0

    # [2026-12-09 东哥定·残档 fail-closed] 盘口价差超过该百分比 ⇒ 视为"富途没给出可用盘口"。
    # 阈值依据（2026-12-09 17:58 北京实测 18 只标的的快照价差）：
    #   可信一侧：GLD/SPY/QQQ/USO/SLV/TLT/IWM 0.01~0.04、EEM 0.31、XBI 0.64、XLY 0.76、XLE 0.77
    #   垃圾一侧：VGT 1.29、PDBC 1.53、XOP 1.76、OIH 4.15、DBA 19.3、PDBA 28.0、COMT 27.9
    #   分界线落在 0.77 与 1.29 之间 ⇒ 取 1.0，两侧各留 ~0.25pp 余量。
    # 宁可误拦（界面显示"富途无报价"、不算折溢价率）也不能误放：
    # 拿 1.76% 的假价差去算折溢价率，会把 162411 的溢价率从 +0.995% 算成 +1.793%/−1.123%，
    # 制造"假没机会"从而漏掉平仓——这才是真正的钱。
    STALE_SPREAD_MAX_PCT = 1.0

    @staticmethod
    def to_futu_code(symbol):
        """标的符号 → 富途代码（US.XXX / HK.XXXXX）；不适用富途返回 None。

        [AI-2026-09-22] 从 _get_prices_impl 内联逻辑抽出。白名单构建与订阅走同一函数，
        保证"白名单里允许的代码"与"实际提交订阅的代码"逐字一致（两套归一化会错配）。
        规则沿用原实现：去 ^ 前缀 / 去 -EU|-JP|-HK 后缀；5 位纯数字 → HK；
        2-6 位纯字母 → US；其余（A股 6 位、LSE 的 BRNT.L/CRUD.L、东京 2644.T 等）→ None。
        """
        import re as _re
        if not symbol:
            return None
        clean = str(symbol).strip().lstrip('^')
        for suffix in ('-EU', '-JP', '-HK'):
            if clean.endswith(suffix):
                clean = clean[:-len(suffix)]
                break
        if _re.match(r'^[0-9]{5}$', clean):
            return f"HK.{clean}"
        if _re.match(r'^[A-Za-z]{2,6}$', clean):
            return f"US.{clean}"
        return None

    def set_subscription_allowlist(self, symbols) -> int:
        """注入订阅白名单（调用方应为 DB 权威篮子 ∪ IB 核心池）。

        [AI-2026-09-22] 额度收口的根因修复：非白名单标的在订阅入口(_get_prices_impl)
        与盘口入口(_fetch_order_book)直接被丢弃，不吃 QUOTE / ORDER_BOOK 额度，
        因此不会再出现"第 101 个标的把整批订阅拖垮 → 清 ctx → 重连 → 盘口订阅全丢"的连锁。

        空列表视为"不启用"（保持旧行为），避免上游 DB 查询失败时把订阅全禁掉。
        返回实际生效的标的数。
        """
        codes = set()
        for s in (symbols or []):
            c = self.to_futu_code(s)
            if c:
                codes.add(c)
        if not codes:
            logger.warning("[富途] 白名单为空，不启用订阅白名单（保持旧行为，不做额度限制）")
            self.subscription_allowlist = None
            return 0
        ordered = sorted(codes)
        if len(ordered) > self.FUTU_MAX_SUBSCRIBABLE:
            over = ordered[self.FUTU_MAX_SUBSCRIBABLE:]
            ordered = ordered[:self.FUTU_MAX_SUBSCRIBABLE]
            logger.error(
                f"[富途] 白名单 {len(codes)} 个标的超过硬上限 {self.FUTU_MAX_SUBSCRIBABLE}"
                f"（1 标的 = 1 额度，仅 ORDER_BOOK）→ 以下 {len(over)} 个不订阅: {', '.join(over)}")
        self.subscription_allowlist = set(ordered)
        logger.info(f"[富途] 订阅白名单已生效: {len(ordered)} 个标的"
                    f"（预计额度占用 ~{len(ordered)}/100）")
        return len(ordered)

    def _is_allowed(self, futu_code) -> bool:
        """白名单校验；未注入白名单(None)时一律放行"""
        if self.subscription_allowlist is None:
            return True
        return futu_code in self.subscription_allowlist

    def is_subscribable(self, symbol) -> bool:
        """该标的是否在富途可订阅范围内（白名单未注入时一律 True）。

        [AI-2026-09-22] 供上游熔断判定使用。白名单外的标的是"设计内不订阅"
        （非 DB 权威篮子 / IB 核心池），拿不到价属预期结果，不应计入富途熔断——
        否则暂停基金的标的每轮请求都会记失败，形成"禁用↔恢复"抖动并污染日志。
        """
        if self.subscription_allowlist is None:
            return True
        code = self.to_futu_code(symbol)
        if code is None:
            return False
        return code in self.subscription_allowlist

    def __init__(self, host='127.0.0.1', port=11111, max_retries=3, connect_timeout=5):
        """
        Args:
            host: 富途 OpenD 地址
            port: 富途 OpenD 端口
            max_retries: 最大连接尝试次数（默认3次）
            connect_timeout: 每次连接的超时秒数（默认5秒）
        """
        self.ctx = None
        self.host = host
        self.port = port
        self.max_retries = max_retries
        self.connect_timeout = connect_timeout
        self.prices = {}  # {symbol: {'bid': ..., 'ask': ..., 'last': 0.0}}
        self._order_book_subscribed = set()  # [AI-2026-08-03] ORDER_BOOK 订阅跟踪（get_order_book 取真实盘口用）
        self._order_book_needed = set()  # [AI-2026-09-21] 持久记录"需盘口订阅的标的"，重连后据此批量补订 ORDER_BOOK（重连不清空，区别于 _order_book_subscribed）
        # [AI-2026-09-22] 订阅白名单（额度收口）：见 set_subscription_allowlist()。
        # None = 不启用（保持旧行为）；非 None = 只允许订阅集合内标的，白名单外直接丢弃。
        self.subscription_allowlist = None
        self._blocked_logged = set()  # 白名单拦截日志去重（每进程每标的一次，防盘中刷屏）
        # [2026-12-09 东哥定·残档 fail-closed] 富途对部分美股 ETF（XOP/OIH/XLE…）的 ORDER_BOOK
        #   会给"残档"：bid/ask 是几小时前 RTH 收盘那一刻的缓存值，且长时间纹丝不动。
        #   实测 XOP：ORDER_BOOK 恒 167.65/172.86（价差 3.06%），而 get_market_snapshot 的
        #   bid_price/ask_price 都是 0 —— 富途自己都不认为它有有效买一卖一。
        #   这种价一旦进估值，折溢价率会整块跑偏（162411 实测从真实的 +0.995%
        #   偏到 +1.793%（用残档 bid）或 −1.123%（用残档 ask）），危害是"假没机会"，
        #   比拿不到价更危险。故一律 fail-closed：从 self.prices 剔除，绝不下发。
        #   _book_stale:      {富途代码: 最近一次快照校验的结论(True=残档)}
        #   _book_stale_ts:   {富途代码: 判定为残档的时刻}，供上游/界面标注"富途无报价"
        #   _stale_check_ts:  {富途代码: 上次校验时刻}，做 STALE_CHECK_INTERVAL 节流
        self._book_stale = {}
        self._book_stale_ts = {}
        self._stale_check_ts = {}
        self.last_connect_time = 0
        self.last_log_time = 0
        self.connected = False  # [AI-2026-07-15] 实时连接标志（与 IB 一致），reconnect 成功=True，断开=False
        self.disabled = True  # [V10.0] 启动时不自动连接，用户点击页面"富途"按钮才重连
        self.session_closed = False  # [AI-2026-08-04] A股非交易时段门禁标志，上游据此跳过熔断计数
        self._lock = threading.Lock()  # [V10.13] 多线程并发保护
        
        # [V10.0] 不再启动后台连接线程，用户手动触发 reconnect() 即可
    
    @staticmethod
    def _connect_with_timeout(host, port, timeout=5):
        """
        用线程包装 OpenQuoteContext 连接，超时则放弃。
        解决 futu-api 底层 C 层无超时参数的问题。
        """
        result = [None]
        error = [None]
        timed_out = [False]  # [AI-2026-09-21] 超时兜底：后台线程若建好 ctx 但外层已超时，由后台自行 close，避免泄漏无引用的连接

        def _do_connect():
            try:
                import futu
                futu.SysConfig.set_all_thread_daemon(True)
                futu.SysConfig.set_client_info('ArbDashboard', 1)
                ctx = futu.OpenQuoteContext(host=host, port=port)
                if timed_out[0]:
                    # 外层已超时，这个连接没被采用，立刻关闭回收，杜绝后台泄漏
                    try:
                        ctx.close()
                    except BaseException as e:
                        silent_failures.note('arbcore.fetchers.futu_reader._do_connect', e)
                    return
                result[0] = ctx
            except Exception as e:
                error[0] = e

        t = threading.Thread(target=_do_connect, daemon=True)
        t.start()
        t.join(timeout=timeout)

        if t.is_alive():
            # 连接还在进行中，说明超时了
            timed_out[0] = True  # 通知后台线程：你建好的连接请自行 close
            raise Exception(f"富途 OpenD 连接超时 ({timeout}秒)，请检查富途 OpenD 是否运行在 {host}:{port}")

        if error[0]:
            raise error[0]

        if result[0] is None:
            raise Exception("富途连接返回 None")

        return result[0]
        
    @staticmethod
    def _call_with_timeout(fn, timeout=10):
        """
        [AI-2026-08-26] 给富途请求调用加超时，防半开连接挂死。
        复用 _connect_with_timeout 的线程包装模式：OpenD 半开连接（TCP 挂着但不响应）时，
        SDK 的 subscribe/get_stock_quote/get_order_book 会无限阻塞且不报错，
        一旦发生会把整个 get_prices（含估值线程）拖死。这里统一包一层，
        超时抛 TimeoutError，由调用方清 ctx 走懒重连。
        """
        result = {}

        def _do():
            try:
                result['value'] = fn()
            except Exception as e:
                result['error'] = e

        t = threading.Thread(target=_do, daemon=True)
        t.start()
        t.join(timeout=timeout)

        if t.is_alive():
            raise TimeoutError(f"富途请求超时 ({timeout}s)")
        if 'error' in result:
            raise result['error']
        return result.get('value')

    def _try_connect_silent(self):
        """
        静默尝试连接富途 OpenD（不输出 INFO 日志，只在失败时 WARNING）
        最多尝试 max_retries 次，每次失败后 sleep 1 秒再试
        成功后 ctx 不为 None，disabled = False
        全部失败后 disabled = True，ctx = None
        """
        if self.disabled:
            return
        
        for attempt in range(1, self.max_retries + 1):
            try:
                import futu
                futu.SysConfig.set_all_thread_daemon(True)
                futu.SysConfig.set_client_info('ArbDashboard', 1)
            except BaseException as e:
                silent_failures.note('arbcore.fetchers.futu_reader._try_connect_silent', e)
            
            try:
                # [AI-2026-09-21] 重连前先关闭旧 ctx，否则旧 socket 泄漏 → OpenD 侧 CLOSE-WAIT 堆积
                # → 撑满连接槽后被 OpenD 踢(RemoteClose) → 又重连又泄漏，恶性循环（断连根因）。
                old_ctx = self.ctx
                self.ctx = None  # 先解绑，避免重连异常时旧引用丢失导致 socket 泄漏
                if old_ctx is not None:
                    try:
                        old_ctx.close()
                        logger.debug("[富途] 重连前已关闭旧 ctx（释放旧连接）")
                    except BaseException as e:
                        silent_failures.note('arbcore.fetchers.futu_reader._try_connect_silent', e)
                self.ctx = FutuReader._connect_with_timeout(self.host, self.port, timeout=5)
                self._order_book_subscribed = set()  # [AI-2026-08-06] 重建 ctx 必须同步清空 ORDER_BOOK 订阅集合，否则新连接无盘口订阅、_fetch_order_book 跳过订阅直取空盘口→bid/ask 永久为 None
                logger.info(f"{'='*50}\n[富途] 连接成功 (第 {attempt} 次尝试)\n{'='*50}")
                self.disabled = False
                self.connected = True  # [AI-2026-07-15] 跟踪实时连接状态（与 IB 一致）
                self._rebuild_order_book_subscriptions()  # [AI-2026-09-21] 新 ctx 建好后立即批量补订 ORDER_BOOK
                return
            except Exception as e:
                if attempt < self.max_retries:
                    logger.debug(f"[富途] 连接尝试 {attempt}/{self.max_retries} 失败: {e}")
                    time.sleep(1)
                else:
                    logger.warning(f"[富途] 连接失败（已尝试 {self.max_retries} 次），OpenD 可能未起/重启中，将自动重试。")
                    self.disabled = False  # [AI-2026-08-04] 不自永禁，改由懒重连(30s节流)自动恢复
                    self.ctx = None
                    self.connected = False  # [AI-2026-07-15] 与 IB 一致
                    # [AI-2026-08-26] 断连保留最后价格缓存供估值降级（旧实现清空 prices 会导致
                    # 断连期间估值拿不到任何数据）；"是否有新数据"由上游判断，前端状态以 connected 为准
    
    def reconnect(self):
        """
        手动重连（供用户点击"富途"按钮时调用）
        重置 disabled 标志，重新尝试连接
        返回 (success: bool, message: str)
        """
        with self._lock:  # [AI-2026-07-15] 加锁防止与 _get_prices_impl 并发冲突
            # [AI-2026-07-15] 总是先关闭旧连接再重连，避免 ctx 残留导致"已经连接"跳过
            if self.ctx is not None:
                try:
                    self.ctx.close()
                except BaseException as e:
                    silent_failures.note('arbcore.fetchers.futu_reader.reconnect', e)
                self.ctx = None
            logger.info("[富途] 用户手动触发重连...")
            self.disabled = False
            self.last_connect_time = 0  # 清除冷却时间
        
        for attempt in range(1, self.max_retries + 1):
            try:
                import futu
                futu.SysConfig.set_all_thread_daemon(True)
                futu.SysConfig.set_client_info('ArbDashboard', 1)
            except BaseException as e:
                silent_failures.note('arbcore.fetchers.futu_reader.reconnect', e)
            
            try:
                self.ctx = FutuReader._connect_with_timeout(self.host, self.port, timeout=5)
                self._order_book_subscribed = set()  # [AI-2026-08-06] 重建 ctx 必须同步清空 ORDER_BOOK 订阅集合（同 _try_connect_silent），否则新连接盘口订阅丢失、bid/ask 永久 None
                self.disabled = False
                self.connected = True  # [AI-2026-07-15] 与 IB 一致
                self._rebuild_order_book_subscriptions()  # [AI-2026-09-21] 新 ctx 建好后立即批量补订 ORDER_BOOK
                # [AI-2026-08-17] reconnect 只建连接不拉价，会导致后端状态为"富途(无数据)"、前端按钮不变绿。
                # 连接成功后立即拉一次常见标的，把 prices 填充上，状态立刻变成 Ready。
                try:
                    self.get_prices(['GLD', 'XOP', 'QQQ', 'SPY', 'USO'])
                except Exception as fetch_err:
                    logger.debug(f"[富途] 重连后首次拉价失败: {fetch_err}")
                logger.info(f"[富途] 手动重连成功 (第 {attempt} 次)")
                return True, f"富途连接成功 (第 {attempt} 次尝试)"
            except Exception as e:
                logger.warning(f"[富途] 重连失败 (第 {attempt}/{self.max_retries} 次): {e}")
                self.ctx = None
                if attempt < self.max_retries:
                    time.sleep(1)
        
        self.disabled = False  # [AI-2026-08-04] 不自永禁，OpenD 恢复后懒重连自动恢复
        self.connected = False  # [AI-2026-07-15] 与 IB 一致
        # [AI-2026-08-26] 断连保留最后价格缓存供估值降级（不清空 prices）
        logger.warning("[富途] 手动重连失败（已尝试 {} 次），将自动重试，请确认富途 OpenD 已启动".format(self.max_retries))
        return False, f"富途重连失败（已尝试 {self.max_retries} 次），请确认富途 OpenD 已启动"
    
    def close(self):
        """关闭连接"""
        if self.ctx:
            try:
                self.ctx.close()
            except BaseException as e:
                silent_failures.note('arbcore.fetchers.futu_reader.close', e)
            self.ctx = None
        self.connected = False  # [AI-2026-07-15] 与 IB 一致
        logger.info("[富途] 已关闭连接")
    
    def get_prices(self, symbols):
        if not FUTU_AVAILABLE:
            return False, "未安装 futu-api 库", self.prices

        if self.disabled:
            return False, "富途API已被禁用（启动时连接失败，请点击页面'富途'标签重试）", self.prices

        # [AI-2026-08-04] 原美股/港股盘口展示窗口门禁（8:30-16:00）仅服务 IB（未购买行情）。
        # [AI-2026-08-19] 东哥确认：富途促销期全时段免费实时行情（含盘前/夜盘/现在），
        # 故富途不再受 is_quote_window 限制，全时段可取。
        # [AI-2026-10-09] 东哥拍板：is_quote_window 时间门禁整体取消（行情展示走数据驱动：
        # 有真实盘口→显示，无数据→"等待数据"）。IB 路径的门禁已一并移除，
        # is_quote_window 现仅剩账本浮动跟盘在用（2026-12-07 起在 8001：
        #   LOFTrader/backend/services/ledger/pnl.py；8000 侧的 ledger_service 已删除）
        #   ——勿在此处重新加回门禁。
        self.session_closed = False

        with self._lock:  # [V10.13] 多线程并发保护
            return self._get_prices_impl(symbols)
    
    def _get_prices_impl(self, symbols):
        """get_prices 的实际实现，由 _lock 保护"""
        try:
            # ctx 为 None 说明还没连接或已断开，尝试连接
            if self.ctx is None:
                # 限制连接频率，避免频繁重连
                if time.time() - self.last_connect_time < 30:
                    return False, "富途API未运行 (等待重连...)", self.prices
                self.last_connect_time = time.time()
                
                # 最多尝试 max_retries 次连接
                connected = False
                for attempt in range(1, self.max_retries + 1):
                    try:
                        # [AI-2026-09-21] 懒重连前先关闭旧 ctx（同 _try_connect_silent），断 socket 泄漏
                        old_ctx = self.ctx
                        self.ctx = None
                        if old_ctx is not None:
                            try:
                                old_ctx.close()
                                logger.debug("[富途] 懒重连前已关闭旧 ctx（释放旧连接）")
                            except BaseException as e:
                                silent_failures.note('arbcore.fetchers.futu_reader._get_prices_impl', e)
                        self.ctx = FutuReader._connect_with_timeout(self.host, self.port, timeout=5)
                        self._order_book_subscribed = set()  # [AI-2026-08-06] 懒重连建新 ctx 必须同步清空 ORDER_BOOK 订阅集合（同前），否则新连接盘口订阅丢失、bid/ask 永久 None
                        connected = True
                        logger.info(f"[富途] 连接成功 (第 {attempt} 次)")
                        self.disabled = False
                        self.connected = True  # [AI-2026-07-15] 与 IB 一致
                        self._rebuild_order_book_subscriptions()  # [AI-2026-09-21] 新 ctx 建好后立即批量补订 ORDER_BOOK
                        break
                    except Exception as connect_err:
                        logger.warning(f"[富途] 连接失败 (第 {attempt}/{self.max_retries} 次): {connect_err}")
                        self.ctx = None
                        if attempt < self.max_retries:
                            time.sleep(1)
                
                if not connected:
                    # [AI-2026-08-04] 连接多次失败（OpenD 未起/重启中）：标记断开而非永久禁用，
                    # 下次 get_prices 经 30s 节流懒重连自动恢复，免去 H5 手动点"富途"按钮。
                    self.disabled = False
                    self.connected = False  # [AI-2026-07-15] 与 IB 一致
                    # [AI-2026-08-26] 断连保留最后价格缓存供估值降级（不清空 prices）
                    return False, f"富途OpenD连接失败（已尝试 {self.max_retries} 次），自动重试中", self.prices
            
            # 区分美股和港股，并正确添加前缀（归一化规则统一走 to_futu_code，与白名单同源）
            futu_codes = []

            for sym in symbols:
                code = self.to_futu_code(sym)
                if code is None:
                    logger.debug(f"[富途] 自动过滤非适用代码: {sym}")
                    continue
                futu_codes.append(code)

            # [AI-2026-09-22] 白名单收口：非权威标的在提交订阅前丢弃，不吃额度。
            # 记录日志去重，避免盘中同一标的每轮刷屏。
            if self.subscription_allowlist is not None:
                blocked = [c for c in futu_codes if c not in self.subscription_allowlist]
                if blocked:
                    new_blocked = [c for c in blocked if c not in self._blocked_logged]
                    if new_blocked:
                        self._blocked_logged.update(new_blocked)
                        logger.info(f"[富途] 白名单外不订阅: {', '.join(new_blocked)}"
                                    f"（非 DB 权威篮子 / IB 核心池，避免占用正股额度）")
                    futu_codes = [c for c in futu_codes if c in self.subscription_allowlist]

            if not futu_codes:
                return True, "无适用富途的数据标的", self.prices

            # [AI-2026-10-10] 东哥拍板：砍掉 QUOTE 订阅与 get_stock_quote 调用，
            # 只保留 ORDER_BOOK + get_order_book 取真实买卖盘口（bid/ask 五档）。
            # "最新价" last 一律置 0.0（不兜底、不伪装），前端 price 字段由
            # market_data_service 的 `last if last > 0 else bid` 自动退化为 bid。
            # 每标的额度 2→1，FUTU_MAX_SUBSCRIBABLE 50→100。
            got_any = False
            # [2026-12-09 东哥定·残档 fail-closed] 本轮先做一次"报价是否还活着"的校验
            #   （按 STALE_CHECK_INTERVAL 节流，只有到期的标的才真去问 snapshot）。
            #   命中残档的标的在下面循环里直接跳过，不写进 self.prices。
            self._fetch_snapshot_sanity(futu_codes)
            for futu_code in futu_codes:
                code = futu_code.replace('US.', '').replace('HK.', '')

                # 已判残档：连 ORDER_BOOK 都不必再问（省一次请求），直接跳过。
                # 结论每 STALE_CHECK_INTERVAL 会被 _fetch_snapshot_sanity 重新评估，
                # 报价恢复了自然会重新进 self.prices。
                if self._book_stale.get(futu_code):
                    continue

                ob_bid, ob_ask, ob_bid_sz, ob_ask_sz, ob_bids, ob_asks = self._fetch_order_book(futu_code)

                bid = ob_bid if ob_bid and ob_bid > 0 else 0.0
                ask = ob_ask if ob_ask and ob_ask > 0 else 0.0
                bid_size = ob_bid_sz if ob_bid_sz and ob_bid_sz > 0 else 0.0
                ask_size = ob_ask_sz if ob_ask_sz and ob_ask_sz > 0 else 0.0

                # [AI-2026-08-04] INFO→DEBUG：此行每标的每轮各打一次，盘中每秒数十行，
                # 是 ARM syslog 膨胀主因（单机 314M / 磁盘 +5pp 每天）。逐笔盘口属排障细节，
                # 非运行必需；需要时用 LOG_LEVEL=DEBUG 打开。30 秒一次的价格心跳仍保留 INFO。
                logger.debug(f"【富途盘口】 {code}: bid={bid}(×{bid_size}) ask={ask}(×{ask_size}) levels={len(ob_bids)}/{len(ob_asks)}")

                # 只要有真实盘口就存，上游决定显示/估值（全 0 视为无数据由门禁处理）
                if bid > 0 or ask > 0:
                    got_any = True  # [AI-2026-08-26] 本轮取到数据（与旧缓存区分）
                    self.prices[code] = {
                        'bid': bid,
                        'ask': ask,
                        'last': 0.0,  # [AI-2026-10-10] 不再订阅 QUOTE，last 恒 0（前端 price 自动退化为 bid）
                        'bid_size': bid_size,
                        'ask_size': ask_size,
                        # [AI-2026-08-17] 富途多档盘口（最多10档），供前端展示对比用，不参与估值计算
                        'bid_levels': ob_bids,
                        'ask_levels': ob_asks,
                    }
                    self.last_data_time = time.time()  # [AI-2026-07-15] 记录成功获取数据的时间戳

            # 控制台心跳回显 (每30秒打印一次) —— [AI-2026-10-10] 改用 bid 代替 last
            current_time = time.time()
            if current_time - self.last_log_time >= 30:
                if self.prices:
                    price_strs = [f"{k}=${v.get('bid', 0):.2f}" for k, v in self.prices.items()]
                    logger.info(f"[富途] 实时盘口(bid): {', '.join(price_strs)}")
                self.last_log_time = current_time

            # [V10.13] 如果没有任何标的获取到真实盘口（如非交易时段），返回失败而非成功
            # [AI-2026-08-26] 判定基于本轮 got_any 而非 self.prices：断连后缓存保留旧价，
            # 不能把旧缓存当成"本轮成功"，否则上游会误判行情新鲜。
            if not got_any:
                # [2026-12-09] 区分"残档"与"真没数据"：全批都是残档时给出可读原因，
                # 上游（market_data_service）据此不记熔断失败——那是富途对这几只票的
                # 固有缺陷，不是链路故障，计失败只会把好好的富途熔断掉。
                if futu_codes and all(self._book_stale.get(c) for c in futu_codes):
                    return False, "标的无实时报价（富途残档，已 fail-closed）", self.prices
                return False, "本轮未获取到真实盘口数据", self.prices
            return True, "成功获取富途价格", self.prices
                
        except Exception as e:
            logger.warning(f"[富途] get_prices 异常: {e}")
            err_msg = str(e)
            if "refused" in err_msg.lower() or "10061" in err_msg:
                # [AI-2026-08-04] OpenD 暂不可达（如重启中）：不自永禁，标记断开后由懒重连(30s节流)自动恢复，
                # 免去 H5 手动点"富途"按钮。严守：不抛异常、不影响其他源估值。
                logger.warning("[富途] OpenD 暂不可达(refused)，将自动重试（每30s），无需手动重连")
                self.disabled = False
                self.connected = False  # [AI-2026-07-15] 与 IB 一致
                # [AI-2026-08-26] 断连保留最后价格缓存供估值降级（不清空 prices）
                return False, "富途OpenD暂不可达，自动重试中", self.prices
            # [AI-2026-07-15] 非"refused"异常（如连接断开）→ 标记断开，让 reconnect 可以重试
            logger.error(f"[富途] 异常: {err_msg} → 标记为断开，下次点击可重连")
            self.connected = False
            old = self.ctx
            self.ctx = None
            if old is not None:
                try:
                    old.close()
                except BaseException as e:
                    silent_failures.note('arbcore.fetchers.futu_reader._get_prices_impl', e)
            return False, f"富途接口异常: {err_msg}", self.prices
    
    def _rebuild_order_book_subscriptions(self):
        """
        [AI-2026-09-21] 重连后主动批量补订 ORDER_BOOK，修复「重连清空盘口订阅→需等下一轮才恢复」弱点。

        背景：09-18 富途 OpenD 链路剧烈抖动（RemoteClose 风暴），每次 ctx 重建都会清空
        _order_book_subscribed，原实现只能靠下一轮采样在 _fetch_order_book 里逐标的懒订阅重建，
        重连后的首轮采样要 N 次单标的往返，极易在半开连接上失败 → etf_bid1/etf_ask1 全天写 0。

        做法：用持久集合 _order_book_needed（重连不清空）记录"需要盘口订阅的标的"，ctx 建好后
        立即批量补订 ORDER_BOOK（沿用 QUOTE 批量订阅同款容错：批量优先、失败逐个回退），
        把重连后的空盘口窗口压到最短。无任何"需补订"标的时为 no-op（不订阅、不报错）。

        注意：本方法不获取 self._lock（调用方 reconnect/_get_prices_impl 已在锁内，
        _try_connect_silent 本就不加锁），与现有 self.ctx 访问风格一致。
        """
        if self.ctx is None:
            return False
        pending = [c for c in self._order_book_needed if c not in self._order_book_subscribed]
        if not pending:
            return True
        try:
            if len(pending) > 1:
                try:
                    ret, data = self._call_with_timeout(
                        lambda: self.ctx.subscribe(pending, [SubType.ORDER_BOOK], session=Session.ALL),
                        timeout=15)
                    if ret == 0:
                        self._order_book_subscribed.update(pending)
                        logger.info(f"[富途] 重连后批量补订 ORDER_BOOK: {', '.join(pending)}")
                        return True
                    else:
                        logger.warning(f"[富途] 批量补订 ORDER_BOOK 失败: {data}，逐个回退")
                except Exception as e:
                    logger.warning(f"[富途] 批量补订 ORDER_BOOK 异常: {e}，逐个回退")
            # 单标的或批量失败回退：逐个补订（同市场单标的订阅必然合法）
            ok = False
            for code in pending:
                try:
                    ret, data = self._call_with_timeout(
                        lambda c=code: self.ctx.subscribe([c], [SubType.ORDER_BOOK], session=Session.ALL),
                        timeout=10)
                    if ret == 0:
                        self._order_book_subscribed.add(code)
                        ok = True
                    else:
                        logger.debug(f"[富途] 补订 ORDER_BOOK 失败 {code}: {data}")
                except Exception:
                    # 单个订阅超时=连接已挂，停止回退，交由上层清 ctx 重连
                    break
            if ok:
                logger.info(f"[富途] 重连后补订 ORDER_BOOK 完成（部分/全部）")
            return ok
        except Exception as e:
            logger.warning(f"[富途] _rebuild_order_book_subscriptions 异常: {e}")
            return False

    # [2026-12-09 东哥定·残档 fail-closed] 用 get_market_snapshot 做"富途到底给没给可用盘口"的权威校验。
    #
    # 为什么是 snapshot 而不是别的字段（三条都已实测排除）：
    #   ① ORDER_BOOK 自身的 bid/ask —— 残档的就是它，拿它判自己等于没判。
    #   ② ob['svr_recv_time_bid'] —— XOP 实测 00:54:26（比真实盘口早 1 小时），
    #      但 ask 侧 01:50:08 只有 8 分钟前，阈值卡不住，不能当判据。
    #   ③ snapshot['update_time'] —— 延长时段根本不刷新，GLD/SPY/XOP 全是 RTH 收盘 15:59:xx，
    #      会把所有标的都误判成残档。
    #
    # 🔴 [2026-12-14 东哥拍板·最终版·覆盖 12-09 旧判据] 美股 5×23h + EARLY 全时段
    #   交易、无"非交易时段"、所有美股 ETF 任何时刻都有价。EARLY 时段 snapshot 普遍
    #   给 0/0 或单边 0，但 ORDER_BOOK 有真实价 ⇒ **美股 snapshot 完全不判残档**，
    #   "有没有价"由 ORDER_BOOK 取价结果(get_prices 里 bid>0 or ask>0 才存)决定。
    #   非美股保留 12-09 快照判据（双边全无 / 价差超阈值）。
    #   —— 以下为 12-09 旧实测留档，勿据此恢复对美股的判据：
    #   形态 A（14:59 北京）：snapshot bid=ask=0，ORDER_BOOK 却给 167.65/172.86
    #   形态 B（17:58 北京）：snapshot 168.21/171.20，bid 真、ask 垃圾（高 overnight 1.78%）
    #
    # 成本：get_market_snapshot 不占订阅额度、支持批量，且这里按 STALE_CHECK_INTERVAL 节流，
    #   正常标的 60s 才问一次，不构成负担。
    def _fetch_snapshot_sanity(self, futu_codes):
        """刷新 _book_stale 结论（仅刷新到期的标的），返回本轮实际校验过的代码集合。

        ret != 0 / 异常一律"不改变结论"——校验本身失败不该把标的误判成残档，
        也不该把已判残档的标的放出来（fail-closed 方向永远是"继续不给价"）。
        """
        if self.ctx is None or not futu_codes:
            return set()
        now = time.time()
        due = [c for c in futu_codes
               if now - self._stale_check_ts.get(c, 0.0) >= self.STALE_CHECK_INTERVAL]
        if not due:
            return set()
        try:
            ret, snap = self._call_with_timeout(
                lambda: self.ctx.get_market_snapshot(due), timeout=10)
        except TimeoutError:
            # 连接半开：上抛给 get_prices 统一清 ctx 重连（与 _fetch_order_book 同策略），
            # 这里若吞掉会让整轮采样在死连接上空转。
            raise
        except Exception as e:
            logger.debug(f"[富途] 残档校验失败（不影响取价）: {e}")
            return set()
        if ret != 0:
            logger.debug(f"[富途] 残档校验 ret={ret}: {snap}")
            return set()
        try:
            rows = snap.to_dict('records') if hasattr(snap, 'to_dict') else []
        except Exception:
            return set()
        checked = set()
        for row in rows:
            code = row.get('code')
            if not code:
                continue
            try:
                bp = float(row.get('bid_price') or 0)
                ap = float(row.get('ask_price') or 0)
            except (TypeError, ValueError):
                continue
            # 🔴 [2026-12-14 东哥拍板·最终版] 美股 5×23h + EARLY 全时段交易，
            #   不存在"非交易时段"，所有美股 ETF 任何时刻都有报价。EARLY 段 snapshot
            #   普遍返回 bid=ask=0 或单边 bid/ask=0，但 ORDER_BOOK 里才有真实价
            #   （实证 09:25 XBI snapshot=0/0、ORDER_BOOK bid=157.13）。
            #   ⇒ 对美股标的，**snapshot 不再判残档、不再剔除盘口**：
            #     "有没有价"交给 ORDER_BOOK 实际取价结果决定（get_prices 里 bid>0 or ask>0
            #     才写 self.prices），snapshot 仅作观测，不参与 stale 判定。
            #     下单侧 safety 自有 bid/ask 双价门槛兜底（ask=0 自然下不了单）。
            #   非美股（港股等）保留原 snapshot 判据，行为不变。
            spread_pct = 0.0
            if bp > 0 and ap > 0:
                mid = (bp + ap) / 2.0
                spread_pct = ((ap - bp) / mid * 100.0) if mid > 0 else 0.0
            if str(code).upper().startswith('US.'):
                stale = False  # 美股：snapshot 仅供观测，绝不据此剔除
            else:
                stale = (bp <= 0 and ap <= 0)
                if not stale and spread_pct > self.STALE_SPREAD_MAX_PCT:
                    stale = True
            was = self._book_stale.get(code)
            self._book_stale[code] = stale
            self._stale_check_ts[code] = now
            checked.add(code)
            if stale:
                if was is not True:
                    self._book_stale_ts[code] = now
                    # 判定当刻就把旧值从缓存里摘掉：任何绕过采样循环直接读 self.prices
                    # 的调用方（get_price / get_realtime_quote）也不许再看到残档。
                    bare = code.replace('US.', '').replace('HK.', '')
                    self.prices.pop(bare, None)
                    logger.warning(
                        f"[富途] {code} 无可用实时报价（snapshot bid={bp} ask={ap} "
                        f"价差={spread_pct:.2f}%）→ 残档，已剔除其盘口，不再参与估值/下单")
            elif was is True:
                logger.info(f"[富途] {code} 实时报价已恢复（snapshot bid={bp} ask={ap} "
                            f"价差={spread_pct:.2f}%）")
        return checked

    def is_stale(self, symbol) -> bool:
        """该标的是否被判为"富途无实时报价"（残档）。

        [2026-12-09 东哥定·fail-closed] 供上游区分两种"拿不到价"：
          - 链路故障（该计熔断、该告警）
          - 源头就是残档（是富途对这只票的固有缺陷，不该算故障、不该刷告警）
        界面据此显示"富途无报价"，并且**不显示任何折溢价率数字**。
        """
        code = self.to_futu_code(symbol) or str(symbol or '').strip().lstrip('^')
        return bool(self._book_stale.get(code, False))

    def get_stale_info(self):
        """返回当前所有"富途无报价"标的：{裸代码: {'since': 判定时刻, 'secs': 已持续秒数}}。"""
        now = time.time()
        out = {}
        for code, stale in list(self._book_stale.items()):
            if not stale:
                continue
            since = self._book_stale_ts.get(code, 0.0)
            out[code.replace('US.', '').replace('HK.', '')] = {
                'since': since,
                'secs': (now - since) if since else 0,
            }
        return out

    # [AI-2026-08-03] 富途 QUOTE 快照不含买一卖一，必须 ORDER_BOOK 订阅 + get_order_book 取真实盘口。
    # [AI-2026-08-17] 扩展为多档：返回 (bid, ask, bid_size, ask_size, bid_levels, ask_levels)。
    #   - 前四项 = 第一档（兼容旧调用 _get_prices_impl 取买一卖一）；
    #   - bid_levels / ask_levels = [[price, vol], ...] 最多 max_levels 档（富途免费 LV3 给 10 档）。
    #   取不到返回 (None, None, 0, 0, [], [])。
    def _fetch_order_book(self, futu_code, max_levels: int = 10):
        if self.ctx is None:
            return (None, None, 0, 0, [], [])
        # [AI-2026-09-22] 白名单外的标的不订盘口（ORDER_BOOK 同样吃正股额度）
        if not self._is_allowed(futu_code):
            return (None, None, 0, 0, [], [])
        try:
            if futu_code not in self._order_book_subscribed:
                # [AI-2026-08-26] 请求级超时，防半开连接挂死
                ret, _ = self._call_with_timeout(
                    lambda: self.ctx.subscribe([futu_code], [SubType.ORDER_BOOK], session=Session.ALL),
                    timeout=10)
                if ret == 0:
                    self._order_book_subscribed.add(futu_code)
                    self._order_book_needed.add(futu_code)  # [AI-2026-09-21] 持久记录，重连后据此批量补订
                else:
                    return (None, None, 0, 0, [], [])
            ret, ob = self._call_with_timeout(
                lambda: self.ctx.get_order_book(futu_code), timeout=10)
            if ret != 0 or not isinstance(ob, dict):
                return (None, None, 0, 0, [], [])
            bid_list = ob.get('Bid') or []
            ask_list = ob.get('Ask') or []
            # 🔴 [2026-12-14 东哥拍板] 美股 5×23h+EARLY 全时段交易，EARLY 常见单边盘口：
            #   实测 RSPH 只有 bid=39/ask 全 0、DBB 只有 ask=22.22/bid 全 0、BCD 只有 ask=38.25。
            #   旧逻辑要求 bid_list 与 ask_list 同时非空、且解析后两边都有效档，单边一律返回全 None
            #   ⇒ 这三只永远进不了 self.prices ⇒ 16 只基金篮子缺活价整只跳过实时估值。
            #   新逻辑：任一边有有效档即可返回（另一边给 0）；有价的那侧供估值用。
            #   下单侧 safety 由各自 bid/ask 双价门槛兜底（ask=0 自然下不了单），此处不越权。
            if not bid_list and not ask_list:
                return (None, None, 0, 0, [], [])
            # [AI-2026-08-17] 多档解析：每档 [price, vol]，过滤无效价，截断到 max_levels
            bid_levels = []
            for row in bid_list[:max_levels]:
                if not row:
                    continue
                p = float(row[0]) if len(row) > 0 else 0.0
                v = float(row[1]) if len(row) > 1 else 0.0
                if p > 0:
                    bid_levels.append([p, v])
            ask_levels = []
            for row in ask_list[:max_levels]:
                if not row:
                    continue
                p = float(row[0]) if len(row) > 0 else 0.0
                v = float(row[1]) if len(row) > 1 else 0.0
                if p > 0:
                    ask_levels.append([p, v])
            if not bid_levels and not ask_levels:
                return (None, None, 0, 0, [], [])
            # 单边有价即返回：缺失的那侧用 0 占位（bid=0 表示只有卖盘、ask=0 表示只有买盘）。
            b0 = bid_levels[0] if bid_levels else None
            a0 = ask_levels[0] if ask_levels else None
            return (
                b0[0] if b0 else 0.0,
                a0[0] if a0 else 0.0,
                b0[1] if b0 else 0.0,
                a0[1] if a0 else 0.0,
                bid_levels,
                ask_levels,
            )
        except TimeoutError:
            # [AI-2026-08-26] 请求超时=连接半开，上抛给 get_prices 统一清 ctx 重连，
            # 避免 34 标的逐个连环超时（10s×34=340s）拖死估值线程。
            raise
        except Exception as e:
            logger.debug(f"[富途] get_order_book {futu_code} 失败: {e}")
            return (None, None, 0, 0, [], [])

    def get_price(self, symbol):
        """
        获取单个股票的最新买一价
        
        Args:
            symbol: 股票代码，如 'GLD'
            
        Returns:
            float: 买一价，获取失败返回 0.0
        """
        if symbol in self.prices:
            return self.prices[symbol].get('bid', 0.0)
        return 0.0
    
    def get_realtime_quote(self, symbol):
        """
        获取单个股票的完整报价
        
        Args:
            symbol: 股票代码
            
        Returns:
            dict: {'bid': ..., 'ask': ..., 'last': ...} 或 None
        """
        if symbol in self.prices:
            return self.prices[symbol]
        return None
