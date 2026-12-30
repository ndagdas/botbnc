"""Public Binance USD-M and MEXC Futures feeds with payload diagnostics.
MEXC depth quantities are contract quantities (not necessarily base-asset qty).
We deliberately do not label them USDT notional until contractSize is configured.
"""
import asyncio, json, logging, time
from collections import defaultdict, deque
import websockets
import requests
from .models import Book, TradeFlow

log = logging.getLogger(__name__)


def unwrap(payload):
    """Unwrap Binance combined streams and defensive nested data envelopes."""
    d = payload
    for _ in range(4):
        if not isinstance(d, dict):
            break
        if isinstance(d.get('data'), dict):
            d = d['data']
        else:
            break
    return d if isinstance(d, dict) else {}


class MarketState:
    def __init__(self):
        self.books = defaultdict(Book)
        self.flows = defaultdict(TradeFlow)
        self.mid_history = defaultdict(lambda: deque(maxlen=30))
        self.bid_history = defaultdict(lambda: deque(maxlen=20))
        self.contract_sizes = {}
        self.events = defaultdict(lambda: {
            'book': 0, 'trade': 0, 'last_error': '', 'connected': False,
            'book_connected': False, 'trade_connected': False,
            'book_raw': '', 'trade_raw': '', 'book_parsed_levels': 0,
            'trade_parse_errors': 0, 'book_parse_errors': 0,
            'bid_contract_qty': 0.0, 'ask_contract_qty': 0.0, 'contract_size': None,
        })

    def set_connected(self, venue, symbol, value, stream=None):
        ev = self.events[(venue, symbol)]
        if stream:
            ev[f'{stream}_connected'] = bool(value)
        ev['connected'] = bool(ev['book_connected'] or ev['trade_connected']) if stream else bool(value)

    def set_error(self, venue, symbol, error, stream=None):
        ev = self.events[(venue, symbol)]
        ev['last_error'] = str(error)[:300]
        if stream:
            ev[f'{stream}_connected'] = False
        ev['connected'] = bool(ev['book_connected'] or ev['trade_connected'])

    def snapshot(self, venue, symbol, bids, asks, mexc=False, raw='', incremental=False):
        b = self.books[(venue, symbol)]
        def apply_levels(existing, rows):
            # Binance sends a complete depth snapshot here; MEXC push.depth is
            # incremental: an empty side means 'no changes', not 'clear side'.
            if not isinstance(rows, (list, tuple)):
                return existing
            result = dict(existing) if incremental else {}
            for row in rows:
                try:
                    if isinstance(row, dict):
                        price = float(row.get('price', row.get('p')))
                        raw_qty = float(row.get('quantity', row.get('vol', row.get('v'))))
                    else:
                        price = float(row[0])
                        # MEXC rows are [price, contract_volume, order_count].
                        # Binance rows are [price, base_asset_quantity].
                        raw_qty = float(row[1])
                    qty = raw_qty
                    if mexc:
                        contract_size = self.contract_sizes.get(symbol)
                        if not contract_size:
                            continue
                        qty *= contract_size  # contracts -> base-asset quantity
                    if price <= 0 or raw_qty < 0:
                        continue
                    if raw_qty == 0:
                        result.pop(price, None)  # zero quantity deletes a price level
                    else:
                        result[price] = qty
                except (TypeError, ValueError, IndexError, KeyError):
                    continue
            return result
        b.bids = apply_levels(b.bids, bids)
        b.asks = apply_levels(b.asks, asks)
        b.updated_at = time.time()
        b.source = venue
        if b.mid:
            self.mid_history[(venue, symbol)].append((b.updated_at, b.mid))
        self.bid_history[(venue, symbol)].append((b.updated_at, b.depth('bid')))
        ev = self.events[(venue, symbol)]
        ev['book'] += 1
        ev['book_parsed_levels'] = len(b.bids) + len(b.asks)
        if raw:
            ev['book_raw'] = raw[:1200]
        if mexc:
            contract_size = self.contract_sizes.get(symbol)
            ev['contract_size'] = contract_size
            # Report the retained book, not just the most recent incremental packet.
            ev['bid_contract_qty'] = (sum(b.bids.values()) / contract_size) if contract_size else 0.0
            ev['ask_contract_qty'] = (sum(b.asks.values()) / contract_size) if contract_size else 0.0

    def trade(self, venue, symbol, price, qty, is_buy, raw=''):
        self.flows[(venue, symbol)].add(is_buy, float(price), float(qty))
        ev = self.events[(venue, symbol)]
        ev['trade'] += 1
        if raw:
            ev['trade_raw'] = raw[:1200]

    def metrics(self, symbol):
        from .score_engine import VenueMetrics
        out = {}
        now = time.time()
        for venue in ('binance', 'mexc'):
            b = self.books[(venue, symbol)]
            f = self.flows[(venue, symbol)]
            bd, ad = b.depth('bid'), b.depth('ask')
            denom = bd + ad
            imbalance = (bd-ad)/denom if denom else 0.0
            hist = list(self.bid_history[(venue, symbol)])
            persistence = 0.5
            if len(hist) >= 2 and hist[-2][1] > 0:
                persistence = max(0, min(1, hist[-1][1]/hist[-2][1]))
            mids = list(self.mid_history[(venue, symbol)])
            response = 0.0
            if len(mids) >= 2 and mids[0][1] > 0:
                response = (mids[-1][1]-mids[0][1])/mids[0][1]
            contract_ok = venue != 'mexc' or bool(self.contract_sizes.get(symbol))
            valid = bool(b.bids and b.asks and f.updated_at and now-b.updated_at <= 3 and now-f.updated_at <= 30 and contract_ok)
            out[venue] = VenueMetrics(imbalance, f.buy_ratio, persistence, response,
                b.spread_bps, bd, ad, max(b.updated_at, f.updated_at), valid)
        return out


