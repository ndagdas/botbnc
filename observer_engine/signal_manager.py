"""TradingView-triggered intrabar observation and paper-only confirmation."""
import time, uuid, threading, logging, json
from pathlib import Path
from dataclasses import dataclass, field
from typing import Dict
from .score_engine import calculate_score

log = logging.getLogger(__name__)
DATA_DIR = Path(__file__).resolve().parent / 'data'
DATA_DIR.mkdir(exist_ok=True)
OBSERVATIONS = DATA_DIR / 'signal_observations.jsonl'

@dataclass
class Signal:
    signal_id: str
    symbol: str
    created_at: float
    expires_at: float
    last_score: float = 0.0
    scores: list = field(default_factory=list)
    status: str = 'watching'
    entered: bool = False
    monitoring_complete: bool = False
    last_error: str = ''
    last_details: dict = field(default_factory=dict)
    last_gate: str = 'waiting_for_market_data'
    source: str = 'tradingview'

class SignalManager:
    def __init__(self, settings, state, execution):
        self.settings, self.state, self.execution = settings, state, execution
        self.signals: Dict[str, Signal] = {}
        self.open_symbols = set()
        self.lock = threading.RLock()
        self.workers = {}

    def start(self, symbol, signal_id=None, source='tradingview'):
        with self.lock:
            sid = signal_id or str(uuid.uuid4())
            if sid in self.signals:
                return self.signals[sid], False
            if symbol in self.open_symbols or any(s.symbol == symbol and s.status == 'watching' for s in self.signals.values()):
                raise ValueError('symbol_already_active_or_open')
            now = time.time()
            s = Signal(sid, symbol, now, now + self.settings.signal_window_seconds, source=source)
            self.signals[sid] = s
            worker = threading.Thread(target=self._monitor, args=(sid,), daemon=True, name=f'observe-{symbol}-{sid[:8]}')
            self.workers[sid] = worker
            worker.start()
            log.info('Signal monitoring started: %s %s source=%s', symbol, sid, source)
            return s, True

    def _record(self, row):
        try:
            with OBSERVATIONS.open('a', encoding='utf-8') as f:
                f.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
        except Exception as exc:
            log.warning('Observation persistence failed: %s', exc)

    def _monitor(self, sid):
        interval = max(0.25, float(getattr(self.settings, 'evaluation_interval_seconds', 1.0)))
        while True:
            with self.lock:
                s = self.signals.get(sid)
                if not s or s.monitoring_complete:
                    return
            try:
                self.evaluate(sid)
            except Exception as exc:
                log.exception('Signal evaluation failed for %s', sid)
                with self.lock:
                    if sid in self.signals:
                        self.signals[sid].last_error = str(exc)[:300]
            with self.lock:
                s = self.signals.get(sid)
                if not s or s.monitoring_complete:
                    return
                remaining = max(0.0, s.expires_at - time.time())
            if remaining <= 0:
                return
            time.sleep(min(interval, remaining))

    def evaluate(self, sid):
        with self.lock:
            s = self.signals[sid]
            if s.monitoring_complete:
                return {'status': s.status, 'monitoring_complete': True, 'score': s.last_score}
            now = time.time()
            if now >= s.expires_at:
                s.monitoring_complete = True
                self._record({'at': now, 'signal_id': sid, 'symbol': s.symbol,
                              'status': s.status, 'event': 'observation_window_complete',
                              'score': s.last_score})
                return {'status': s.status, 'monitoring_complete': True, 'score': s.last_score}

            metrics = self.state.metrics(s.symbol)
            score, parts = calculate_score(metrics, self.settings.max_spread_bps, self.settings.stale_after_seconds)
            gate_ok, gate_reason = self.execution.precheck(s.symbol, metrics)
            s.last_score, s.last_details, s.last_gate = score, parts, gate_reason
            bucket = int((now - s.created_at) // self.settings.candle_seconds)
            sample = {'bucket': bucket, 'score': score, 'at': now, 'parts': parts, 'gate': gate_reason}
            if not s.scores or s.scores[-1].get('bucket') != bucket:
                s.scores.append(sample)
            else:
                s.scores[-1].update(sample)

            self._record({'at': now, 'signal_id': sid, 'symbol': s.symbol, 'source': s.source,
                          'status': s.status, 'score': score, 'threshold': self.settings.score_threshold,
                          'gate': gate_reason, 'parts': parts})

            # Once entered, keep observing until the full signal window ends,
            # but never create a second paper entry for this signal.
            if s.entered:
                self.execution.update_mark(s.signal_id, self.state.books[('binance', s.symbol)].mid)
                return {'status': 'entered', 'score': score, 'bucket': bucket,
                        'details': parts, 'gate': gate_reason, 'monitoring_complete': False}

            # Intrabar: enter once at the first score + market-quality pass.
            if score >= self.settings.score_threshold and 'error' not in parts and gate_ok:
                entry_price = self.state.books[('binance', s.symbol)].mid
                result = self.execution.open_long(s.symbol, s.signal_id, score, parts, entry_price)
                if result.get('accepted'):
                    s.status, s.entered = 'entered', True
                    self.open_symbols.add(s.symbol)
                    self._record({'at': time.time(), 'signal_id': sid, 'symbol': s.symbol,
                                  'status': 'paper_entered', 'score': score, 'execution': result})
                    log.info('Paper signal entered: %s score=%.2f', sid, score)
                    return {'status': 'entered', 'score': score, 'details': parts, 'execution': result}
            return {'status': 'watching', 'score': score, 'bucket': bucket,
                    'details': parts, 'gate': gate_reason}
