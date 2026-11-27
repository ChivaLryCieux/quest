"""
Web 共享状态管理

线程安全的共享状态，用于在主循环和 Web 服务器之间传递数据。
"""

from collections import deque
import json
import logging
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set

import numpy as np

logger = logging.getLogger(__name__)


def _json_default(o):
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    return str(o)


class WebState:
    """线程安全的共享状态管理器"""

    def __init__(self):
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {
            'market': {
                'price': 0.0,
                'kline_5m': None,
                'kline_15m': None,
                'kline_1h': None,
                'kline_1d': None,
                'orderbook': None,
                'funding_rate': 0.0,
                'btc_price': 0.0,
                'change_24h': 0.0,
            },
            'strategy': {
                'state': '⏳ 等待',
                'color': 'white',
                'adx': 0.0,
                'macd': 0.0,
                'reversal': 0.0,
                'supertrend_5m': 0,
                'supertrend_15m': 0,
                'supertrend_1h': 0,
            },
            'position': {
                'size': 0.0,
                'entry_price': 0.0,
                'sl': 0.0,
                'tp': 0.0,
                'entry_time': 0,
                'leverage': 10.0,
                'unrealized_pnl': 0.0,
            },
            'account': {
                'balance': 0.0,
                'mode': 'Dashboard',
                'symbol': 'SOL/USDT',
            },
            'trades': [],
            'alerts': [],
            'system': {
                'status': 'initializing',
                'uptime': 0,
                'start_time': time.time(),
                'ws_connected': False,
                'exchange_connected': False,
                'error_message': '',
                'trading_mode': 'dashboard',
            },
        }

        # WebSocket 订阅者
        self._subscribers: Set[Callable] = set()
        self._subscriber_lock = threading.Lock()

        # 交易记录限制
        self._max_trades = 100
        self._max_alerts = 50
        self._trades_buffer: deque = deque(maxlen=self._max_trades)
        self._alerts_buffer: deque = deque(maxlen=self._max_alerts)

        # 广播线程：latest-wins 聚合 + 节流，JSON 序列化与扇出移出交易线程
        self._bcast_queue: queue.Queue = queue.Queue()
        self._broadcaster = threading.Thread(
            target=self._broadcast_loop, daemon=True, name='web-broadcast')
        self._broadcaster.start()

    # 快照型事件：同类型 latest-wins 合并；追加型事件逐条保留
    LATEST_WINS_TYPES = frozenset(
        {'market', 'price', 'orderbook', 'strategy', 'position', 'account', 'system'})
    BROADCAST_INTERVAL_SEC = 0.1  # 10Hz 节流上限

    def _broadcast_loop(self):
        last_flush = 0.0
        while True:
            try:
                item = self._bcast_queue.get(timeout=self.BROADCAST_INTERVAL_SEC)
            except queue.Empty:
                continue

            pending: Dict[str, Any] = {}
            appends: List[tuple] = []

            def collect(ev):
                ev_type, ev_data = ev
                if ev_type in self.LATEST_WINS_TYPES:
                    pending[ev_type] = ev_data
                else:
                    appends.append(ev)

            collect(item)
            while True:
                try:
                    collect(self._bcast_queue.get_nowait())
                except queue.Empty:
                    break

            # 节流：距上次扇出不足间隔则补齐（聚合窗口天然合并高频更新）
            wait = self.BROADCAST_INTERVAL_SEC - (time.monotonic() - last_flush)
            if wait > 0:
                time.sleep(wait)
                while True:
                    try:
                        collect(self._bcast_queue.get_nowait())
                    except queue.Empty:
                        break

            with self._subscriber_lock:
                subscribers = list(self._subscribers)
            if not subscribers:
                last_flush = time.monotonic()
                continue

            messages = [
                json.dumps({'type': t, 'data': d,
                            'timestamp': int(time.time() * 1000)},
                           default=_json_default)
                for t, d in appends
            ]
            for t, d in pending.items():
                messages.append(json.dumps(
                    {'type': t, 'data': d, 'timestamp': int(time.time() * 1000)},
                    default=_json_default))

            for callback in subscribers:
                for message in messages:
                    try:
                        callback(message)
                    except Exception as e:
                        logger.error(f"Subscriber notification error: {e}")
            last_flush = time.monotonic()

    def subscribe(self, callback: Callable) -> None:
        """添加 WebSocket 订阅者"""
        with self._subscriber_lock:
            self._subscribers.add(callback)
            logger.debug(f"WebSocket subscriber added, total: {len(self._subscribers)}")

    def unsubscribe(self, callback: Callable) -> None:
        """移除 WebSocket 订阅者"""
        with self._subscriber_lock:
            self._subscribers.discard(callback)
            logger.debug(f"WebSocket subscriber removed, total: {len(self._subscribers)}")

    def _notify_subscribers(self, event_type: str, data: Any) -> None:
        """投递到广播队列（非阻塞，零序列化开销，交易线程立即返回）"""
        self._bcast_queue.put((event_type, data))

    # ==================== 市场数据更新 ====================

    def update_market(self, **kwargs) -> None:
        """更新市场数据；推送仅包含本次变更字段，不重复携带全量快照。"""
        with self._lock:
            self._data['market'].update(kwargs)
            payload = dict(kwargs)
        self._notify_subscribers('market', payload)

    def update_price(self, price: float) -> None:
        """更新当前价格"""
        with self._lock:
            self._data['market']['price'] = price
        self._notify_subscribers('price', {'price': price})

    def update_orderbook(self, orderbook: Dict) -> None:
        """更新订单簿（独立瘦身事件，不再携带全量 K 线）"""
        with self._lock:
            self._data['market']['orderbook'] = orderbook
        self._notify_subscribers('orderbook', orderbook)

    # ==================== 策略状态更新 ====================

    def update_strategy(self, **kwargs) -> None:
        """更新策略状态"""
        with self._lock:
            self._data['strategy'].update(kwargs)
        self._notify_subscribers('strategy', dict(self._data['strategy']))

    def update_analysis(self, analysis: Dict) -> None:
        """更新分析数据"""
        if not analysis:
            return

        strategy_update = {
            'adx': analysis.get('adx', 0.0),
            'macd': analysis.get('macd_histogram', 0.0),
            'reversal': analysis.get('reversal_factor', 0.0),
            'supertrend_5m': analysis.get('supertrend_direction', 0),
        }

        with self._lock:
            self._data['strategy'].update(strategy_update)

    # ==================== 持仓信息更新 ====================

    def update_position(self, position, unrealized_pnl: float = 0.0) -> None:
        """更新持仓信息（支持 Position 对象或旧 dict）"""
        if hasattr(position, "to_web_dict"):
            snapshot = position.to_web_dict()
            snapshot["unrealized_pnl"] = unrealized_pnl
        else:
            snapshot = {
                'size': position.get('size', 0.0),
                'entry_price': position.get('entry_price', 0.0),
                'sl': position.get('sl', 0.0),
                'tp': position.get('tp', 0.0),
                'entry_time': position.get('entry_time', 0),
                'leverage': position.get('leverage', 10.0),
                'unrealized_pnl': unrealized_pnl,
            }
        with self._lock:
            self._data['position'].update(snapshot)
        self._notify_subscribers('position', dict(self._data['position']))

    # ==================== 账户信息更新 ====================

    def update_account(self, **kwargs) -> None:
        """更新账户信息"""
        with self._lock:
            self._data['account'].update(kwargs)
        self._notify_subscribers('account', dict(self._data['account']))

    def update_balance(self, balance: float) -> None:
        """更新余额"""
        with self._lock:
            self._data['account']['balance'] = balance
            payload = dict(self._data['account'])
        self._notify_subscribers('account', payload)

    def get_account(self) -> Dict[str, Any]:
        """获取账户信息快照。"""
        with self._lock:
            return dict(self._data['account'])

    # ==================== 交易记录 ====================

    def add_trade(self, trade: Dict) -> None:
        """添加交易记录"""
        with self._lock:
            self._trades_buffer.appendleft(trade)
            self._data['trades'] = list(self._trades_buffer)
        self._notify_subscribers('trade', trade)

    def log_entry(self, side: str, price: float, leverage: float, sl: float, tp: float, regime: str) -> None:
        """记录开仓"""
        trade = {
            'type': 'entry',
            'side': side,
            'price': price,
            'leverage': leverage,
            'sl': sl,
            'tp': tp,
            'regime': regime,
            'time': int(time.time() * 1000),
        }
        self.add_trade(trade)

    def log_exit(self, reason: str, price: float, pnl: float, fee: float, balance: float) -> None:
        """记录平仓"""
        trade = {
            'type': 'exit',
            'reason': reason,
            'price': price,
            'pnl': pnl,
            'fee': fee,
            'balance': balance,
            'time': int(time.time() * 1000),
        }
        self.add_trade(trade)

    # ==================== 告警 ====================

    def add_alert(self, alert_type: str, message: str, details: Optional[Dict] = None) -> None:
        """添加告警"""
        alert = {
            'type': alert_type,
            'message': message,
            'details': details or {},
            'time': int(time.time() * 1000),
        }
        with self._lock:
            self._alerts_buffer.appendleft(alert)
            self._data['alerts'] = list(self._alerts_buffer)
        self._notify_subscribers('alert', alert)

    # ==================== 系统状态 ====================

    def update_system(self, **kwargs) -> None:
        """更新系统状态"""
        with self._lock:
            self._data['system'].update(kwargs)
            self._data['system']['uptime'] = int(time.time() - self._data['system']['start_time'])
        self._notify_subscribers('system', self._data['system'])

    def set_status(self, status: str) -> None:
        """设置系统状态"""
        self.update_system(status=status)

    def set_ws_connected(self, connected: bool) -> None:
        """设置 WebSocket 连接状态"""
        self.update_system(ws_connected=connected)

    def set_trading_mode(self, mode: str) -> None:
        """设置交易模式（dashboard / paper / live）"""
        self.update_system(trading_mode=mode)

    # ==================== 数据获取 ====================

    def get_snapshot(self) -> Dict[str, Any]:
        """获取完整快照"""
        with self._lock:
            snapshot = {
                'market': self._data['market'].copy(),
                'strategy': self._data['strategy'].copy(),
                'position': self._data['position'].copy(),
                'account': self._data['account'].copy(),
                'trades': self._data['trades'][:20],  # 最近20条
                'alerts': self._data['alerts'][:10],   # 最近10条
                'system': self._data['system'].copy(),
            }
        return snapshot

    def get_market(self) -> Dict[str, Any]:
        """获取市场数据"""
        with self._lock:
            return self._data['market'].copy()

    def get_strategy(self) -> Dict[str, Any]:
        """获取策略状态"""
        with self._lock:
            return self._data['strategy'].copy()

    def get_position(self) -> Dict[str, Any]:
        """获取持仓信息"""
        with self._lock:
            return self._data['position'].copy()

    def get_trades(self, limit: int = 50) -> List[Dict]:
        """获取交易历史"""
        with self._lock:
            return self._data['trades'][:limit]

    def get_alerts(self, limit: int = 20) -> List[Dict]:
        """获取告警历史"""
        with self._lock:
            return self._data['alerts'][:limit]

    def get_system(self) -> Dict[str, Any]:
        """获取系统状态"""
        with self._lock:
            return self._data['system'].copy()
