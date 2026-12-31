"""Paper execution gate. Live order routing is deliberately disabled."""
import logging
import time

log = logging.getLogger(__name__)

class Execution:
    def __init__(self, settings):
        self.settings = settings
        self.paper_orders = {}
        self.lock = __import__('threading').RLock()
        self.notional_usdt = 100.0
        # Conservative estimate only; actual exchange fees are not incurred in paper mode.
        self.fee_rate = 0.0004

    def precheck(self, symbol, metrics):
        m = metrics.get('binance')
        if not m or not m.valid:
            return False, 'binance_data_invalid'
        if m.spread_bps > self.settings.max_spread_bps:
            return False, 'binance_spread_too_wide'
        if min(m.bid_depth_usdt, m.ask_depth_usdt) < self.settings.min_depth_usdt:
            return False, 'binance_depth_too_low'
        if m.buy_ratio < self.settings.min_buy_ratio:
            return False, 'binance_taker_buy_ratio_below_minimum'
        return True, 'binance_prechecks_passed'

    def open_long(self, symbol, signal_id, score, parts, entry_price):
        if self.settings.mode != 'paper':
            log.error('LIVE mode blocked: no live order adapter is enabled.')
            return {'accepted': False, 'mode': 'blocked_live', 'reason': 'live_execution_not_implemented'}
        if not entry_price or entry_price <= 0:
            return {'accepted': False, 'mode': 'paper', 'reason': 'invalid_entry_price'}
        with self.lock:
            if signal_id in self.paper_orders:
                return {'accepted': False, 'mode': 'paper', 'reason': 'duplicate_signal_id'}
            qty = self.notional_usdt / entry_price
            order = {
                'accepted': True, 'mode': 'paper', 'symbol': symbol,
                'signal_id': signal_id, 'score': score, 'details': parts,
                'side': 'LONG', 'status': 'open', 'notional_usdt': self.notional_usdt,
                'quantity': qty, 'entry_price': entry_price, 'mark_price': entry_price,
                'opened_at': time.time(), 'updated_at': time.time(),
                'gross_pnl_usdt': 0.0, 'estimated_fees_usdt': self.notional_usdt * self.fee_rate * 2,
                'net_pnl_usdt': -self.notional_usdt * self.fee_rate * 2,
                'pnl_pct': -self.fee_rate * 2 * 100,
                'post_entry_candles': [], 'current_candle': None,
                'tracking_seconds': 180, 'tracking_candles': 3
            }
            self.paper_orders[signal_id] = order
            log.info('PAPER LONG %s signal=%s score=%.2f entry=%.8f notional=%.2f',
                     symbol, signal_id, score, entry_price, self.notional_usdt)
            return dict(order)

    def update_mark(self, signal_id, mark_price):
        if not mark_price or mark_price <= 0:
            return None
        with self.lock:
            order = self.paper_orders.get(signal_id)
            if not order or order.get('status') != 'open':
                return None
            order['mark_price'] = float(mark_price)
            order['updated_at'] = time.time()
            gross = (order['mark_price'] - order['entry_price']) * order['quantity']
            exit_fee = order['quantity'] * order['mark_price'] * self.fee_rate
            fees = order['notional_usdt'] * self.fee_rate + exit_fee
            order['gross_pnl_usdt'] = gross
            order['estimated_fees_usdt'] = fees
            order['net_pnl_usdt'] = gross - fees
            order['pnl_pct'] = (order['net_pnl_usdt'] / order['notional_usdt']) * 100

            # Three 180-second OHLC candles measured from actual paper entry.
            elapsed = max(0.0, order['updated_at'] - order['opened_at'])
            bucket = int(elapsed // order['tracking_seconds'])
            current = order.get('current_candle')
            if bucket < order['tracking_candles']:
                if current is None or current.get('candle') != bucket + 1:
                    if current is not None:
                        current['complete'] = True
                        current['change_pct'] = (current['close'] / order['entry_price'] - 1) * 100
                        current['direction'] = 'UP' if current['close'] > current['open'] else ('DOWN' if current['close'] < current['open'] else 'FLAT')
                        order['post_entry_candles'].append(dict(current))
                    current = {'candle': bucket + 1, 'start_seconds': bucket * 180,
                               'end_seconds': (bucket + 1) * 180, 'open': float(mark_price),
                               'high': float(mark_price), 'low': float(mark_price),
                               'close': float(mark_price), 'complete': False}
                    order['current_candle'] = current
                else:
                    current['high'] = max(current['high'], float(mark_price))
                    current['low'] = min(current['low'], float(mark_price))
                    current['close'] = float(mark_price)
                current['change_pct'] = (current['close'] / order['entry_price'] - 1) * 100
                current['direction'] = 'UP' if current['close'] > current['open'] else ('DOWN' if current['close'] < current['open'] else 'FLAT')
            elif current is not None:
                current['complete'] = True
                current['change_pct'] = (current['close'] / order['entry_price'] - 1) * 100
                current['direction'] = 'UP' if current['close'] > current['open'] else ('DOWN' if current['close'] < current['open'] else 'FLAT')
                if not order['post_entry_candles'] or order['post_entry_candles'][-1]['candle'] != current['candle']:
                    order['post_entry_candles'].append(dict(current))
                order['current_candle'] = None
            return dict(order)


    def close_position(self, signal_id, exit_price):
        if not exit_price or exit_price <= 0:
            return None
        with self.lock:
            order = self.paper_orders.get(signal_id)
            if not order or order.get('status') != 'open':
                return None
            self.update_mark(signal_id, exit_price)
            order = self.paper_orders[signal_id]
            order['status'] = 'closed'
            order['exit_price'] = float(exit_price)
            order['closed_at'] = time.time()
            order['updated_at'] = order['closed_at']
            current = order.get('current_candle')
            if current is not None:
                current['complete'] = True
                current['change_pct'] = (current['close'] / order['entry_price'] - 1) * 100
                current['direction'] = 'UP' if current['close'] > current['open'] else ('DOWN' if current['close'] < current['open'] else 'FLAT')
                if not order['post_entry_candles'] or order['post_entry_candles'][-1]['candle'] != current['candle']:
                    order['post_entry_candles'].append(dict(current))
                order['current_candle'] = None
            return dict(order)

    def snapshot(self):
        with self.lock:
            return [dict(x) for x in self.paper_orders.values()]
