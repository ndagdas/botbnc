import asyncio, logging, threading, time, json, re
from pathlib import Path
from flask import Flask, request, jsonify, send_from_directory
from .config import settings
from .feed import MarketState, binance_loop
from .signal_manager import SignalManager
from .execution import Execution
from .score_engine import calculate_score

logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
log=logging.getLogger('obe')
app=Flask(__name__)
state=MarketState(); execution=Execution(settings); manager=SignalManager(settings,state,execution)
stop_events={}; feed_threads={}

def start_feeds(symbol):
    if symbol in feed_threads and feed_threads[symbol].is_alive(): return
    ev=threading.Event(); stop_events[symbol]=ev
    def worker():
        async def main():
            await binance_loop(symbol,state,ev)
        asyncio.run(main())
    t=threading.Thread(target=worker,daemon=True,name=f'feeds-{symbol}')
    t.start(); feed_threads[symbol]=t

def auth_ok(data):
    # Fail closed: a public TradingView endpoint must never run without a secret.
    expected = settings.webhook_secret
    supplied = data.get('webhookSecret', data.get('webhook_secret', data.get('secret', '')))
    return bool(expected) and isinstance(supplied, str) and supplied == expected

def normalize_tv_symbol(value):
    symbol = str(value or '').strip().upper()
    symbol = symbol.split(':')[-1]
    for suffix in ('.P',):
        if symbol.endswith(suffix):
            symbol = symbol[:-len(suffix)]
    return symbol

@app.post('/webhook')
def webhook():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'status': 'rejected', 'reason': 'json_object_required'}), 400
    if not auth_ok(data):
        return jsonify({'status': 'rejected', 'reason': 'invalid_or_unconfigured_webhook_secret'}), 401

    symbol = normalize_tv_symbol(data.get('symbol', data.get('ticker', '')))
    if not re.fullmatch(r'[A-Z0-9]{2,30}USDT', symbol):
        return jsonify({'status': 'rejected', 'reason': 'symbol_must_be_usdt_perpetual'}), 400

    # TradingView Pine payload compatibility: accept action/side in either
    # field, including LONG/BUY casing and an empty action with a valid side.
    action_value = data.get('action')
    if action_value is None or not str(action_value).strip():
        action_value = data.get('side', '')
    action = str(action_value).strip().lower()
    side = str(data.get('side', '')).strip().lower()
    if action not in ('long', 'buy') and side not in ('long', 'buy'):
        return jsonify({'status': 'rejected', 'reason': 'long_signal_only'}), 400

    signal_id = str(data.get('signal_id') or data.get('signalId') or '').strip()
    if not signal_id:
        # TradingView should send a stable ID. This fallback is unique but cannot
        # deduplicate repeated alerts across separate webhook deliveries.
        signal_id = f'{symbol}-{int(time.time() * 1000)}'
    if len(signal_id) > 120:
        return jsonify({'status': 'rejected', 'reason': 'signal_id_too_long'}), 400

    try:
        start_feeds(symbol)
        signal, created = manager.start(symbol, signal_id, source='tradingview')
        return jsonify({
            'status': signal.status,
            'accepted': True,
            'created': created,
            'duplicate': not created,
            'signal_id': signal.signal_id,
            'symbol': signal.symbol,
            'source': signal.source,
            'mode': 'paper_only',
            'window_seconds': settings.signal_window_seconds,
            'threshold': settings.score_threshold
        }), 202
    except ValueError as e:
        return jsonify({'status': 'rejected', 'reason': str(e)}), 409

@app.get('/status/<signal_id>')
def status(signal_id):
    s=manager.signals.get(signal_id)
    if not s: return jsonify({'error':'not_found'}),404
    return jsonify({'signal_id':s.signal_id,'symbol':s.symbol,'source':s.source,'status':s.status,'entered':s.entered,'monitoring_complete':s.monitoring_complete,'score':s.last_score,'scores':s.scores,'details':s.last_details,'gate':s.last_gate,'expires_at':s.expires_at,'last_error':s.last_error})


@app.get('/dashboard')
def dashboard():
    """Read-only paper signal dashboard; does not submit or manage orders."""
    return send_from_directory(Path(__file__).resolve().parent, 'dashboard.html')


