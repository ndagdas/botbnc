"""V10 Binance-only order-book confirmation scoring (research/paper only)."""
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
    m = metrics.get('binance')
    quality = venue_quality(m, now, stale_after) if m else 0.0
    if not m or quality <= 0:
        return 0.0, {'error': 'binance_data_must_be_fresh', 'venues': [],
                     'venue_quality': {'binance': round(quality, 3)}}

    # Binance-only 100-point scale. Former cross-venue and MEXC execution
    # points are reassigned to Binance-observable book/flow/persistence/response.
    book = clamp((m.imbalance + 1.0) / 2.0) * 25
    flow = clamp((m.buy_ratio - 0.35) / 0.40) * 30
    persist = clamp(m.bid_persistence) * 20
    response = clamp((m.price_response + 0.0005) / 0.001) * 25
    spread_score = clamp(1.0 - m.spread_bps / max(max_spread_bps, 0.01))
    depth_score = clamp(min(m.bid_depth_usdt, m.ask_depth_usdt) / 50000.0)
    market_quality = (0.6 * spread_score + 0.4 * depth_score)
    # Quality remains a gate/weight, not a separate bonus, to preserve the
    # established score threshold semantics.
    score = round((book + flow + persist + response) * max(0.05, quality), 2)
    details = {
        'book_imbalance': round(book, 2), 'market_buy_flow': round(flow, 2),
        'bid_persistence': round(persist, 2), 'price_response': round(response, 2),
        'binance_market_quality': round(market_quality, 3),
        'venues': ['binance'], 'venue_quality': {'binance': round(quality, 3)},
        'raw': {'binance': {'imbalance': round(m.imbalance, 4), 'buy_ratio': round(m.buy_ratio, 4),
            'bid_persistence': round(m.bid_persistence, 4), 'price_response': round(m.price_response, 6),
            'spread_bps': round(m.spread_bps, 3), 'bid_depth_usdt': round(m.bid_depth_usdt, 2),
            'ask_depth_usdt': round(m.ask_depth_usdt, 2)}}
    }
    return score, details
