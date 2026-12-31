"""Paper execution gate. Live order routing is deliberately disabled."""
import logging

log = logging.getLogger(__name__)


class Execution:
    def __init__(self, settings):
        self.settings = settings
        self.paper_orders = {}

    def precheck(self, symbol, metrics):
        # Binance is the sole market-analysis source. MEXC is only the
        # configured execution destination; its order book is not consulted.
        m = metrics.get('binance')
        if not m or not m.valid:
            return False, 'binance_data_invalid'
        if m.spread_bps > self.settings.max_spread_bps:
            return False, 'binance_spread_too_wide'

        bid_depth = max(0.0, float(m.bid_depth_usdt))
        ask_depth = max(0.0, float(m.ask_depth_usdt))
        min_side_depth = min(bid_depth, ask_depth)
        total_depth = bid_depth + ask_depth

        # The legacy policy is the default and preserves the existing gate.
        # The opt-in two-sided policy is deliberately configurable so it can
        # be evaluated in paper mode before changing production thresholds.
        if self.settings.depth_policy == 'two_sided':
            if min_side_depth < self.settings.adaptive_min_side_depth_usdt:
                return False, 'binance_depth_side_too_low'
            if total_depth < self.settings.adaptive_min_total_depth_usdt:
                return False, 'binance_total_depth_too_low'
            if min_side_depth > 0:
                depth_ratio = max(bid_depth, ask_depth) / min_side_depth
                if depth_ratio > self.settings.adaptive_max_depth_ratio:
                    return False, 'binance_depth_imbalance_too_high'
        else:
            if min_side_depth < self.settings.min_depth_usdt:
                return False, 'binance_depth_too_low'

        if m.buy_ratio < self.settings.min_buy_ratio:
            return False, 'binance_taker_buy_ratio_below_minimum'
        return True, 'binance_prechecks_passed'

    def open_long(self, symbol, signal_id, score, parts):
        if self.settings.mode != 'paper':
            log.error('LIVE mode blocked: no live order adapter is enabled.')
            return {'accepted': False, 'mode': 'blocked_live', 'reason': 'live_execution_not_implemented'}
        if signal_id in self.paper_orders:
            return {'accepted': False, 'mode': 'paper', 'reason': 'duplicate_signal_id'}
        order = {'accepted': True, 'mode': 'paper', 'symbol': symbol,
                 'signal_id': signal_id, 'score': score, 'details': parts}
        self.paper_orders[signal_id] = order
        log.info('PAPER LONG %s signal=%s score=%.2f', symbol, signal_id, score)
        return order