@app.post('/paper/close/<signal_id>')
def close_paper_position(signal_id):
    position = next((p for p in execution.snapshot() if p.get('signal_id') == signal_id), None)
    if not position:
        return jsonify({'status': 'not_found'}), 404
    if position.get('status') != 'open':
        return jsonify({'status': 'already_closed', 'position': position}), 409
    book = state.books[('binance', position['symbol'])]
    if book.mid <= 0 or time.time() - book.updated_at > settings.stale_after_seconds:
        return jsonify({'status': 'rejected', 'reason': 'fresh_binance_price_unavailable'}), 409
    closed = execution.close_position(signal_id, book.mid)
    if not closed:
        return jsonify({'status': 'rejected', 'reason': 'paper_position_not_open'}), 409
    manager.open_symbols.discard(position['symbol'])
    return jsonify({'status': 'closed', 'position': closed}), 200


@app.get('/signals')
def signals_overview():
    """Compact in-memory overview of active and completed paper observations."""
    try:
        limit = min(500, max(1, int(request.args.get('limit', 200))))
    except (TypeError, ValueError):
        return jsonify({'error': 'limit_must_be_an_integer'}), 400

    # Refresh open paper positions from the latest Binance book even after the signal-observation window ends.
    for position in execution.snapshot():
        if position.get('status') == 'open':
            book = state.books[('binance', position['symbol'])]
            if (book.mid > 0 and book.updated_at > 0
                    and time.time() - book.updated_at <= settings.stale_after_seconds):
                execution.update_mark(position['signal_id'], book.mid)

    with manager.lock:
        all_signals = list(manager.signals.values())
        all_signals.sort(key=lambda item: item.created_at, reverse=True)
        selected = all_signals[:limit]
        rows = [{
            'signal_id': item.signal_id,
            'symbol': item.symbol,
            'source': item.source,
            'status': item.status,
            'entered': item.entered,
            'monitoring_complete': item.monitoring_complete,
            'score': round(item.last_score, 2),
            'threshold': settings.score_threshold,
            'gate': item.last_gate,
            'created_at': item.created_at,
            'expires_at': item.expires_at,
            'scores': item.scores,
            'last_error': item.last_error,
            'paper_position': next((p for p in execution.snapshot() if p.get('signal_id') == item.signal_id), None)
        } for item in selected]
        active_count = sum(1 for item in all_signals if not item.monitoring_complete)
        completed_count = sum(1 for item in all_signals if item.monitoring_complete)
        entered_count = sum(1 for item in all_signals if item.entered)

    return jsonify({
        'mode': 'paper_only',
        'total_signals_in_memory': len(all_signals),
        'active_count': active_count,
        'completed_count': completed_count,
        'paper_entered_count': entered_count,
        'paper_positions': execution.snapshot(),
        'paper_notional_usdt': execution.notional_usdt,
        'unrealized_net_pnl_usdt': round(sum(p.get('net_pnl_usdt', 0) for p in execution.snapshot() if p.get('status') == 'open'), 4),
        'returned_count': len(rows),
        'limit': limit,
        'signals': rows,
        'note': 'In-memory only: records may be lost when the Heroku dyno restarts.'
    })


@app.post('/test/start')
def test_start():
    """Manually start public market-data feeds without a TradingView webhook."""
    data = request.get_json(silent=True) or {}
    symbol = str(data.get('symbol', 'BTCUSDT')).upper().replace('.P', '').split(':')[-1]
    if not symbol.endswith('USDT') or not symbol[:-4].isalnum():
        return jsonify({'error': 'invalid_usdt_symbol'}), 400
    start_feeds(symbol)
    return jsonify({'status': 'feed_start_requested', 'symbol': symbol,
                    'analysis_exchange': 'binance', 'execution_exchange': 'mexc', 'execution_mode': 'paper_only'}), 202