async def _binance_depth(symbol, state, stop_event):
    stream = f'{symbol.lower()}@depth20@100ms'
    url = f'wss://fstream.binance.com/stream?streams={stream}'
    while not stop_event.is_set():
        try:
            async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_queue=4096) as ws:
                state.set_connected('binance', symbol, True, 'book')
                log.info('Binance depth connected: %s', symbol)
                async for raw in ws:
                    if stop_event.is_set(): break
                    msg = json.loads(raw); d = unwrap(msg)
                    if 'b' in d and 'a' in d:
                        state.snapshot('binance', symbol, d['b'], d['a'], raw=raw)
                    else:
                        state.events[('binance', symbol)]['book_parse_errors'] += 1
                        state.events[('binance', symbol)]['book_raw'] = raw[:1200]
        except Exception as e:
            state.set_error('binance', symbol, e, 'book'); log.warning('Binance depth %s: %s', symbol, e)
            await asyncio.sleep(3)


async def _binance_trades(symbol, state, stop_event):
    # Separate raw-stream endpoint avoids combined-envelope ambiguity during diagnosis.
    # Current USD-M docs expose the raw stream under /market/ws/.
    url = f'wss://fstream.binance.com/market/ws/{symbol.lower()}@aggTrade'
    while not stop_event.is_set():
        try:
            async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_queue=4096) as ws:
                state.set_connected('binance', symbol, True, 'trade')
                log.info('Binance trades connected: %s', symbol)
                async for raw in ws:
                    if stop_event.is_set(): break
                    msg = json.loads(raw); d = unwrap(msg)
                    try:
                        price, qty = d['p'], d['q']
                        maker_is_buyer = d['m']
                        if price is None or qty is None or not isinstance(maker_is_buyer, bool):
                            raise ValueError(f'unexpected aggTrade fields: {list(d.keys())}')
                        # m=true => buyer is maker => aggressive taker is seller.
                        state.trade('binance', symbol, price, qty, not maker_is_buyer, raw=raw)
                    except Exception as parse_error:
                        ev = state.events[('binance', symbol)]
                        ev['trade_parse_errors'] += 1
                        ev['trade_raw'] = raw[:1200]
                        log.warning('Binance aggTrade parse error: %s', parse_error)
        except Exception as e:
            state.set_error('binance', symbol, e, 'trade'); log.warning('Binance trades %s: %s', symbol, e)
            await asyncio.sleep(3)


