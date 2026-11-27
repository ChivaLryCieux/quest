import concurrent.futures
import logging
import sys
import threading
import time
from datetime import datetime, timezone, timedelta

import ccxt
import requests

from core.config.settings import Config
from core.errors import OrderError
from .binance_stream import MarketDataStreamer
from .domestic_feed import DomesticDataStreamer
from core.analysis.tick_agg import TickAggregator

logger = logging.getLogger(__name__)


class ExchangeService:
    def __init__(self, is_live=False, symbol=None):
        self.is_live = is_live
        self.paper_orders = []
        self.symbol = symbol or Config.SYMBOL
        self.is_domestic = self.symbol.lower().startswith(('sh', 'sz'))
        self.is_rest_only = Config.BINANCE_REST_ONLY
        self.api_lock = threading.Lock()
        # 数据到达事件：事件驱动主循环用 wait_for_data 阻塞
        self.data_event = threading.Event()
        self._hist_client = None

        if self.is_domestic:
            logger.info(f"Initialized domestic ExchangeService for A-shares: {self.symbol}")
            self.client = None
            self.ws_streamer = DomesticDataStreamer(self.symbol, data_event=self.data_event)
            return

        # 增加 timeout 防止网络卡死
        conf = {
            'enableRateLimit': True,
            'timeout': Config.HTTP_TIMEOUT_MS,
            'proxies': Config.exchange_proxies(),
            'options': {'defaultType': 'future'}
        }

        if is_live:
            if not Config.API_KEY or not Config.API_SECRET:
                logger.error("Live mode selected but API credentials missing!")
                # 不抛出异常，允许程序继续运行(只读)，但在下单时会失败
            else:
                logger.info("API credentials found, configuring exchange client")
            conf.update({'apiKey': Config.API_KEY, 'secret': Config.API_SECRET})

        self.client = ccxt.binance(conf)
        # 覆盖 CCXT 终结点以支持直连镜像
        if Config.BINANCE_REST_URL:
            self.client.urls['api']['fapi'] = Config.BINANCE_REST_URL

        if self.is_rest_only:
            logger.info("REST-only mode enabled for Binance. WS connections will be disabled.")
            self.ws_streamer = None
            self._cached_latest = {
                'kline_5m': None,
                'kline_15m': None,
                'kline_1h': None,
                'orderbook': None,
                'funding_rate': 0.0,
                'btc_price': 0.0,
                'is_ready': False
            }
            # tick -> 真实 OHLCV 蜡烛聚合（替代 OHLC 全填同价的假蜡烛）
            self._rest_aggs = self._new_rest_aggs()
            self._rest_finals = {}
            self._rest_lock = threading.Lock()
            self._prev_rest_vol = None
            self._rest_stop = threading.Event()
            # 开启后台轮询线程
            self.polling_thread = threading.Thread(target=self._poll_rest_data, daemon=True)
        else:
            self.ws_streamer = MarketDataStreamer(data_event=self.data_event)

    def connect(self):
        if self.is_domestic:
            try:
                logger.info(f"Connecting to domestic data feeds for {self.symbol}...")
                self.ws_streamer.start()
                start_time = time.time()
                while time.time() - start_time < 10:
                    if self.ws_streamer.get_latest().get('is_ready'):
                        logger.info("✅ Domestic data feed ready")
                        return True, "Domestic Feed Ready"
                    time.sleep(0.5)
                return True, "Domestic Feed Started (timeout waiting for first tick)"
            except Exception as e:
                logger.error(f"❌ Domestic connection failed: {e}")
                return False, f"Domestic connection failed: {e}"

        if self.is_rest_only:
            try:
                logger.info("=" * 50)
                logger.info("Initializing REST API connection (REST-only mode)...")
                sys.stdout.flush()
                with self.api_lock:
                    self.client.load_markets()
                logger.info("✅ REST API connected successfully")
                sys.stdout.flush()

                # 初始化缓存数据
                self._update_rest_data()

                # 启动后台轮询线程
                self.polling_thread.start()
                logger.info("✅ REST polling thread started")
                logger.info("=" * 50)
                sys.stdout.flush()
                return True, "Connected & REST Polling Started"
            except Exception as e:
                logger.error(f"❌ Connection Failed: {str(e)}")
                sys.stdout.flush()
                return False, f"Connection Failed: {str(e)}"

        try:
            logger.info("=" * 50)
            logger.info("Initializing REST API connection...")
            sys.stdout.flush()

            with self.api_lock:
                self.client.load_markets()
            logger.info("✅ REST API connected successfully")
            sys.stdout.flush()

            # 启动 WebSocket 线程
            logger.info("Starting WebSocket thread...")
            sys.stdout.flush()

            self.ws_streamer.start()
            logger.info("✅ WebSocket thread started")
            logger.info("Waiting for WS data stream...")
            sys.stdout.flush()

            # 等待 WebSocket 预热
            timeout = 0
            max_timeout = Config.WS_READY_TIMEOUT_SEC

            while not self.ws_streamer.data['is_ready']:
                time.sleep(1)
                timeout += 1

                # 每秒打印进度
                logger.info(f"  Waiting for WS data... {timeout}s / {max_timeout}s")
                sys.stdout.flush()

                if timeout >= max_timeout:
                    logger.error(f"❌ WS Connection Timeout ({max_timeout}s)")
                    logger.error("Please check:")
                    logger.error("  1. Proxy is running (port 7890)")
                    logger.error("  2. Network connection")
                    logger.error("  3. Firewall settings")
                    sys.stdout.flush()
                    return False, f"WS Connection Timeout ({max_timeout}s) - Check Proxy/Network"

            logger.info("✅ WebSocket data stream ready")
            logger.info("=" * 50)
            sys.stdout.flush()
            return True, "Connected & WS Stream Ready"

        except Exception as e:
            logger.error(f"❌ Connection Failed: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
            sys.stdout.flush()
            return False, f"Connection Failed: {str(e)}"

    def apply_symbol(self, symbol: str) -> None:
        """切换服务的交易标的并让实时数据源跟进。

        调用方应在持有 bot_lock 时调用（会触碰 ws_streamer 状态）。
        本方法只做属性/订阅地址更新，网络预热必须在锁外完成。
        """
        old_symbol = self.symbol
        self.symbol = symbol
        self.is_domestic = symbol.lower().startswith(('sh', 'sz'))

        streamer = self.ws_streamer
        if streamer is None:
            # REST-only：轮询线程每轮重读 self.symbol；重置蜡烛聚合状态
            with self._rest_lock:
                self._rest_aggs = self._new_rest_aggs()
                self._rest_finals = {}
                self._prev_rest_vol = None
            logger.info(f"[Symbol] REST feed switched {old_symbol} -> {symbol}")
            return

        is_domestic_streamer = isinstance(streamer, DomesticDataStreamer)
        if is_domestic_streamer != self.is_domestic:
            # 加密货币 <-> A股 两种数据源类型不同，无法热切换
            logger.warning(
                f"[Symbol] Feed type mismatch ({old_symbol} -> {symbol}); "
                "restart required to switch between crypto and domestic feeds"
            )
            return

        if self.is_domestic:
            streamer.set_symbol(symbol)
        else:
            # Binance WS：重建订阅地址并触发自动重连
            streamer.set_symbol()
        logger.info(f"[Symbol] Live feed switched {old_symbol} -> {symbol}")

    def fetch_initial_history(self, limit=100, symbol=None):
        """拉取历史 K 线。

        symbol 不传时使用当前标的；传入时只读取该标的，
        用于切换标的时在 bot_lock 之外做预热（不触碰共享状态）。
        """
        target = symbol or self.symbol

        if self.is_domestic:
            try:
                def fetch_sina(scale, lim):
                    try:
                        return self._fetch_domestic_history(scale, lim, symbol=target)
                    except Exception:
                        return []
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                    f_5m = executor.submit(fetch_sina, '5', limit)
                    f_15m = executor.submit(fetch_sina, '15', limit)
                    f_1h = executor.submit(fetch_sina, '60', max(50, limit // 2))
                    f_1d = executor.submit(fetch_sina, '240', 50)

                    ohlcv_5m = f_5m.result()
                    ohlcv_15m = f_15m.result()
                    ohlcv_1h = f_1h.result()
                    ohlcv_1d = f_1d.result()
                return {'5m': ohlcv_5m, '15m': ohlcv_15m, '1h': ohlcv_1h, '1d': ohlcv_1d}
            except Exception as e:
                logger.error(f"Domestic history fetch failed: {e}")
                return {'5m': [], '15m': [], '1h': [], '1d': []}

        """只在启动时调用一次 REST API 获取历史 K 线"""
        # 创建独立的临时客户端以支持并行拉取，避免与轮询线程争抢 API 锁
        conf = {
            'enableRateLimit': True,
            'timeout': Config.HTTP_TIMEOUT_MS,
            'proxies': Config.exchange_proxies(),
            'options': {'defaultType': 'future'}
        }
        if self.is_live:
            conf.update({'apiKey': Config.API_KEY, 'secret': Config.API_SECRET})

        # 复用预热专用客户端：markets 缓存跨换标复用，省掉每次数百 ms 的 load_markets
        if self._hist_client is None:
            temp_client = ccxt.binance(conf)
            if Config.BINANCE_REST_URL:
                temp_client.urls['api']['fapi'] = Config.BINANCE_REST_URL
            self._hist_client = temp_client
        else:
            temp_client = self._hist_client

        def fetch_one(tf, lim):
            try:
                return temp_client.fetch_ohlcv(target, tf, limit=lim)
            except Exception as ex:
                logger.error(f"[History Fetch One Error] {target} {tf}: {ex}")
                return []

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                f_5m = executor.submit(fetch_one, '5m', limit)
                f_15m = executor.submit(fetch_one, '15m', limit)
                f_1h = executor.submit(fetch_one, '1h', max(50, limit // 2))
                f_1d = executor.submit(fetch_one, '1d', 50)

                ohlcv_5m = f_5m.result()
                ohlcv_15m = f_15m.result()
                ohlcv_1h = f_1h.result()
                ohlcv_1d = f_1d.result()

            return {'5m': ohlcv_5m, '15m': ohlcv_15m, '1h': ohlcv_1h, '1d': ohlcv_1d}
        except Exception as e:
            logger.error(f"[History Fetch Error] {e}")
            return {'5m': [], '15m': [], '1h': [], '1d': []}

    def _fetch_domestic_history(self, scale, limit, symbol=None):
        target = symbol or self.symbol
        url = f"https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol={target}&scale={scale}&ma=no&datalen={limit}"
        headers = {"Referer": "https://finance.sina.com.cn/"}
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return []
        data = resp.json()
        if not isinstance(data, list):
            return []

        tz_bj = timezone(timedelta(hours=8))
        ohlcv = []
        for item in data:
            dt_str = item['day']
            try:
                if len(dt_str) == 10:
                    dt = datetime.strptime(dt_str, "%Y-%m-%d").replace(tzinfo=tz_bj)
                else:
                    dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz_bj)
            except ValueError:
                continue

            ts = int(dt.timestamp() * 1000)
            ohlcv.append([
                ts,
                float(item['open']),
                float(item['high']),
                float(item['low']),
                float(item['close']),
                float(item['volume'])
            ])
        return ohlcv

    @staticmethod
    def _new_rest_aggs():
        return {
            'kline_5m': TickAggregator(300),
            'kline_15m': TickAggregator(900),
            'kline_1h': TickAggregator(3600),
        }

    def _poll_rest_data(self):
        logger.info("Starting REST-only polling loop...")
        while not self._rest_stop.is_set():
            try:
                self._update_rest_data()
            except Exception as e:
                logger.error(f"REST Polling error: {e}")
            self._rest_stop.wait(5.0)

    def _update_rest_data(self):
        if self.client is None:
            return

        # 1. 获取最新价格与盘口
        ticker = None
        try:
            with self.api_lock:
                ticker = self.client.fetch_ticker(self.symbol)
                book_data = self.client.fetch_order_book(self.symbol, limit=5)
            curr_price = float(ticker['last'])
            orderbook = {
                'bids': [[float(p), float(v)] for p, v in book_data['bids']],
                'asks': [[float(p), float(v)] for p, v in book_data['asks']]
            }
        except Exception:
            # 兼容处理单项请求失败
            try:
                with self.api_lock:
                    ticker = self.client.fetch_ticker(self.symbol)
                curr_price = float(ticker['last'])
            except Exception:
                curr_price = 0.0
            orderbook = None

        if ticker is None or curr_price <= 0:
            logger.warning("REST polling skipped invalid ticker/price for %s", self.symbol)
            return

        funding_rate = 0.0
        if 'info' in ticker and ticker['info']:
            try:
                funding_rate = float(ticker['info'].get('lastFundingRate', 0.0))
            except (ValueError, TypeError):
                pass

        # 3. tick -> 真实 OHLCV 蜡烛聚合（替代 OHLC 全填同价的假蜡烛）
        timestamp_ms = int(time.time() * 1000)
        day_vol = float(ticker.get('baseVolume', 0.0) or 0.0)
        prev_vol = self._prev_rest_vol
        self._prev_rest_vol = day_vol
        if prev_vol is None:
            tick_vol = 0.0
        else:
            tick_vol = max(0.0, day_vol - prev_vol)

        with self._rest_lock:
            for key, agg in self._rest_aggs.items():
                self._cached_latest[key] = agg.update(timestamp_ms, curr_price, tick_vol)
                closed = agg.pop_closed()
                if closed is not None:
                    self._rest_finals[key] = closed
            self._cached_latest.update({
                'orderbook': orderbook,
                'funding_rate': funding_rate,
                'btc_price': curr_price if self.symbol.startswith('BTC') else 0.0,
                'is_ready': True
            })
        self.data_event.set()

    def get_latest_data(self):
        """
        从 WebSocket 本地缓存或 REST 缓存读取数据
        返回: (5m成形蜡烛, 15m成形蜡烛, 1h成形蜡烛, 订单簿, 资金费率, BTC价格, 收盘终值dict)
        finals: {tf: kline_row} 自上次调用以来收到的收盘K线终值（x=true / 聚合收盘）
        """
        if self.is_domestic:
            data = self.ws_streamer.get_latest()
            finals = self.ws_streamer.pop_finals()
        elif self.is_rest_only:
            data = self._cached_latest.copy()
            with self._rest_lock:
                finals = self._rest_finals
                self._rest_finals = {}
        else:
            data = self.ws_streamer.get_latest()
            finals = self.ws_streamer.pop_finals()

        # 使用 .get 安全获取，防止初始化时的 KeyError
        kline_5m = data.get('kline_5m')
        kline_15m = data.get('kline_15m')
        kline_1h = data.get('kline_1h')
        book = data.get('orderbook')
        funding = data.get('funding_rate', 0.0)
        btc_price = data.get('btc_price', 0.0)

        return kline_5m, kline_15m, kline_1h, book, funding, btc_price, finals

    def wait_for_data(self, timeout: float = 0.25) -> bool:
        """事件驱动等待：有数据到达立即返回 True，超时返回 False。"""
        flag = self.data_event.wait(timeout)
        self.data_event.clear()
        return flag

    def get_precision_amount(self, amount, price):
        """将数量转换为交易所规定的精度"""
        if self.client is None:
            return amount
        try:
            with self.api_lock:
                return float(self.client.amount_to_precision(self.symbol, amount))
        except Exception as e:
            logger.error(f"Precision Error: {e}")
            return amount

    def execute_order(self, side, amount, params=None):
        """执行市价单。

        纸盘：记录 paper_orders，恒返回 True。
        实盘：失败时抛 OrderError（资金不足 / 网络 / 状态异常），
        调用方必须捕获——静默回 False 会让策略误以为已成交。
        """
        params = params or {}
        if not self.is_live:
            order = {
                "timestamp": int(time.time() * 1000),
                "symbol": self.symbol,
                "side": side,
                "amount": amount,
                "params": params.copy(),
            }
            self.paper_orders.append(order)
            logger.info(f"[PAPER] Order {side} {amount} {params}")
            return True

        try:
            # 记录下单请求，方便调试
            logger.info(f"[LIVE EXEC] {side.upper()} {amount} | Params: {params}")

            # create_market_order 是同步阻塞的，timeout 由 ccxt 配置控制
            with self.api_lock:
                order = self.client.create_market_order(self.symbol, side, amount, params=params)

            # 简单的成交确认
            if order and order.get('status') in ['closed', 'open']:
                return True
            raise OrderError(f"Order status invalid: {order.get('status') if order else None}")

        except OrderError:
            raise
        except ccxt.InsufficientFunds as e:
            raise OrderError(f"Insufficient funds: {e}") from e
        except ccxt.NetworkError as e:
            raise OrderError(f"Network error during order: {e}") from e
        except Exception as e:
            raise OrderError(f"Order execution failed: {e}") from e

    def fetch_balance(self):
        """获取账户余额信息"""
        if not self.is_live or self.client is None:
            # 模拟盘或国内直连返回默认余额
            return {
                'free': Config.PAPER_BALANCE,
                'used': 0.0,
                'total': Config.PAPER_BALANCE
            }

        try:
            with self.api_lock:
                balance = self.client.fetch_balance()
            # 返回USDT余额和总权益
            usdt_balance = balance.get('USDT', {})
            return {
                'free': usdt_balance.get('free', 0.0),
                'used': usdt_balance.get('used', 0.0),
                'total': usdt_balance.get('total', 0.0)
            }
        except Exception as e:
            logger.error(f"获取账户余额失败: {e}")
            return None

    def close(self):
        if self.is_rest_only and hasattr(self, '_rest_stop'):
            self._rest_stop.set()
            if hasattr(self, 'polling_thread') and self.polling_thread.is_alive():
                self.polling_thread.join(timeout=2)
        if self.ws_streamer:
            self.ws_streamer.stop()
        try:
            if self._hist_client is not None:
                try:
                    self._hist_client.close()
                except Exception:
                    pass
                self._hist_client = None
            # 部分 CCXT 版本支持 close
            if self.client and hasattr(self.client, 'close'):
                with self.api_lock:
                    self.client.close()
        except Exception:
            pass