@app.get('/diagnostics/<symbol>')
def diagnostics(symbol):
    symbol = symbol.upper()
    metrics = state.metrics(symbol)
    ev = state.events[('binance', symbol)]
    m = metrics['binance']
    book = state.books[('binance', symbol)]
    flow = state.flows[('binance', symbol)]
    return jsonify({
        'symbol': symbol,
        'analysis_exchange': 'binance',
        'execution_exchange': 'mexc',
        'binance': {
            'connected': ev['connected'],
            'book_connected': ev['book_connected'], 'trade_connected': ev['trade_connected'],
            'book_updates': ev['book'], 'trade_updates': ev['trade'],
            'book_age_seconds': round(time.time()-book.updated_at, 2) if book.updated_at else None,
            'trade_age_seconds': round(time.time()-flow.updated_at, 2) if flow.updated_at else None,
            'spread_bps': round(m.spread_bps, 3) if m.spread_bps < 1e8 else None,
            'bid_depth_usdt': round(m.bid_depth_usdt, 2),
            'ask_depth_usdt': round(m.ask_depth_usdt, 2),
            'book_parsed_levels': ev['book_parsed_levels'],
            'book_parse_errors': ev['book_parse_errors'],
            'trade_parse_errors': ev['trade_parse_errors'],
            'book_raw_sample': ev['book_raw'], 'trade_raw_sample': ev['trade_raw'],
            'buy_ratio_30s': round(m.buy_ratio, 4),
            'valid': bool(m.valid),
            'validity_note': '' if m.valid else 'waiting_for_fresh_binance_book_and_trade',
            'last_error': ev['last_error']
        },
        'note': 'Only Binance order book and trade flow are used for analysis. MEXC is the configured execution destination; no live orders are sent.'
    })


@app.get('/score/<symbol>')
def score_snapshot(symbol):
    symbol = symbol.upper()
    metrics = state.metrics(symbol)
    score, parts = calculate_score(metrics, settings.max_spread_bps, settings.stale_after_seconds)
    gate_ok, gate_reason = execution.precheck(symbol, metrics)
    entry_ready = gate_ok and score >= settings.score_threshold
    return jsonify({'symbol': symbol, 'score': score, 'threshold': settings.score_threshold,
                    'entry_ready': bool(entry_ready), 'gate': gate_reason, 'execution': 'paper_only',
                    'components': parts})

@app.post('/test/signal')
def test_signal():
    """Start a paper-only observation using already-running public feeds."""
    data = request.get_json(silent=True) or {}
    symbol = str(data.get('symbol', 'BTCUSDT')).upper().replace('.P', '').split(':')[-1]
    if not symbol.endswith('USDT') or not symbol[:-4].isalnum():
        return jsonify({'error': 'invalid_usdt_symbol'}), 400
    start_feeds(symbol)
    signal_id = str(data.get('signal_id') or f'MANUAL-{symbol}-{int(time.time()*1000)}')
    try:
        signal, created = manager.start(symbol, signal_id, source='manual_test')
        return jsonify({'status': signal.status, 'created': created, 'signal_id': signal.signal_id,
                        'symbol': symbol, 'mode': 'paper_only',
                        'window_seconds': settings.signal_window_seconds}), 202
    except ValueError as exc:
        return jsonify({'status': 'rejected', 'reason': str(exc)}), 409

@app.get('/history/<symbol>')
def history(symbol):
    from pathlib import Path
    path = Path(__file__).resolve().parent / 'data' / 'signal_observations.jsonl'
    if not path.exists(): return jsonify({'symbol': symbol.upper(), 'observations': []})
    rows = []
    try:
        for line in path.read_text(encoding='utf-8').splitlines()[-2000:]:
            try:
                item = json.loads(line)
                if item.get('symbol') == symbol.upper(): rows.append(item)
            except json.JSONDecodeError: pass
    except OSError as exc: return jsonify({'error': str(exc)}), 500
    return jsonify({'symbol': symbol.upper(), 'count': len(rows), 'observations': rows[-200:]})

@app.get('/health')
def health(): return jsonify({'status':'running','mode':settings.mode,'signal_window_seconds':settings.signal_window_seconds,'candle_seconds':settings.candle_seconds,'max_candles':settings.max_candles,'analysis_exchange':'binance','execution_exchange':'mexc','execution_mode':'paper_only' if settings.mode!='live' else 'live_blocked','active_feed_symbols':list(feed_threads),'active_signals':sum(1 for x in manager.signals.values() if x.status=='watching'),'auto_evaluation':'enabled','feed_symbols':list(feed_threads),'score_threshold':settings.score_threshold,'min_buy_ratio':settings.min_buy_ratio,'observation_log':'data/signal_observations.jsonl','webhook_secret_configured':bool(settings.webhook_secret),'tradingview_webhook':'/observer/webhook'})

if __name__=='__main__':
    log.info('Order Book Engine starting in %s mode',settings.mode)
    app.run(host=settings.host,port=settings.port,debug=False,threaded=True)
