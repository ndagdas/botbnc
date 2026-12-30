from dataclasses import dataclass, field
from collections import deque
import time

@dataclass
class Book:
    bids: dict = field(default_factory=dict)
    asks: dict = field(default_factory=dict)
    updated_at: float = 0.0
    source: str = ""

    @property
    def mid(self):
        if not self.bids or not self.asks: return 0.0
        return (max(self.bids) + min(self.asks)) / 2

    @property
    def spread_bps(self):
        if not self.bids or not self.asks or self.mid <= 0: return 1e9
        return (min(self.asks) - max(self.bids)) / self.mid * 10000

    def depth(self, side: str, levels: int = 10) -> float:
        rows = sorted((self.bids if side == "bid" else self.asks).items(), reverse=(side == "bid"))[:levels]
        return sum(p*q for p, q in rows)

@dataclass
class TradeFlow:
    window_seconds: int = 30
    trades: deque = field(default_factory=deque)
    updated_at: float = 0.0

    def add(self, is_buy: bool, price: float, qty: float):
        now = time.time()
        value = max(0.0, float(price) * float(qty))
        if value <= 0: return
        self.trades.append((now, bool(is_buy), value))
        self.updated_at = now
        self.prune(now)

    def prune(self, now=None):
        now = now or time.time()
        cutoff = now - self.window_seconds
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.popleft()

    @property
    def totals(self):
        self.prune()
        buy = sum(v for _, side, v in self.trades if side)
        sell = sum(v for _, side, v in self.trades if not side)
        return buy, sell

    @property
    def buy_ratio(self):
        buy, sell = self.totals
        total = buy + sell
        return buy / total if total else 0.5
