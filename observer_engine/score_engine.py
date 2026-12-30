"""V9 cross-venue order-book confirmation scoring (research/paper only)."""
from dataclasses import dataclass
from typing import Dict
import time

@dataclass
class VenueMetrics:
    imbalance: float = 0.0
    buy_ratio: float = 0.5
    bid_persistence: float = 0.5
    price_response: float = 0.0
    spread_bps: float = 1e9
    bid_depth_usdt: float = 0.0
    ask_depth_usdt: float = 0.0
    updated_at: float = 0.0
    valid: bool = False

def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, float(x)))

def venue_quality(m: VenueMetrics, now=None, stale_after=3.0):
    now = time.time() if now is None else now
    age = max(0.0, now - m.updated_at) if m.updated_at else 1e9
    if not m.valid or age > stale_after:
        return 0.0
    depth_quality = clamp(min(m.bid_depth_usdt, m.ask_depth_usdt) / 50000.0)
    freshness = clamp(1.0 - age / stale_after)
    return max(0.05, depth_quality) * freshness

def calculate_score(metrics: Dict[str, VenueMetrics], max_spread_bps=20.0, stale_after=3.0):
    now = time.time()
    required = ('binance', 'mexc')
    quality = {k: venue_quality(metrics[k], now, stale_after) if k in metrics else 0.0 for k in required}
    usable = {k: metrics[k] for k in required if quality[k] > 0}
    if len(usable) != 2:
        return 0.0, {'error': 'both_venues_must_be_fresh', 'venues': list(usable),
                     'venue_quality': {k: round(v, 3) for k, v in quality.items()}}
    weights = {k: quality[k] for k in required}
    total = sum(weights.values()) or 1.0
    avg = lambda fn: sum(weights[k] * fn(usable[k]) for k in required) / total

    # Score parts: book 20, taker buy flow 25, bid persistence 15,
    # price response 15, cross-venue agreement 10, MEXC execution 15.
    book = avg(lambda v: clamp((v.imbalance + 1.0) / 2.0)) * 20
    flow = avg(lambda v: clamp((v.buy_ratio - 0.35) / 0.40)) * 25
    persist = avg(lambda v: clamp(v.bid_persistence)) * 15
    response = avg(lambda v: clamp((v.price_response + 0.0005) / 0.001)) * 15

    # Agreement penalizes opposite-direction order-book and taker-flow signals.
    b_imb = [usable[k].imbalance for k in required]
    b_flow = [usable[k].buy_ratio - 0.5 for k in required]
    def directional_agreement(values):
        signs = [1 if x > 0.03 else (-1 if x < -0.03 else 0) for x in values]
        if signs[0] == signs[1] and signs[0] != 0: return 1.0
        if signs[0] == 0 or signs[1] == 0: return 0.5
        return 0.0
    agreement = (0.45 * directional_agreement(b_imb) + 0.55 * directional_agreement(b_flow)) * 10

    mexc = usable['mexc']
    spread_score = clamp(1.0 - mexc.spread_bps / max(max_spread_bps, 0.01))
    depth_score = clamp(min(mexc.bid_depth_usdt, mexc.ask_depth_usdt) / 50000.0)
    execution = (0.6 * spread_score + 0.4 * depth_score) * 15
    score = round(book + flow + persist + response + agreement + execution, 2)
    details = {
        'book_imbalance': round(book, 2), 'market_buy_flow': round(flow, 2),
        'bid_persistence': round(persist, 2), 'price_response': round(response, 2),
        'venue_agreement': round(agreement, 2), 'mexc_execution': round(execution, 2),
        'venues': list(usable), 'venue_quality': {k: round(v, 3) for k, v in weights.items()},
        'agreement_checks': {'book_imbalance_same_direction': directional_agreement(b_imb) == 1.0,
                             'taker_flow_same_direction': directional_agreement(b_flow) == 1.0},
        'raw': {k: {'imbalance': round(v.imbalance, 4), 'buy_ratio': round(v.buy_ratio, 4),
                    'bid_persistence': round(v.bid_persistence, 4), 'price_response': round(v.price_response, 6),
                    'spread_bps': round(v.spread_bps, 3), 'bid_depth_usdt': round(v.bid_depth_usdt, 2),
                    'ask_depth_usdt': round(v.ask_depth_usdt, 2)} for k, v in usable.items()}
    }
    return score, details