async def binance_loop(symbol, state, stop_event):
    await asyncio.gather(_binance_depth(symbol, state, stop_event), _binance_trades(symbol, state, stop_event))


async def mexc_loop(symbol, state, stop_event):
    base = symbol[:-4] if symbol.endswith('USDT') else symbol
    # MEXC lists CYPH as a stock-futures contract, not CYPH_USDT.
    # Keep TradingView/Binance symbol normalization unchanged and map only the MEXC venue symbol.
    mexc_contract_symbols = {'CYPHUSDT': 'CYPHSTOCK_USDT'}
    contract = mexc_contract_symbols.get(symbol, f'{base}_USDT')
    # Fetch official contractSize from the standard public contract-detail endpoint.
    # Do not block WebSocket startup if the REST endpoint is temporarily unavailable.
    async def load_contract_size():
        while not stop_event.is_set() and not state.contract_sizes.get(symbol):
            try:
                response = await asyncio.to_thread(
                    requests.get,
                    'https://contract.mexc.com/api/v1/contract/detail',
                    params={'symbol': contract},
                    headers={'User-Agent': 'OrderBookConfirmationEngine/1.0', 'Accept': 'application/json'},
                    timeout=10,
                )
                response.raise_for_status()
                payload = response.json()
                detail = payload.get('data') if isinstance(payload, dict) else None
                size = float(detail.get('contractSize')) if isinstance(detail, dict) and detail.get('contractSize') is not None else 0.0
                if not isinstance(payload, dict) or not payload.get('success') or size <= 0:
                    raise ValueError(f'contract detail missing valid contractSize: {str(payload)[:300]}')
                state.contract_sizes[symbol] = size
                state.events[('mexc', symbol)]['contract_size'] = size
                log.info('MEXC contractSize loaded: %s = %s', contract, size)
                return
            except Exception as e:
                state.set_error('mexc', symbol, f'contractSize lookup: {e}')
                log.warning('MEXC contractSize lookup failed: %s', e)
                await asyncio.sleep(10)

    contract_task = asyncio.create_task(load_contract_size())
    while not stop_event.is_set():
        hb = None
        try:
            async with websockets.connect('wss://contract.mexc.com/edge', ping_interval=None, max_queue=4096) as ws:
                await ws.send(json.dumps({'method':'sub.depth','param':{'symbol':contract}}))
                await ws.send(json.dumps({'method':'sub.deal','param':{'symbol':contract,'compress':False}}))
                state.set_connected('mexc', symbol, True, 'book')
                state.set_connected('mexc', symbol, True, 'trade')
                log.info('MEXC subscriptions sent: %s depth + deal', contract)
                async def heartbeat():
                    while not stop_event.is_set():
                        await ws.send(json.dumps({'method':'ping'}))
                        await asyncio.sleep(15)
                hb = asyncio.create_task(heartbeat())
                # Use a receive timeout as well as heartbeats: a socket that stays
                # open but receives no market data must be recycled and diagnosed.
                while not stop_event.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=35)
                    except asyncio.TimeoutError:
                        raise TimeoutError(f'MEXC no inbound message for 35s ({contract})')

                    d = json.loads(raw)
                    if not isinstance(d, dict):
                        ev = state.events[('mexc', symbol)]
                        ev['book_raw'] = str(raw)[:1200]
                        log.warning('MEXC non-object message for %s: %s', contract, str(raw)[:300])
                        continue

                    channel = str(d.get('channel') or d.get('c') or '')
                    data = d.get('data')
                    if data is None:
                        data = d.get('result', {})
                    if channel in ('pong', 'rs.ping'):
                        continue

                    # Keep subscription acknowledgements and server-side errors visible.
                    if channel.startswith('rs.') or channel in ('error', 'rs.error'):
                        ev = state.events[('mexc', symbol)]
                        ev['book_raw'] = str(raw)[:1200]
                        if d.get('success') is False or 'error' in channel:
                            ev['last_error'] = f'MEXC subscription response: {str(d)[:250]}'
                            log.error('MEXC subscription rejected for %s: %s', contract, str(d)[:500])
                        else:
                            log.info('MEXC subscription acknowledgement for %s: %s', contract, str(d)[:300])
                        continue

                    # Accept documented channel names and tolerate a channel prefix/suffix
                    # change while still requiring the expected market-data fields.
                    if channel.endswith('push.depth') or channel == 'push.depth':
                        if isinstance(data, dict):
                            bids, asks = data.get('bids'), data.get('asks')
                            if isinstance(bids, list) and isinstance(asks, list):
                                state.snapshot('mexc', symbol, bids, asks, mexc=True, raw=raw, incremental=True)
                                log.debug('MEXC depth update %s: bids=%d asks=%d', contract, len(bids), len(asks))
                            else:
                                ev = state.events[('mexc', symbol)]
                                ev['book_parse_errors'] += 1; ev['book_raw'] = str(raw)[:1200]
                                log.warning('MEXC depth payload missing bids/asks for %s: keys=%s', contract, list(data.keys()))
                        else:
                            ev = state.events[('mexc', symbol)]
                            ev['book_parse_errors'] += 1; ev['book_raw'] = str(raw)[:1200]
                        continue

                    if channel.endswith('push.deal') or channel == 'push.deal':
                        if isinstance(data, dict) and isinstance(data.get('deals'), list):
                            rows = data['deals']
                        else:
                            rows = data if isinstance(data, list) else [data]
                        for t in rows:
                            if not isinstance(t, dict): continue
                            try:
                                if t.get('p') is None or t.get('v') is None:
                                    raise ValueError(f'unexpected deal fields: {list(t.keys())}')
                                # MEXC deal volume is in contracts; convert via official contractSize.
                                contract_size = state.contract_sizes.get(symbol)
                                if not contract_size:
                                    raise ValueError('contractSize unavailable; refusing to score MEXC trade flow')
                                qty_base = float(t['v']) * contract_size
                                # Official MEXC field T: 1 buy taker, 2 sell taker.
                                side = int(t.get('T', 0))
                                if side not in (1, 2):
                                    raise ValueError(f'unknown MEXC trade side T={t.get("T")}')
                                state.trade('mexc', symbol, t['p'], qty_base, side == 1, raw=raw)
                            except Exception as parse_error:
                                ev = state.events[('mexc', symbol)]
                                ev['trade_parse_errors'] += 1; ev['trade_raw'] = str(raw)[:1200]
                                log.warning('MEXC deal parse error for %s: %s', contract, parse_error)
                        continue

                    # Unknown messages are retained for diagnosis instead of silently discarded.
                    ev = state.events[('mexc', symbol)]
                    ev['book_raw'] = str(raw)[:1200]
                    log.info('MEXC non-market message for %s channel=%r payload=%s', contract, channel, str(raw)[:300])
        except Exception as e:
            state.set_error('mexc', symbol, e); log.warning('MEXC WS %s: %s', contract, e)
            await asyncio.sleep(3)
        finally:
            if hb:
                hb.cancel()
                await asyncio.gather(hb, return_exceptions=True)

    if not contract_task.done():
        contract_task.cancel()
        await asyncio.gather(contract_task, return_exceptions=True)
