"""Paper execution gate. Live order routing is deliberately disabled."""
import logging
log = logging.getLogger(__name__)

class Execution:
    def __init__(self, settings):
        self.settings = settings
        self.paper_orders = {}

    def precheck(self, symbol, metrics):
        # Both venues must be fresh, liquid, and show minimum taker-buy participation.
        for venue in ('binance', 'mexc'):
            m = metrics.get(venue)
            if not m or not m.valid:
                return False, f'{venue}_data_invalid'
            if m.spread_bps > self.settings.max_spread_bps:
                return False, f'{venue}_spread_too_wide'
            if min(m.bid_depth_usdt, m.ask_depth_usdt) < self.settings.min_depth_usdt:
                return False, f'{venue}_depth_too_low'
            if m.buy_ratio < self.settings.min_buy_ratio:
                return False, f'{venue}_taker_buy_ratio_below_minimum'
        return True, 'all_prechecks_passed'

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
