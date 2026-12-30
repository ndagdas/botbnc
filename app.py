#!/usr/bin/env python3
# ============================================================
#  BOT.PY  —  Çift Borsa: Binance Futures + MEXC Futures
#             Long + Short Bot (TradingView webhook)
#  Platform   : Heroku
#  TP Sistemi : 25% / 30% / 25% / 20% trail
#  Mod        : Hedge Mode VE One-Way Mode otomatik algılanır
#
#  BORSA SEÇİMİ (öncelik sırasıyla):
#    1) Webhook JSON'unda  "exchange": "mexc" | "binance"
#    2) Ortam değişkeni    EXCHANGE=mexc | binance
#    3) Varsayılan         binance
#
#  Tasarım (iki borsada da aynı):
#    - Borsada HİÇBİR bekleyen (resting) emir tutulmaz; açma ve
#      kapama sadece TradingView webhook sinyaliyle MARKET emridir.
#    - K/Z, borsanın kendi işlem kayıtlarından okunur.
#    - Sembol, herhangi bir emir çağrısından ÖNCE doğrulanır.
#
#  MEXC notları:
#    - Testnet YOK. MEXC'te her emir gerçek paradır.
#    - Miktar "kontrat" cinsindendir (vol); coin = vol × contractSize.
#      Bot bunu otomatik çevirir.
#    - Sembol formatı BTC_USDT (webhook'taki BTCUSDT / BTCUSDT.P
#      otomatik dönüştürülür).
#
#  Opsiyonel ortam değişkenleri:
#    EXCHANGE, WEBHOOK_SECRET, MEXC_OPEN_TYPE (1=isolated, 2=cross;
#    varsayılan 1), MEXC_PROXY_URL (sabit IP'li proxy),
#    MEXC_BASE_URL (varsayılan https://api.mexc.com),
#    MAX_NOTIONAL_USDT (tek emir için notional üst sınırı; 0=kapalı),
#    BINANCE_API_KEY/BINANCE_API_SECRET, MEXC_API_KEY/MEXC_API_SECRET
#    (webhook'ta anahtar yoksa kullanılır)
# ============================================================

import hashlib
import hmac
import json
import logging
import math
import os
import random
import re
import time
from decimal import Decimal

import requests
from flask import Flask, request, jsonify

try:
    from binance.um_futures import UMFutures
    from binance.error import ClientError
except ImportError:  # Sadece MEXC kullanılıyorsa binance paketi şart değil
    UMFutures = None

    class ClientError(Exception):
        pass

# ── Logging ─────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()]
)
log = logging.getLogger(__name__)

PORT = int(os.environ.get("PORT", 5000))

# ── Lot Dağılımı ─────────────────────────────────────────────
TP1_RATIO = 0.50
TP2_RATIO = round(25/50, 6) # 0.5
TP3_RATIO = round(15/25, 6) # 0.6

CACHE_TTL = 300

# ── MEXC ayarları ────────────────────────────────────────────
MEXC_BASE      = os.environ.get("MEXC_BASE_URL", "https://api.mexc.com").rstrip("/")
MEXC_OPEN_TYPE = int(os.environ.get("MEXC_OPEN_TYPE", "1") or 1)   # 1 isolated, 2 cross
MEXC_PROXY     = os.environ.get("MEXC_PROXY_URL", "").strip()


class ExchangeError(Exception):
    """Borsa API'sinden dönen hata (özellikle MEXC)."""
    def __init__(self, code, message=""):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


# ════════════════════════════════════════════════════════════
#  ORTAK YARDIMCILAR
# ════════════════════════════════════════════════════════════
def tg(token: str, chat: str, msg: str):
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": msg, "parse_mode": "HTML"},
            timeout=10
        )
    except Exception as e:
        log.error(f"Telegram: {e}")

def clean_symbol(raw: str) -> str:
    s = raw.upper().strip()
    if ":" in s:                      # "BINANCE:BTCUSDT.P" → "BTCUSDT.P"
        s = s.split(":")[-1]
    return s[:-2] if s.endswith(".P") else s

def fval(data: dict, *keys, default=0.0) -> float:
    for k in keys:
        v = data.get(k)
        if v is not None and v != "":
            try:
                return float(v)
            except (ValueError, TypeError):
                pass
    return float(default)

def sval(data: dict, *keys, default="") -> str:
    for k in keys:
        v = data.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return str(default)

def parse_signal(data: dict) -> tuple[str, str]:
    action_raw = str(data.get("action", "")).strip().lower()
    side_raw   = str(data.get("side",   "")).strip().lower()

    if side_raw.startswith("short") or action_raw in ("sell", "short"):
        direction = "SHORT"
    else:
        direction = "LONG"

    action_map = {
        "buy"        : "open",
        "sell"       : "open",
        "short"      : "open",
        "tp1"        : "tp1",
        "short_tp1"  : "tp1",
        "tp2"        : "tp2",
        "short_tp2"  : "tp2",
        "tp3"        : "tp3",
        "short_tp3"  : "tp3",
        "stop"       : "stop",
        "short_stop" : "stop",
        "trail_exit" : "stop",
        "trail_update": "trail",
        "take_profit1": "tp1",
        "take_profit2": "tp2",
        "take_profit3": "tp3",
        "close"      : "stop",
    }

    action = action_map.get(side_raw) or action_map.get(action_raw, "")

    log.info(f"parse_signal: action_raw={action_raw} side_raw={side_raw} "
             f"→ action={action} direction={direction}")
    return action, direction

def floor_qty(val: float, precision: int) -> float:
    f = 10 ** precision
    return math.floor(val * f) / f

def fq(val: float, info: dict) -> float:
    """
    Miktarı sembolün adımına göre aşağı yuvarlar. Binance'te info'da
    'step' yoktur → eski davranış (precision'a göre floor). MEXC'te
    'step' = volUnit (kontrat adımı).
    """
    step = info.get("step")
    if step:
        n = math.floor(val / step + 1e-9)
        return round(n * step, 8)
    return floor_qty(val, info["qty"])

def safe_qty(val: float, info: dict) -> float:
    v = fq(val, info)
    if info["max_qty"] and v > info["max_qty"]:
        v = fq(info["max_qty"], info)
    if info["min_qty"] and v < info["min_qty"]:
        return 0.0
    return v

def calc_pnl_usdt(entry_price: float, exit_price: float,
                  qty_coin: float, direction: str) -> float:
    """
    YEDEK/TAHMİNİ hesap — SADECE borsanın gerçek kayıtları okunamazsa
    son çare olarak kullanılır. qty_coin = COIN miktarı (kontrat değil).
    Komisyon/fonlama dahil DEĞİLDİR.
    """
    if entry_price <= 0 or exit_price <= 0 or qty_coin <= 0:
        return 0.0
    diff = (exit_price - entry_price) if direction == "LONG" else (entry_price - exit_price)
    return diff * qty_coin

def fmt_pnl(pnl: float) -> str:
    sign = "🟢+" if pnl >= 0 else "🔴"
    return f"{sign}{round(pnl, 2)} USDT"

def fmt_num(x) -> str:
    """Üstel gösterim (1e-05) olmadan düz ondalık yazı."""
    s = format(Decimal(str(x)), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"

class RawNum(str):
    """JSON'a tırnaksız sayı olarak yazılacak değer."""

def json_body(d: dict) -> str:
    parts = []
    for k, v in d.items():
        if v is None:
            continue
        if isinstance(v, RawNum):
            parts.append(f"{json.dumps(k)}:{v}")
        else:
            parts.append(f"{json.dumps(k)}:{json.dumps(v)}")
    return "{" + ",".join(parts) + "}"


# ════════════════════════════════════════════════════════════
#  BINANCE ADAPTÖRÜ  (mevcut davranış birebir korunur)
# ════════════════════════════════════════════════════════════
_hedge_cache: dict = {}
_exchange_cache: dict = {}

_BINANCE_ERRORS = {
    "-1121": "Sembol Binance Futures'ta yok (spot'ta olabilir, ya da "
             "yanlış formatlanmış).\n",
    "-2027": "Bu kaldıraçta izin verilen maksimum pozisyon büyüklüğü "
             "aşıldı (bracket limiti). Kaldıracı düşürmeyi veya işlem "
             "miktarını küçültmeyi düşün.\n",
    "-4005": "Miktar, sembolün market emirleri için izin verdiği "
             "maksimumu aşıyor (MARKET_LOT_SIZE).\n",
    "-4164": "Notional, sembolün minimum emir büyüklüğünün altında "
             "kaldı.\n",
    "-2019": "Marjin yetersiz — bakiye bu pozisyonu karşılamıyor.\n",
}

def get_client(api_key: str, api_secret: str, testnet: bool):
    if UMFutures is None:
        raise RuntimeError("binance-futures-connector paketi kurulu değil")
    if testnet:
        return UMFutures(
            key=api_key, secret=api_secret,
            base_url="https://testnet.binancefuture.com"
        )
    return UMFutures(key=api_key, secret=api_secret)


class BinanceAdapter:
    name = "Binance"

    def __init__(self, api_key: str, api_secret: str, testnet: bool):
        self.api_key = api_key
        self.client = get_client(api_key, api_secret, testnet)

    # ── mod / bakiye ─────────────────────────────────────────
    def hedge_mode(self) -> bool:
        key = f"binance:{self.api_key}"
        if key in _hedge_cache:
            return _hedge_cache[key]
        try:
            result = self.client.get_position_mode()
            hedge = result.get("dualSidePosition", False)
            _hedge_cache[key] = hedge
            log.info(f"Pozisyon modu: {'HEDGE' if hedge else 'ONE-WAY'} (api_key: ...{self.api_key[-6:]})")
            return hedge
        except Exception as e:
            log.warning(f"Pozisyon modu sorgulanamadı, ONE-WAY varsayıldı: {e}")
            _hedge_cache[key] = False
            return False

    def usdt_balance(self) -> float:
        try:
            for b in self.client.balance():
                if b.get("asset") == "USDT":
                    return float(b.get("balance", 0))
        except Exception as e:
            log.warning(f"Bakiye sorgulanamadı: {e}")
        return 0.0

    # ── sembol ───────────────────────────────────────────────
    def normalize_symbol(self, symbol: str) -> str:
        return symbol

    def _exchange_info(self, force_refresh: bool = False) -> dict:
        now = time.time()
        cached = _exchange_cache.get(self.api_key)
        if not force_refresh and cached and (now - cached["ts"]) < CACHE_TTL:
            log.info(f"Exchange cache hit ({int(now - cached['ts'])}s)")
            return cached["data"]
        log.info("Exchange info çekiliyor...")
        data = self.client.exchange_info()
        _exchange_cache[self.api_key] = {"data": data, "ts": now}
        return data

    def _find_raw(self, symbol: str):
        for refresh in (False, True):
            info = self._exchange_info(force_refresh=refresh)
            for s in info["symbols"]:
                if s["symbol"] == symbol:
                    return s
        return None

    @staticmethod
    def _parse_symbol_info(s: dict) -> dict:
        """
        Bu bot SADECE market-tipi emir kullanır; Binance'te bunlar
        MARKET_LOT_SIZE filtresine tabidir. LOT_SIZE ile MARKET_LOT_SIZE
        arasında daha kısıtlayıcı olan kullanılır.
        """
        lot_max = lot_min = None
        mkt_max = mkt_min = None
        for f in s.get("filters", []):
            if f["filterType"] == "LOT_SIZE":
                lot_max = float(f["maxQty"])
                lot_min = float(f["minQty"])
            elif f["filterType"] == "MARKET_LOT_SIZE":
                mkt_max = float(f["maxQty"])
                mkt_min = float(f["minQty"])
        cmax = [v for v in (lot_max, mkt_max) if v is not None]
        cmin = [v for v in (lot_min, mkt_min) if v is not None]
        return {
            "qty"    : s["quantityPrecision"],
            "prc"    : s["pricePrecision"],
            "max_qty": min(cmax) if cmax else None,
            "min_qty": max(cmin) if cmin else None,
            "status" : s.get("status", "UNKNOWN"),
            "unit"   : 1.0,            # 1 miktar birimi = 1 coin
        }

    def symbol_check(self, symbol: str) -> tuple:
        """(ok, reason, detail) — reason ∈ ok/not_found/not_trading/error"""
        try:
            raw = self._find_raw(symbol)
            if raw is None:
                return False, "not_found", ""
            status = raw.get("status", "UNKNOWN")
            if status != "TRADING":
                return False, "not_trading", status
            return True, "ok", status
        except Exception as e:
            log.warning(f"Sembol doğrulama beklenmeyen hata [{symbol}]: {e}")
            return False, "error", str(e)

    def symbol_info(self, symbol: str) -> dict:
        raw = self._find_raw(symbol)
        if raw is None:
            raise ValueError(f"Sembol bulunamadı: {symbol}")
        parsed = self._parse_symbol_info(raw)
        if parsed["status"] != "TRADING":
            raise RuntimeError(
                f"Sembol '{symbol}' Binance Futures'ta kayıtlı ama şu an "
                f"işlem için kapalı (status: {parsed['status']})"
            )
        return parsed

    def suggestions(self, symbol: str, limit: int = 5) -> list:
        """Sadece TEŞHİS — otomatik sembol değişimi YAPILMAZ."""
        try:
            info = self._exchange_info()
            base = symbol.replace("USDT", "").replace("BUSD", "")
            core = re.sub(r'^[0-9]+', '', base)
            if not core:
                return []
            return [s["symbol"] for s in info["symbols"]
                    if core in s["symbol"] and s["symbol"] != symbol][:limit]
        except Exception as e:
            log.warning(f"Sembol önerisi aranamadı [{symbol}]: {e}")
            return []

    def price(self, symbol: str) -> float:
        return float(self.client.mark_price(symbol=symbol)["markPrice"])

    # ── kaldıraç / limit ─────────────────────────────────────
    def max_leverage(self, symbol: str) -> int:
        try:
            brackets = self.client.leverage_brackets(symbol=symbol)
            if isinstance(brackets, dict):
                brackets = [brackets]
            max_lev = 0
            for item in brackets:
                for b in item.get("brackets", []):
                    max_lev = max(max_lev, int(b.get("initialLeverage", 0)))
            return max_lev
        except Exception as e:
            log.warning(f"Max kaldıraç sorgulanamadı [{symbol}]: {e}")
            return 0

    @staticmethod
    def _is_fatal(e) -> bool:
        """Kaldıraçla ilgisi olmayan (ban/yetki/imza) hatalarda kademeli deneme YAPILMAZ."""
        if getattr(e, "status_code", 0) in (418, 429):
            return True
        s = str(e)
        return any(c in s for c in ("-1003", "-1021", "-1022", "-2014", "-2015"))

    def _current_leverage(self, symbol: str) -> int:
        """Hesapta bu sembol için şu an ayarlı kaldıraç (okunamazsa 0)."""
        try:
            for p in self.client.get_position_risk(symbol=symbol):
                lv = int(float(p.get("leverage", 0) or 0))
                if lv > 0:
                    return lv
        except Exception as e:
            log.warning(f"Mevcut kaldıraç okunamadı [{symbol}]: {e}")
        return 0

    def set_leverage(self, symbol: str, leverage: int, direction: str) -> int:
        """
        İstenen kaldıracı ÖNCE sembolün desteklediği maksimuma sıkıştırır,
        sonra hesaba UYGULAR. Reddedilirse kademeli olarak düşürüp
        kabul edileni bulur. Hiçbiri kabul
        edilmezse hesapta zaten ayarlı kaldıracı kullanır. Gerçekten
        uygulanan kaldıracı döndürür — sinyal ASLA kaldıraç yüzünden atlanmaz.
        (Basamaklar: hedeften küçük 125,100,75,50,40,30,25,20,15,10,5,3,2,1.)
        """
        max_lev = self.max_leverage(symbol)
        target = int(leverage)
        if max_lev > 0 and target > max_lev:
            log.warning(f"{symbol}: x{target} > sembol maksimumu x{max_lev}, x{max_lev} kullanılacak")
            target = max_lev
        target = max(target, 1)
        # İlk deneme hedef kaldıraç; reddedilirse bilinen basamaklardan aşağı iner.
        ladder = (125, 100, 75, 50, 40, 30, 25, 20, 15, 10, 5, 3, 2, 1)
        cands = [target] + [x for x in ladder if x < target][:7]
        for lev in cands:
            try:
                self.client.change_leverage(symbol=symbol, leverage=lev)
                if lev != int(leverage):
                    log.warning(f"{symbol}: x{leverage} yerine x{lev} uygulandı")
                return lev
            except ClientError as e:
                if self._is_fatal(e):
                    raise
                log.warning(f"{symbol}: x{lev} kaldıraç reddedildi ({str(e)[:90]}), bir alt kademe denenecek")
        cur = self._current_leverage(symbol)
        if cur > 0:
            log.warning(f"{symbol}: hiçbir kaldıraç uygulanamadı, hesaptaki mevcut x{cur} kullanılacak")
            return cur
        log.warning(f"{symbol}: kaldıraç uygulanamadı ve okunamadı, güvenli taraf x{cands[-1]} varsayıldı")
        return cands[-1]

    # Binance'te emir anında kaldıraç hatası beklenmez (kaldıraç hesaba önceden uygulanır)
    def is_leverage_error(self, e) -> bool:
        return False

    def next_leverage(self, symbol: str, current: int, e) -> int:
        return 0

    def max_notional(self, symbol: str, leverage: int, direction: str,
                     price: float, info: dict) -> float:
        try:
            brackets = self.client.leverage_brackets(symbol=symbol)
            if isinstance(brackets, dict):
                brackets = [brackets]
            best_cap = 0.0
            for item in brackets:
                for b in item.get("brackets", []):
                    if b.get("initialLeverage", 0) >= leverage:
                        cap = float(b.get("notionalCap", 0))
                        if cap > best_cap:
                            best_cap = cap
            if best_cap > 0:
                safe_cap = best_cap * 0.97
                log.info(f"Bracket limiti: {symbol} x{leverage} → ham {best_cap} / "
                         f"güvenlik payıyla {safe_cap:.2f} USDT notional")
                return safe_cap
            log.warning(f"{symbol}: x{leverage} kaldıracını destekleyen bracket bulunamadı")
            return 0.0
        except Exception as e:
            log.warning(f"Bracket sorgulanamadı [{symbol}]: {e}")
            return float("inf")

    # ── pozisyon ─────────────────────────────────────────────
    def get_position(self, symbol: str, direction: str):
        for p in self.client.get_position_risk(symbol=symbol):
            pos_side = p.get("positionSide", "BOTH")
            amt = float(p.get("positionAmt", 0))
            hit = False
            if pos_side == direction and abs(amt) > 0:
                hit = True
            elif pos_side == "BOTH":
                if direction == "LONG" and amt > 0:
                    hit = True
                if direction == "SHORT" and amt < 0:
                    hit = True
            if hit:
                return {
                    "qty"        : abs(amt),
                    "notional"   : abs(float(p.get("notional", 0) or 0)),
                    "liq"        : float(p.get("liquidationPrice", 0) or 0),
                    "margin_type": p.get("marginType", ""),
                    "margin"     : abs(float(p.get("isolatedMargin", 0) or 0)),
                    "id"         : None,
                    "open_type"  : None,
                    "raw"        : p,
                }
        return None

    # ── emirler ──────────────────────────────────────────────
    def market_open(self, symbol, direction, qty, hedge, leverage, info, price):
        side = "BUY" if direction == "LONG" else "SELL"
        params = dict(symbol=symbol, side=side, type="MARKET", quantity=qty)
        if hedge:
            params["positionSide"] = direction
        result = self.client.new_order(**params)
        return result.get("orderId")

    def market_close(self, symbol, direction, qty, hedge, pos):
        side = "SELL" if direction == "LONG" else "BUY"
        params = dict(symbol=symbol, side=side, type="MARKET", quantity=qty)
        if hedge:
            params["positionSide"] = direction
        else:
            params["reduceOnly"] = "true"
        result = self.client.new_order(**params)
        return result.get("orderId")

    def realized_pnl(self, symbol: str, order_id):
        """(pnl, fee) — Binance userTrades kayıtlarından. Bulunamazsa (None, None)."""
        if not order_id:
            return None, None
        for attempt in range(2):
            try:
                trades = self.client.get_account_trades(symbol=symbol, orderId=order_id)
                if trades:
                    pnl = sum(float(t.get("realizedPnl", 0)) for t in trades)
                    log.info(f"Gerçek K/Z (Binance kayıtlarından) [{symbol} order={order_id}]: {pnl}")
                    return pnl, None
                if attempt == 0:
                    time.sleep(0.5)
            except Exception as e:
                log.warning(f"Order realized PNL okunamadı [{symbol} order={order_id}]: {e}")
                return None, None
        return None, None

    def cancel_stale_orders(self, symbol: str, direction: str, hedge: bool, types) -> int:
        """Eskiden kalmış olabilecek bekleyen emirleri temizler (defansif)."""
        cancelled = 0
        try:
            for o in self.client.get_orders(symbol=symbol):
                if o.get("status") == "NEW" and o.get("type") in types:
                    if hedge and o.get("positionSide") != direction:
                        continue
                    self.client.cancel_order(symbol=symbol, orderId=o["orderId"])
                    cancelled += 1
        except Exception as e:
            log.warning(f"Emir iptal [{symbol} {direction}]: {e}")
        return cancelled

    # ── hata yardımcıları ────────────────────────────────────
    def is_size_error(self, e) -> bool:
        s = str(e)
        return "-2027" in s or "-4005" in s

    def is_invalid_symbol_error(self, e) -> bool:
        return "-1121" in str(e)

    def diagnose(self, e) -> str:
        s = str(e)
        for code, msg in _BINANCE_ERRORS.items():
            if code in s:
                return f"💡 {msg}"
        return ""


# ════════════════════════════════════════════════════════════
#  MEXC ADAPTÖRÜ
#  Doküman: https://www.mexc.com/api-docs/futures/integration-guide
#   İmza  : HMAC-SHA256(secret, ApiKey + Request-Time + paramString)
#           GET  → parametreler alfabetik sıralı "k=v&k=v"
#           POST → gönderilen JSON gövdesinin kendisi
#   Emir  : POST /api/v1/private/order/create (4 istek / 2 sn)
#           side: 1 open long, 2 close short, 3 open short, 4 close long
#           type: 5 = market | openType: 1 isolated, 2 cross
#           positionMode: 1 hedge, 2 one-way
# ════════════════════════════════════════════════════════════
_mexc_contracts = {"ts": 0.0, "data": {}, "refresh_ts": 0.0}

_MEXC_SIZE_ERRORS = {2028, 2038, 2051, 8815, 8816, 8818, 8819}
# Emir anında "kaldıraç bu aralıkta/pozisyon için geçersiz" diyen hatalar:
# 2006 = kaldıraç izin verilen aralığın dışında, 8821 = hedef kaldıraç için
# pozisyon miktarı çok büyük (mesajda izin verilen maksimum kaldıraç yazar).
_MEXC_LEVERAGE_ERRORS = {2006, 8821}

_MEXC_ERRORS = {
    "401": "Kimlik doğrulanamadı — API key / imza / saat kontrol et.\n",
    "402": "API key süresi dolmuş (IP'ye bağlanmamış key'ler 90 gün geçerli). Yenile.\n",
    "406": "Sunucunun IP'si API key whitelist'inde değil. Heroku IP'si sabit değildir: "
           "key'deki IP kısıtlamasını kaldır (90 günde bir yenile) veya "
           "MEXC_PROXY_URL ile sabit IP'li proxy kullan.\n",
    "510": "İstek hız limiti aşıldı (rate limit).\n",
    "511": "API key bu endpoint için yetkili değil.\n",
    "602": "İmza doğrulanamadı — secret key, saat farkı veya parametreler.\n",
    "603": "Aynı istek kısa sürede tekrarlandı (duplicate).\n",
    "604": "MEXC bu özelliği şu an bakıma almış.\n",
    "701": "API key'de OKUMA izni kapalı.\n",
    "702": "API key'de YAZMA izni kapalı.\n",
    "703": "API key'de işlem bilgisi OKUMA izni kapalı.\n",
    "704": "API key'de işlem (emir) YAZMA izni kapalı — futures emir izni gerekir "
           "(KYC tamamlanmış olmalı).\n",
    "801": "MEXC Futures sistemi bakımda.\n",
    "1001": "Kontrat MEXC Futures'ta yok (sembol formatı BASE_USDT olmalı).\n",
    "1002": "Kontrat henüz aktif değil / işleme kapalı.\n",
    "1004": "Miktar geçersiz (hassasiyet/min/max).\n",
    "2005": "Bakiye / marjin yetersiz.\n",
    "2011": "Emir miktarı hatalı.\n",
    "2015": "Fiyat veya miktar hassasiyeti hatalı.\n",
    "2021": "Emir kaldıracı mevcut pozisyonun kaldıracıyla uyuşmuyor.\n",
    "2027": "Aynı yönde cross ve isolated pozisyon birlikte olamaz. "
            "MEXC_OPEN_TYPE değerini mevcut pozisyonla aynı yap.\n",
    "2028": "Tek emirde izin verilen maksimum miktar aşıldı.\n",
    "2036": "Günlük emir limitine ulaşıldı.\n",
    "2037": "Çok sık işlem — biraz bekleyip tekrar dene.\n",
    "2038": "Bu kaldıraç kademesi için pozisyon limiti doldu (risk limit). "
            "Kaldıracı düşür veya miktarı küçült.\n",
    "2043": "Emir mevcut pozisyonla uyuşmuyor (yön/margin modu).\n",
    "2051": "Tek emir için izin verilen maksimum tutar aşıldı.\n",
    "2056": "Piyasa kapama emri zaten işleniyor (volatilite), bekle.\n",
    "2057": "Tek emir için minimum tutarın altında kaldı.\n",
    "6001": "Bu hesap/sembolde işlem yasak.\n",
    "6002": "Pozisyon açma yasak — MEXC müşteri hizmetleriyle iletişime geç.\n",
    "6009": "Hesap için pozisyon açma kapalı (risk kontrolü / KYC).\n",
    "6026": "Risk kontrolü doğrulaması tamamlanana kadar pozisyon açılamaz.\n",
    "6027": "Risk kontrolü nedeniyle bu çiftte sadece kapama serbest.\n",
    "6028": "Risk incelemesi sonrası Futures pozisyonu açma yetkin kaldırılmış.\n",
    "6030": "Risk kontrolü doğrulaması tamamlanana kadar pozisyon açılamaz.\n",
    "7002": "Pozisyon modu (hedge/one-way) hesap ayarıyla uyuşmuyor.\n",
    "7003": "Emir tipi (isolated/cross) mevcut emir/pozisyonla uyuşmuyor.\n",
    "7004": "Emir kaldıracı mevcut emir/pozisyon kaldıracıyla uyuşmuyor.\n",
    "7005": "Kapatılacak pozisyon miktarı yetersiz.\n",
    "7008": "Tek emir için minimum USDT tutarının altında (bakiye/lot küçük).\n",
    "7009": "Kaldıraç oranı (pozisyon değeri / bakiye) çok yüksek.\n",
    "8815": "Hedef kaldıraçta tutulabilecek maksimum pozisyon aşıldı.\n",
    "8816": "Bu kaldıraçta tutulabilecek maksimum pozisyon aşıldı.\n",
    "8818": "Hedef kaldıraçta tutulabilecek maksimum kontrat aşıldı.\n",
    "8819": "Bu kaldıraçta tutulabilecek maksimum kontrat aşıldı.\n",
    "8820": "Risk kontrolü: hesap maksimum pozisyon limitine ulaştı.\n",
    "8821": "Pozisyon miktarı hedef kaldıraç için izin verilenden büyük.\n",
    "8823": "Bu çift delist edilecek — yeni pozisyon açılamaz.\n",
}


class MexcAdapter:
    name = "MEXC"

    def __init__(self, api_key: str, api_secret: str):
        self.api_key = api_key
        self.secret = api_secret
        self.session = requests.Session()
        if MEXC_PROXY:
            self.session.proxies.update({"http": MEXC_PROXY, "https": MEXC_PROXY})

    # ── düşük seviye istek ───────────────────────────────────
    def _sign(self, ts: str, param_str: str) -> str:
        msg = f"{self.api_key}{ts}{param_str}"
        return hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256).hexdigest()

    def _request(self, method, path, params=None, body=None, private=True, retries=1):
        """
        Başarılıysa JSON'daki 'data' alanını döndürür; hata → ExchangeError.
        - 510/501 (hız/yoğunluk): reddedilmiş demektir, 1 sn sonra 1 kez tekrar denenir.
        - Zaman aşımı: GET'lerde 1 kez tekrar; POST (emir) TEKRARLANMAZ
          (emir gerçekleşmiş olabilir → çift emir riski).
        """
        qs = ""
        if params:
            items = sorted((k, str(v)) for k, v in params.items() if v is not None)
            qs = "&".join(f"{k}={v}" for k, v in items)
        body_str = json_body(body) if method == "POST" else ""

        last_exc = None
        for attempt in range(retries + 1):
            headers = {"Content-Type": "application/json", "Language": "English"}
            if private:
                ts = str(int(time.time() * 1000))
                sign_src = body_str if method == "POST" else qs
                headers.update({
                    "ApiKey"      : self.api_key,
                    "Request-Time": ts,
                    "Signature"   : self._sign(ts, sign_src),
                })
            url = MEXC_BASE + path + (f"?{qs}" if qs else "")
            try:
                resp = self.session.request(
                    method, url,
                    data=body_str.encode() if method == "POST" else None,
                    headers=headers, timeout=10)
            except requests.RequestException as e:
                last_exc = e
                if method == "GET" and attempt < retries:
                    time.sleep(0.5)
                    continue
                raise ExchangeError(
                    "network",
                    f"{type(e).__name__}: {e}" +
                    (" — EMİR DURUMU BİLİNMİYOR" if method == "POST" else ""))
            try:
                j = resp.json()
            except ValueError:
                raise ExchangeError(resp.status_code, resp.text[:200])
            ok = isinstance(j, dict) and (j.get("success") is True or
                                          (j.get("success") is None and j.get("code") == 0))
            if ok:
                return j.get("data")
            code = j.get("code", resp.status_code) if isinstance(j, dict) else resp.status_code
            msg = j.get("message", "") if isinstance(j, dict) else str(j)[:200]
            if code in (510, 501) and attempt < retries:
                log.warning(f"MEXC {path}: {code} ({msg}), 1 sn sonra tekrar")
                time.sleep(1.0)
                continue
            raise ExchangeError(code, msg)
        raise ExchangeError("network", str(last_exc))

    # ── kontrat bilgisi (herkese açık, cache'li) ─────────────
    def _contracts(self, force: bool = False) -> dict:
        now = time.time()
        c = _mexc_contracts
        if not force and c["data"] and (now - c["ts"]) < CACHE_TTL:
            return c["data"]
        data = None
        for path in ("/api/v1/contract/detail/country", "/api/v1/contract/detail"):
            try:
                data = self._request("GET", path, private=False)
                if data:
                    break
            except Exception as e:
                log.warning(f"MEXC kontrat listesi ({path}): {e}")
        if not data:
            if c["data"]:
                log.warning("MEXC kontrat listesi alınamadı, eski cache kullanılıyor")
                return c["data"]
            raise ExchangeError("contracts", "MEXC kontrat listesi alınamadı")
        if isinstance(data, dict):
            data = [data]
        c["data"] = {x["symbol"]: x for x in data if isinstance(x, dict) and x.get("symbol")}
        c["ts"] = now
        return c["data"]

    def _lookup(self, symbol: str):
        contracts = self._contracts()
        raw = contracts.get(symbol)
        if raw is None and (time.time() - _mexc_contracts["refresh_ts"]) > 60:
            _mexc_contracts["refresh_ts"] = time.time()
            raw = self._contracts(force=True).get(symbol)
        return raw

    # ── mod / bakiye ─────────────────────────────────────────
    def hedge_mode(self) -> bool:
        key = f"mexc:{self.api_key}"
        if key in _hedge_cache:
            return _hedge_cache[key]
        try:
            mode = int(self._request("GET", "/api/v1/private/position/position_mode"))
            hedge = (mode == 1)
            _hedge_cache[key] = hedge
            log.info(f"MEXC pozisyon modu: {'HEDGE' if hedge else 'ONE-WAY'} (api_key: ...{self.api_key[-6:]})")
            return hedge
        except Exception as e:
            # MEXC varsayılanı Hedge. Yanlış tahmin olsa bile emir 7002 ile
            # reddedilir (güvenli); hata cache'lenmez.
            log.warning(f"MEXC pozisyon modu sorgulanamadı, HEDGE varsayıldı: {e}")
            return True

    def usdt_balance(self) -> float:
        try:
            for a in (self._request("GET", "/api/v1/private/account/assets") or []):
                if a.get("currency") == "USDT":
                    if a.get("equity") is not None:
                        # Binance 'balance' = cüzdan bakiyesi (gerçekleşmemiş K/Z hariç)
                        return float(a["equity"]) - float(a.get("unrealized", 0) or 0)
                    return float(a.get("cashBalance", 0) or 0)
        except Exception as e:
            log.warning(f"MEXC bakiye sorgulanamadı: {e}")
        return 0.0

    # ── sembol ───────────────────────────────────────────────
    def normalize_symbol(self, symbol: str) -> str:
        """BTCUSDT → BTC_USDT (zaten '_' içeriyorsa dokunma)."""
        if "_" in symbol:
            return symbol
        for quote in ("USDT", "USDC"):
            if symbol.endswith(quote) and len(symbol) > len(quote):
                return f"{symbol[:-len(quote)]}_{quote}"
        return symbol

    def symbol_check(self, symbol: str) -> tuple:
        try:
            c = self._lookup(symbol)
            if c is None:
                return False, "not_found", ""
            if c.get("state", 0) != 0:
                return False, "not_trading", f"state={c.get('state')}"
            if c.get("type", 1) == 2:
                return False, "not_trading", "suspended"
            if c.get("apiAllowed") is False:
                return False, "not_trading", "API trading not allowed"
            if c.get("futureType", 1) != 1:
                return False, "not_trading", "not perpetual"
            return True, "ok", "TRADING"
        except Exception as e:
            log.warning(f"MEXC sembol doğrulama hatası [{symbol}]: {e}")
            return False, "error", str(e)

    def symbol_info(self, symbol: str) -> dict:
        c = self._lookup(symbol)
        if c is None:
            raise ValueError(f"Sembol bulunamadı: {symbol}")
        ok, reason, detail = self.symbol_check(symbol)
        if not ok:
            raise RuntimeError(f"Sembol '{symbol}' MEXC Futures'ta işlem için kapalı ({detail or reason})")
        return {
            "qty"    : int(c.get("volScale", 0) or 0),
            "step"   : float(c.get("volUnit") or 1),
            "prc"    : int(c.get("priceScale", 2) or 2),
            "max_qty": float(c["maxVol"]) if c.get("maxVol") else None,
            "min_qty": float(c.get("minVol") or 0) or None,
            "status" : "TRADING",
            "unit"   : float(c.get("contractSize") or 1),   # 1 kontrat = unit coin
        }

    def suggestions(self, symbol: str, limit: int = 5) -> list:
        """Sadece TEŞHİS — otomatik sembol değişimi YAPILMAZ."""
        try:
            base = symbol.split("_")[0]
            core = re.sub(r'^[0-9]+', '', base)
            if not core:
                return []
            return [s for s in self._contracts() if core in s and s != symbol][:limit]
        except Exception as e:
            log.warning(f"MEXC sembol önerisi aranamadı [{symbol}]: {e}")
            return []

    def price(self, symbol: str) -> float:
        d = self._request("GET", f"/api/v1/contract/fair_price/{symbol}", private=False)
        return float(d["fairPrice"])

    # ── kaldıraç / limit ─────────────────────────────────────
    def max_leverage(self, symbol: str) -> int:
        c = self._lookup(symbol)
        if not c:
            return 0
        ml = int(c.get("maxLeverage") or 0)
        cl = int(c.get("countryConfigContractMaxLeverage") or 0)
        if cl > 0:
            ml = min(ml, cl) if ml > 0 else cl
        # Risk kademelerinden hiçbiri ml'den yüksek kaldıracı desteklemiyorsa
        # gerçek tavan kademelerdeki en yüksek kaldıraçtır.
        levels = c.get("riskLimitCustom") or []
        if c.get("riskLimitMode") == "CUSTOM" and levels:
            tier_max = max(int(l.get("maxLeverage", 0) or 0) for l in levels)
            if tier_max > 0:
                ml = min(ml, tier_max) if ml > 0 else tier_max
        return ml

    def set_leverage(self, symbol: str, leverage: int, direction: str) -> int:
        """
        MEXC'te kaldıraç emirle birlikte gönderilir (açarken zorunlu) —
        ayrı change_leverage çağrısı yapmıyoruz. Sadece sembolün
        izin verdiği aralığa sıkıştırıyoruz.
        """
        c = self._lookup(symbol) or {}
        eff = int(leverage)
        max_lev = self.max_leverage(symbol)
        if max_lev > 0 and eff > max_lev:
            eff = max_lev
        min_lev = int(c.get("minLeverage") or 1)
        return max(eff, min_lev)

    def max_notional(self, symbol: str, leverage: int, direction: str,
                     price: float, info: dict) -> float:
        """
        Risk limit kademelerinden (riskLimitCustom) bu kaldıracı destekleyen
        en büyük kademenin tavanı − mevcut pozisyon (aynı sembol) × %3 güvenlik.
        Long/short ayrı limitliyse (riskLongShortSwitch=1) sadece aynı yön düşülür.
        """
        try:
            c = self._lookup(symbol)
            if not c:
                return float("inf")
            unit = info["unit"]
            by_value = (c.get("riskLimitType") == "BY_VALUE")
            cap = 0.0
            levels = c.get("riskLimitCustom") or []
            if c.get("riskLimitMode") == "CUSTOM" and levels:
                ok_levels = [l for l in levels if int(l.get("maxLeverage", 0)) >= leverage]
                if not ok_levels:
                    log.warning(f"{symbol}: x{leverage} kaldıracını destekleyen risk kademesi yok")
                    return 0.0
                cap = max(float(l.get("maxVol", 0)) for l in ok_levels)
            elif float(c.get("riskBaseVol") or 0) > 0:
                cap = float(c["riskBaseVol"])      # INCREASE modu: taban kademe (muhafazakâr)
            else:
                return float("inf")
            cap_usdt = cap if by_value else cap * unit * price

            sep = int(c.get("riskLongShortSwitch") or 0) == 1
            want = 1 if direction == "LONG" else 2
            existing = 0.0
            for p in self._positions(symbol):
                if sep and int(p.get("positionType", 0)) != want:
                    continue
                existing += float(p.get("holdVol", 0) or 0) * unit * price
            safe = max(0.0, cap_usdt - existing) * 0.97
            log.info(f"MEXC risk limiti: {symbol} x{leverage} → kademe tavanı {cap_usdt:.2f} − "
                     f"mevcut {existing:.2f} → güvenlik payıyla {safe:.2f} USDT notional")
            return safe
        except Exception as e:
            log.warning(f"MEXC risk limiti hesaplanamadı [{symbol}]: {e}")
            return float("inf")

    # ── pozisyon ─────────────────────────────────────────────
    def _positions(self, symbol: str) -> list:
        data = self._request("GET", "/api/v1/private/position/open_positions",
                             params={"symbol": symbol}) or []
        return [p for p in data
                if float(p.get("holdVol", 0) or 0) > 0 and int(p.get("state", 1)) in (1, 2)]

    def get_position(self, symbol: str, direction: str):
        want = 1 if direction == "LONG" else 2
        c = self._lookup(symbol) or {}
        unit = float(c.get("contractSize") or 1)
        for p in self._positions(symbol):
            if int(p.get("positionType", 0)) != want:
                continue
            vol = float(p["holdVol"])
            avg = float(p.get("holdAvgPrice", 0) or 0)
            return {
                "qty"        : vol,                         # kontrat
                "notional"   : vol * unit * avg,
                "liq"        : float(p.get("liquidatePrice", 0) or 0),
                "margin_type": "isolated" if int(p.get("openType", 1)) == 1 else "cross",
                "margin"     : abs(float(p.get("im", 0) or 0)),
                "id"         : p.get("positionId"),
                "open_type"  : int(p.get("openType", 1)),
                "raw"        : p,
            }
        return None

    # ── emirler ──────────────────────────────────────────────
    @staticmethod
    def _oid() -> str:
        return f"b{int(time.time() * 1000)}{random.randint(100, 999)}"   # ≤ 32 karakter

    def _open_type_for(self, symbol: str) -> int:
        c = self._lookup(symbol) or {}
        supported = int(c.get("positionOpenType") or 3)      # 1 iso, 2 cross, 3 ikisi
        if supported == 3 or supported == MEXC_OPEN_TYPE:
            return MEXC_OPEN_TYPE
        log.warning(f"{symbol}: MEXC_OPEN_TYPE={MEXC_OPEN_TYPE} desteklenmiyor, {supported} kullanılacak")
        return supported

    def market_open(self, symbol, direction, qty, hedge, leverage, info, price):
        body = {
            "symbol"      : symbol,
            "price"       : RawNum(fmt_num(round(price, info["prc"]))),
            "vol"         : RawNum(fmt_num(qty)),
            "leverage"    : int(leverage),
            "side"        : 1 if direction == "LONG" else 3,
            "type"        : 5,                                # market
            "openType"    : self._open_type_for(symbol),
            "positionMode": 1 if hedge else 2,
            "externalOid" : self._oid(),
        }
        d = self._request("POST", "/api/v1/private/order/create", body=body)
        return d.get("orderId") if isinstance(d, dict) else d

    def market_close(self, symbol, direction, qty, hedge, pos):
        info = self.symbol_info(symbol)
        px = self.price(symbol)
        body = {
            "symbol"      : symbol,
            "price"       : RawNum(fmt_num(round(px, info["prc"]))),
            "vol"         : RawNum(fmt_num(qty)),
            "side"        : 4 if direction == "LONG" else 2,   # close long / close short
            "type"        : 5,
            "openType"    : (pos or {}).get("open_type") or self._open_type_for(symbol),
            "positionMode": 1 if hedge else 2,
            "externalOid" : self._oid(),
        }
        if pos and pos.get("id"):
            body["positionId"] = int(pos["id"])
        if not hedge:
            body["reduceOnly"] = True
        d = self._request("POST", "/api/v1/private/order/create", body=body)
        return d.get("orderId") if isinstance(d, dict) else d

    def realized_pnl(self, symbol: str, order_id):
        """(pnl, fee) — MEXC deal_details kayıtlarından ('profit' alanı toplamı)."""
        if not order_id:
            return None, None
        for attempt in range(2):
            try:
                deals = self._request("GET", f"/api/v1/private/order/deal_details/{order_id}")
                if deals:
                    pnl = sum(float(t.get("profit", 0) or 0) for t in deals)
                    fee = sum(float(t.get("fee", 0) or 0) for t in deals)
                    log.info(f"Gerçek K/Z (MEXC kayıtlarından) [{symbol} order={order_id}]: pnl={pnl} fee={fee}")
                    return pnl, fee
                if attempt == 0:
                    time.sleep(0.5)
            except Exception as e:
                log.warning(f"MEXC order K/Z okunamadı [{symbol} order={order_id}]: {e}")
                return None, None
        return None, None

    def cancel_stale_orders(self, symbol: str, direction: str, hedge: bool, types) -> int:
        # MEXC entegrasyonu hiç bekleyen emir koymaz → temizlenecek eski emir yok.
        return 0

    # ── hata yardımcıları ────────────────────────────────────
    def is_size_error(self, e) -> bool:
        try:
            return int(getattr(e, "code", -1)) in _MEXC_SIZE_ERRORS
        except (TypeError, ValueError):
            return False

    def is_leverage_error(self, e) -> bool:
        try:
            return int(getattr(e, "code", -1)) in _MEXC_LEVERAGE_ERRORS
        except (TypeError, ValueError):
            return False

    def next_leverage(self, symbol: str, current: int, e) -> int:
        """
        Kaldıraç nedeniyle reddedilen emir için bir sonraki (daha düşük)
        kaldıracı döndürür; düşürülecek yer kalmadıysa 0.
        Mesajda MEXC'in izin verdiği sayı varsa (2006: üst sınır ilk sayı,
        8821: izin verilen maksimum son sayı) onu kullanır; yoksa %25 düşürür.
        """
        if current <= 1:
            return 0
        nums = [int(n) for n in re.findall(r"\d+", str(getattr(e, "message", "") or ""))]
        code = getattr(e, "code", None)
        hint = 0
        if nums:
            hint = nums[0] if code == 2006 else nums[-1]
        if 1 <= hint < current:
            return hint
        return max(1, min(current - 1, int(current * 0.75)))

    def is_invalid_symbol_error(self, e) -> bool:
        return str(getattr(e, "code", "")) == "1001"

    def diagnose(self, e) -> str:
        code = str(getattr(e, "code", ""))
        if code == "network":
            return ("💡 Ağ/zaman aşımı hatası. Emir MEXC'te gerçekleşmiş OLABİLİR — "
                    "pozisyonu MEXC'ten elle kontrol et.\n")
        msg = _MEXC_ERRORS.get(code)
        return f"💡 {msg}" if msg else ""


def make_adapter(exchange: str, api_key: str, api_secret: str, testnet: bool):
    if exchange == "mexc":
        return MexcAdapter(api_key, api_secret)
    return BinanceAdapter(api_key, api_secret, testnet)


# ════════════════════════════════════════════════════════════
#  KISMİ KAPATMA / STOP TEMİZLİĞİ
# ════════════════════════════════════════════════════════════
def market_close_ratio(adapter, symbol: str, ratio: float, info: dict,
                       direction: str, hedge: bool, pos=None) -> tuple:
    """Döner: (qty_birim, order_id). Emir başarısız/atlanırsa order_id=None."""
    pos = pos or adapter.get_position(symbol, direction)
    if not pos:
        log.info(f"Kapatma atlandı: {symbol} {direction} pozisyon yok")
        return 0.0, None

    qty = safe_qty(pos["qty"] * ratio, info)
    if qty <= 0:
        log.warning(f"Kapatma qty küçük: {symbol} qty={qty}")
        return 0.0, None

    try:
        order_id = adapter.market_close(symbol, direction, qty, hedge, pos)
        log.info(f"{direction} kısmi kapat: {symbol} {qty} birim ({ratio*100:.0f}%)")
        return qty, order_id
    except Exception as e:
        log.error(f"Kısmi kapatma hatası [{symbol} {direction}]: {e}")
        return 0.0, None

def update_stop_order(adapter, symbol: str, new_stop: float, info: dict,
                      direction: str, testnet: bool = False, hedge: bool = True):
    """
    Artık YENİ bir resting STOP emri KOYMUYOR (tasarım gereği, bkz. open_position).
    Sadece ESKİDEN kalmış olabilecek bekleyen STOP_MARKET emirlerini temizler.
    """
    n = adapter.cancel_stale_orders(symbol, direction, hedge, ("STOP_MARKET",))
    if n:
        log.info(f"Eski/artık kullanılmayan {direction} STOP emri iptal edildi ({n})")


# ════════════════════════════════════════════════════════════
#  LONG / SHORT AÇ
# ════════════════════════════════════════════════════════════
def open_position(adapter, token, chat, testnet,
                  symbol, usdt, leverage, tp1, tp2, tp3, stop,
                  direction: str, hedge: bool, suggested_qty: float = 0.0):
    emoji = "🟢" if direction == "LONG" else "🔴"
    mode_label = f"{'Hedge Mode' if hedge else 'One-Way Mode'} · {adapter.name}"
    try:
        # Not: sembol burada zaten webhook() içinde önceden doğrulandı.
        if adapter.get_position(symbol, direction):
            tg(token, chat,
               f"⚠️ <b>{symbol}</b>\nAçık {direction} var, sinyal atlandı.")
            return

        # Kaldıraç: istenen kaldıraç sembolün desteklediğinden yüksekse işlem
        # ATLANMAZ — sembolün desteklediği EN YÜKSEK kaldıraçla açılır.
        # (Binance: önce maksimuma sıkıştırılıp hesaba uygulanır, reddedilirse
        # kademeli düşürülür. MEXC: kaldıraç emirle gider, sınıra sıkıştırılır;
        # emir kaldıraç yüzünden reddedilirse aşağıdaki döngüde düşürülür.)
        effective_leverage = adapter.set_leverage(symbol, leverage, direction)

        def _notify_leverage(new_lev):
            tg(token, chat,
               f"⚠️ <b>{symbol}</b>\n"
               f"x{leverage} kaldıraç bu sembolde desteklenmiyor.\n"
               f"Desteklenen en yüksek kaldıraç olan <b>x{new_lev}</b> ile "
               f"işlem AÇILIYOR (miktar bu kaldıraca göre ayarlandı).")

        if effective_leverage != leverage:
            _notify_leverage(effective_leverage)

        info  = adapter.symbol_info(symbol)
        unit  = info.get("unit", 1.0)          # 1 miktar birimi kaç coin
        price = adapter.price(symbol)

        def plan(lev):
            """Verilen kaldıraç için (qty, notional, sizing_method) hesaplar."""
            sizing = "sabit_usdt"
            if suggested_qty and suggested_qty > 0:
                q_ = fq(suggested_qty / unit, info)         # suggestedQty COIN cinsinden
                n_ = q_ * unit * price
                sizing = "atr_risk_bazli"
                log.info(f"Risk-bazlı boyutlandırma kullanıldı: "
                         f"{symbol} suggestedQty={suggested_qty} → qty={q_}")
            else:
                n_ = usdt * lev
                q_ = fq(n_ / (price * unit), info)

            max_n = adapter.max_notional(symbol, lev, direction, price, info)
            if max_n <= 0:
                raise ValueError(
                    f"Risk limiti dolu: x{lev} kaldıraçta bu sembolde açılabilecek "
                    f"pozisyon kapasitesi kalmadı (mevcut pozisyonlar limiti dolduruyor).")
            if n_ > max_n:
                old_n = n_
                n_    = max_n
                q_    = fq(n_ / (price * unit), info)
                log.warning(f"{symbol} bracket limiti aşıldı: {old_n} → {n_} USDT (x{lev} max)")
                tg(token, chat,
                   f"⚠️ <b>{symbol}</b> bracket limiti\n"
                   f"x{lev} kaldıraçta max <b>{n_:.0f} USDT</b> notional\n"
                   f"Miktar otomatik düşürüldü.")

            # Opsiyonel güvenlik tavanı (özellikle yeni borsada ilk testler için)
            hard_cap = float(os.environ.get("MAX_NOTIONAL_USDT", "0") or 0)
            if hard_cap > 0 and n_ > hard_cap:
                old_n = n_
                n_    = hard_cap
                q_    = fq(n_ / (price * unit), info)
                log.warning(f"{symbol} MAX_NOTIONAL_USDT tavanı: {old_n:.2f} → {n_:.2f}")
                tg(token, chat,
                   f"⚠️ <b>{symbol}</b> güvenlik tavanı\n"
                   f"MAX_NOTIONAL_USDT={hard_cap:g} — notional "
                   f"{old_n:.0f} → <b>{n_:.0f} USDT</b> düşürüldü.")
            return q_, n_, sizing

        def finalize(q_, n_):
            if q_ <= 0:
                raise ValueError(f"Lot sıfır — fiyat:{price} notional:{n_}")
            if info["max_qty"] and q_ > info["max_qty"]:
                q_ = fq(info["max_qty"], info)
            if info["min_qty"] and q_ < info["min_qty"]:
                raise ValueError(f"Min lot altında: {q_} < {info['min_qty']}")
            return q_

        qty, notional, sizing_method = plan(effective_leverage)
        log.info(f"{direction} | {symbol} | {adapter.name} | sizing={sizing_method} | "
                 f"x{effective_leverage} | notional={round(notional,2)} USDT | fiyat={price} | "
                 f"birim={qty} (x{unit} coin)")
        qty = finalize(qty, notional)

        # Giriş emri. İki tür ret yönetilir, sinyal sessizce kaçırılmaz:
        #  - KALDIRAÇ reddi (MEXC 2006/8821): bir alt kaldıraca inip miktarı
        #    o kaldıraca göre yeniden hesaplayıp tekrar dener.
        #  - MİKTAR reddi (limit/kademe/max miktar): miktarı ~%25 küçültüp tekrar dener.
        max_retries = 6
        last_err = None
        opened = False
        for attempt in range(max_retries):
            try:
                adapter.market_open(symbol, direction, qty, hedge,
                                    effective_leverage, info, price)
                opened = True
                break
            except Exception as e:
                if adapter.is_leverage_error(e):
                    last_err = e
                    new_lev = adapter.next_leverage(symbol, effective_leverage, e)
                    if new_lev and new_lev < effective_leverage:
                        log.warning(
                            f"{symbol} kaldıraç nedeniyle reddedildi ({str(e)[:70]}), "
                            f"x{effective_leverage} → x{new_lev}, deneme {attempt+1}/{max_retries}")
                        effective_leverage = new_lev
                        _notify_leverage(new_lev)
                        qty, notional, sizing_method = plan(effective_leverage)
                        qty = finalize(qty, notional)
                        continue
                    break
                if adapter.is_size_error(e):
                    last_err = e
                    qty = fq(qty * 0.75, info)
                    log.warning(
                        f"{symbol} giriş reddedildi ({str(e)[:60]}), "
                        f"deneme {attempt+1}/{max_retries}, yeni qty={qty}"
                    )
                    if qty <= 0 or (info["min_qty"] and qty < info["min_qty"]):
                        log.warning(f"{symbol}: küçültme min lot altına düştü, vazgeçiliyor")
                        break
                    continue
                raise

        if not opened:
            raise ValueError(
                f"Giriş emri {max_retries} denemede de reddedildi "
                f"(son hata: {last_err}). Muhtemel sebep: bracket/kaldıraç "
                f"limiti veya sembolün max emir miktarı."
            )

        notional = qty * unit * price
        log.info(f"{direction} açıldı: {symbol} {qty} birim x{effective_leverage}")

        qty_tp1       = safe_qty(qty * TP1_RATIO, info)
        qty_after_tp1 = fq(qty - qty_tp1, info)
        qty_tp2       = safe_qty(qty_after_tp1 * TP2_RATIO, info)
        qty_after_tp2 = fq(qty_after_tp1 - qty_tp2, info)
        qty_tp3       = safe_qty(qty_after_tp2 * TP3_RATIO, info)
        qty_trail     = fq(qty_after_tp2 - qty_tp3, info)

        usdt_tp1   = round(qty_tp1   * unit * price, 2)
        usdt_tp2   = round(qty_tp2   * unit * price, 2)
        usdt_tp3   = round(qty_tp3   * unit * price, 2)
        usdt_trail = round(qty_trail * unit * price, 2)

        # Kasıtlı olarak resting TP/STOP emri KOYULMUYOR — kapatmalar sadece
        # TradingView webhook sinyaliyle, o an MARKET emriyle yapılır.
        log.info(f"[{adapter.name} {'TESTNET' if testnet else 'REAL'}] TP/STOP resting emri "
                 f"koyulmuyor (tasarım gereği): {symbol} — kapatmalar sadece "
                 f"TradingView webhook sinyaliyle yapılır")

        sizing_note = ("📐 ATR/Risk bazlı" if sizing_method == "atr_risk_bazli"
                       else "💰 Sabit teminat")

        # Gerçek teminat/likidasyon bilgisi borsanın pozisyon verisinden okunur.
        # Pozisyon kaydı birkaç yüz ms gecikebilir → kısa tekrar.
        real_pos = None
        for _ in range(3):
            real_pos = adapter.get_position(symbol, direction)
            if real_pos:
                break
            time.sleep(0.4)
        margin_line = ""
        liq_line = ""
        if real_pos:
            real_notional = real_pos["notional"] or notional
            liq_price     = real_pos["liq"]
            if real_pos["margin_type"] == "isolated":
                margin_line = f"💳 Kullanılan Teminat: <b>{round(real_pos['margin'], 2)} USDT</b> (isolated, gerçek)\n"
            else:
                approx_margin = real_notional / effective_leverage if effective_leverage else 0
                margin_line = f"💳 Kullanılan Teminat: <b>≈{round(approx_margin, 2)} USDT</b> (cross, yaklaşık)\n"
            if liq_price > 0:
                liq_line = f"⚠️ Likidasyon Fiyatı: <b>{liq_price}</b>\n"

        if adapter.name == "MEXC":
            acct_label = "🟢 GERÇEK HESAP (MEXC — testnet yok)"
        else:
            acct_label = "🔴 TESTNET" if testnet else "🟢 GERÇEK HESAP"

        tg(token, chat,
           f"{emoji} <b>{symbol} {direction} AÇILDI</b> [{mode_label}]\n"
           f"━━━━━━━━━━━━━━━━━\n"
           f"{sizing_note}\n"
           f"⚡ Kaldıraç: <b>x{effective_leverage}</b>\n"
           f"📊 İşlem Büyüklüğü (notional, kaldıraçlı): <b>{round(notional, 2)} USDT</b>\n"
           f"{margin_line}"
           f"{liq_line}"
           f"💵 Giriş   : <b>{price}</b>\n"
           f"━━━━━━━━━━━━━━━━━\n"
           f"🎯 TP1 : <b>{tp1}</b>  → ~{usdt_tp1} USDT (%25)\n"
           f"🎯 TP2 : <b>{tp2}</b>  → ~{usdt_tp2} USDT (%30)\n"
           f"🎯 TP3 : <b>{tp3}</b>  → ~{usdt_tp3} USDT (%25)\n"
           f"🔄 Trail: <b>~{usdt_trail} USDT (%20)</b>\n"
           f"🛑 Stop : <b>{stop}</b>\n"
           f"{acct_label}"
        )

    except ValueError as e:
        log.error(f"open_position [{symbol} {direction}]: {e}")
        tg(token, chat,
           f"❌ <b>{symbol} {direction} açılamadı</b>\n🔍 {e}")
    except Exception as e:
        log.error(f"open_position [{symbol} {direction}]: {e}")
        tg(token, chat,
           f"❌ <b>{symbol} {direction} açılamadı</b>\n"
           f"{adapter.diagnose(e)}"
           f"🔍 {e}")

# ════════════════════════════════════════════════════════════
#  TP1 / TP2 / TP3
# ════════════════════════════════════════════════════════════
def handle_tp(adapter, token, chat, symbol, tp_num: int,
              new_stop: float, direction: str, testnet: bool,
              ratio: float, pct_label: str, hedge: bool,
              entry_price: float = 0.0, exit_price: float = 0.0):
    pos = adapter.get_position(symbol, direction)
    if not pos:
        tg(token, chat,
           f"⚠️ <b>{symbol} TP{tp_num}</b> — {direction} pozisyon bulunamadı")
        return

    info = adapter.symbol_info(symbol)
    unit = info.get("unit", 1.0)
    sold, order_id = market_close_ratio(adapter, symbol, ratio, info, direction, hedge, pos)

    if order_id is None:
        tg(token, chat,
           f"⚠️ <b>{symbol} {direction} TP{tp_num}</b> kısmi kapatma YAPILAMADI\n"
           f"Miktar çok küçük olabilir veya emir reddedildi — logları kontrol et. "
           f"Pozisyon hâlâ açık.")
        return

    if new_stop > 0:
        update_stop_order(adapter, symbol, new_stop, info, direction, testnet, hedge)

    # K/Z: önce borsanın KENDİ kayıtlarından; okunamazsa tahmini hesap.
    real_pnl, fee = adapter.realized_pnl(symbol, order_id)
    px_for_display = exit_price if exit_price > 0 else adapter.price(symbol)
    if real_pnl is not None:
        pnl_usdt = real_pnl
    else:
        pnl_usdt = calc_pnl_usdt(entry_price, px_for_display, sold * unit, direction)
        log.warning(f"{symbol} TP{tp_num}: gerçek K/Z okunamadı, tahmini değer kullanıldı")

    usdt_sold = round(sold * unit * px_for_display, 2)
    balance   = adapter.usdt_balance()
    fee_line  = f"🧾 Komisyon: <b>{round(fee, 4)} USDT</b>\n" if fee is not None else ""

    tg(token, chat,
       f"🎯 <b>{symbol} {direction} TP{tp_num} HİT</b>\n"
       f"━━━━━━━━━━━━━━━━━\n"
       f"✅ <b>~{usdt_sold} USDT ({pct_label})</b> kapatıldı\n"
       f"💰 Bu Kapatma K/Z: <b>{fmt_pnl(pnl_usdt)}</b>\n"
       f"{fee_line}"
       f"🔒 Stop güncellendi: <b>{new_stop}</b>\n"
       f"🏦 Güncel Kasa: <b>{round(balance, 2)} USDT</b>"
    )

# ════════════════════════════════════════════════════════════
#  STOP / TRAIL EXIT
# ════════════════════════════════════════════════════════════
def handle_stop(adapter, token, chat, symbol, direction: str, hedge: bool,
                entry_price: float = 0.0, exit_price: float = 0.0):
    pos = adapter.get_position(symbol, direction)

    if not pos:
        # Pozisyon zaten kapalı → geç/mükerrer "stop" sinyali. Yeni kapatma
        # denemesi YOK, yanıltıcı "STOP HİT, K/Z: 0" mesajı YOK; sadece
        # geride kalmış olabilecek bekleyen emirleri temizle.
        cancelled = adapter.cancel_stale_orders(
            symbol, direction, hedge, ("TAKE_PROFIT_MARKET", "STOP_MARKET"))
        log.info(f"{symbol} {direction}: pozisyon zaten kapalıydı, "
                 f"geç/mükerrer stop sinyali atlandı ({cancelled} bekleyen emir temizlendi)")
        return

    unit = 1.0
    try:
        unit = adapter.symbol_info(symbol).get("unit", 1.0)
    except Exception:
        pass

    closed_qty = pos["qty"]
    try:
        close_order_id = adapter.market_close(symbol, direction, closed_qty, hedge, pos)
        log.info(f"{direction} STOP: {symbol} {closed_qty} birim kapatıldı")
    except Exception as e:
        # Kapatma başarısızsa "kapatıldı" DİYEMEYİZ — pozisyon açık kalmış olabilir.
        log.error(f"{direction} kapama BAŞARISIZ [{symbol}]: {e}")
        tg(token, chat,
           f"🚨 <b>{symbol} {direction} STOP KAPATMA BAŞARISIZ</b>\n"
           f"Pozisyon hâlâ AÇIK olabilir — borsadan elle kontrol et!\n"
           f"{adapter.diagnose(e)}"
           f"🔍 {e}")
        return

    cancelled = adapter.cancel_stale_orders(
        symbol, direction, hedge, ("TAKE_PROFIT_MARKET", "STOP_MARKET"))

    real_pnl, fee = adapter.realized_pnl(symbol, close_order_id)
    if real_pnl is not None:
        pnl_usdt = real_pnl
    else:
        px_for_pnl = exit_price if exit_price > 0 else adapter.price(symbol)
        pnl_usdt   = calc_pnl_usdt(entry_price, px_for_pnl, closed_qty * unit, direction)
        log.warning(f"{symbol} STOP: gerçek K/Z okunamadı, tahmini değer kullanıldı")
    balance = adapter.usdt_balance()

    extra    = f"\n🔧 {cancelled} emir iptal edildi" if cancelled else ""
    fee_line = f"🧾 Komisyon: <b>{round(fee, 4)} USDT</b>\n" if fee is not None else ""
    tg(token, chat,
       f"🛑 <b>{symbol} {direction} STOP HİT</b>\n"
       f"━━━━━━━━━━━━━━━━━\n"
       f"❌ Tüm {direction} pozisyon kapatıldı{extra}\n"
       f"💰 Bu Kapatma K/Z: <b>{fmt_pnl(pnl_usdt)}</b>\n"
       f"{fee_line}"
       f"🏦 Güncel Kasa: <b>{round(balance, 2)} USDT</b>"
    )

# ════════════════════════════════════════════════════════════
#  FLASK
# ════════════════════════════════════════════════════════════
app = Flask(__name__)

def _resolve_exchange(data: dict) -> str:
    ex = sval(data, "exchange", "borsa",
              default=os.environ.get("EXCHANGE", "binance")).lower()
    return {"mexc": "mexc", "mexc_futures": "mexc",
            "binance": "binance", "binance_futures": "binance"}.get(ex, "")

@app.route("/webhook", methods=["POST"])
def webhook():
    try:
        raw_body = request.get_data(as_text=True)
        log.info(f"RAW: {raw_body[:500]}")

        data = request.get_json(force=True, silent=True)
        if not data:
            log.error(f"JSON okunamadı: {raw_body[:300]}")
            return jsonify({"error": "Geçersiz JSON"}), 400

        expected = os.environ.get("WEBHOOK_SECRET", "")
        incoming = sval(data, "webhookSecret", "webhook_secret")
        if expected and incoming != expected:
            log.warning("Geçersiz webhook secret!")
            return jsonify({"error": "Unauthorized"}), 401

        exchange = _resolve_exchange(data)
        if not exchange:
            return jsonify({"error": "Bilinmeyen exchange (binance|mexc)"}), 400

        if exchange == "mexc":
            api_key    = sval(data, "api_key", "apiKey", "mexcApiKey",
                              default=os.environ.get("MEXC_API_KEY", ""))
            api_secret = sval(data, "api_secret", "apiSecret", "mexcSecretKey",
                              default=os.environ.get("MEXC_API_SECRET", ""))
        else:
            api_key    = sval(data, "api_key", "binanceApiKey",
                              default=os.environ.get("BINANCE_API_KEY", ""))
            api_secret = sval(data, "api_secret", "binanceSecretKey",
                              default=os.environ.get("BINANCE_API_SECRET", ""))
        tg_token = sval(data, "tg_token",   "telegramBotToken")
        tg_chat  = sval(data, "tg_chat_id", "telegramChatId")
        symbol   = clean_symbol(sval(data, "symbol", "ticker"))
        testnet  = sval(data, "testnet", default="true").lower() == "true"
        if exchange == "mexc":
            if testnet and sval(data, "testnet"):
                log.warning("MEXC'te testnet yok — 'testnet' alanı yok sayıldı, işlem GERÇEK hesapta")
            testnet = False

        missing = []
        if not symbol:     missing.append("symbol/ticker")
        if not api_key:    missing.append("api_key")
        if not api_secret: missing.append("api_secret")
        if not tg_token:   missing.append("tg_token/telegramBotToken")
        if not tg_chat:    missing.append("tg_chat_id/telegramChatId")
        if missing:
            return jsonify({"error": f"Eksik: {missing}"}), 400

        action, direction = parse_signal(data)
        if not action:
            return jsonify({"error": "Bilinmeyen action/side"}), 400

        adapter = make_adapter(exchange, api_key, api_secret, testnet)
        symbol  = adapter.normalize_symbol(symbol)
        log.info(f"▶ [{adapter.name}] {direction} {action.upper()} | {symbol} | testnet={testnet}")

        # ── Sembolü, herhangi bir canlı emir çağrısından ÖNCE doğrula ──
        ok, reason, detail = adapter.symbol_check(symbol)
        if not ok:
            if reason == "not_trading":
                log.warning(f"Sembol kapalı, sinyal atlandı: {symbol} (status={detail})")
                msg = (f"⚠️ <b>{symbol}</b>\n{adapter.name} Futures'ta kayıtlı ama şu an "
                       f"işlem için KAPALI (status: <b>{detail}</b>) — askıya "
                       f"alınmış veya delist sürecinde olabilir. Sinyal atlandı, "
                       f"bu durum bot tarafında düzeltilemez.")
                tg(tg_token, tg_chat, msg)
                return jsonify({"status": "skipped", "reason": "symbol_not_trading",
                                "symbol": symbol, "exchange_status": detail}), 200
            elif reason == "not_found":
                suggestions = adapter.suggestions(symbol)
                log.warning(f"Geçersiz sembol, sinyal atlandı: {symbol} | öneriler: {suggestions}")
                if suggestions:
                    sugg_txt = ", ".join(suggestions)
                    msg = (f"⚠️ <b>{symbol}</b>\n{adapter.name} Futures'ta bu isimle yok.\n"
                           f"🔎 Yakın eşleşme(ler): <b>{sugg_txt}</b>\n"
                           f"Bunlardan biri gerçek sembol olabilir (örn. çarpanlı "
                           f"'1000X' kontrat) — ama fiyat/miktar ölçeği farklı "
                           f"olabileceğinden otomatik geçiş YAPILMADI. TradingView "
                           f"alert şablonundaki sembol kaynağını kontrol et.")
                else:
                    msg = (f"⚠️ <b>{symbol}</b>\n{adapter.name} Futures'ta bu sembol bulunamadı, "
                           f"yakın bir eşleşme de yok. Muhtemelen bu coin Futures'ta "
                           f"hiç listeli değil (sadece spot'ta olabilir).")
                tg(tg_token, tg_chat, msg)
                return jsonify({"status": "skipped", "reason": "invalid_symbol",
                                "symbol": symbol, "suggestions": suggestions}), 200
            else:
                # reason == "error": doğrulama yapılamadı — sembolün geçersiz
                # olduğunu KANITLAYAMADIK, devam ediyoruz; asıl emir kendi
                # hata mesajını üretecek.
                log.warning(f"Sembol doğrulaması yapılamadı [{symbol}]: {detail}, devam ediliyor")

        hedge = adapter.hedge_mode()

        if action == "open":
            open_position(
                adapter, tg_token, tg_chat, testnet, symbol,
                usdt          = fval(data, "usdt", "quantity"),
                leverage      = int(fval(data, "leverage", default=1)),
                tp1           = fval(data, "tp1"),
                tp2           = fval(data, "tp2"),
                tp3           = fval(data, "tp3"),
                stop          = fval(data, "stop", "sl", "exitPrice", "stopPrice"),
                direction     = direction,
                hedge         = hedge,
                suggested_qty = fval(data, "suggestedQty", default=0.0)
            )

        elif action == "tp1":
            handle_tp(adapter, tg_token, tg_chat, symbol,
                      tp_num      = 1,
                      new_stop    = fval(data, "new_stop"),
                      direction   = direction,
                      testnet     = testnet,
                      ratio       = TP1_RATIO,
                      pct_label   = "%25",
                      hedge       = hedge,
                      entry_price = fval(data, "entryPrice"),
                      exit_price  = fval(data, "tp1"))

        elif action == "tp2":
            handle_tp(adapter, tg_token, tg_chat, symbol,
                      tp_num      = 2,
                      new_stop    = fval(data, "new_stop"),
                      direction   = direction,
                      testnet     = testnet,
                      ratio       = TP2_RATIO,
                      pct_label   = "%30",
                      hedge       = hedge,
                      entry_price = fval(data, "entryPrice"),
                      exit_price  = fval(data, "tp2"))

        elif action == "tp3":
            handle_tp(adapter, tg_token, tg_chat, symbol,
                      tp_num      = 3,
                      new_stop    = fval(data, "new_stop"),
                      direction   = direction,
                      testnet     = testnet,
                      ratio       = TP3_RATIO,
                      pct_label   = "%25",
                      hedge       = hedge,
                      entry_price = fval(data, "entryPrice"),
                      exit_price  = fval(data, "tp3"))

        elif action == "stop":
            handle_stop(adapter, tg_token, tg_chat, symbol, direction, hedge,
                        entry_price = fval(data, "entryPrice"),
                        exit_price  = fval(data, "exitPrice", "stopPrice"))

        elif action == "trail":
            log.info(f"Trail bilgi: {symbol} {direction} @ {fval(data, 'new_stop')}")

        else:
            return jsonify({"error": f"Bilinmeyen action: {action}"}), 400

        return jsonify({
            "status"   : "ok",
            "exchange" : exchange,
            "action"   : action,
            "direction": direction,
            "symbol"   : symbol
        }), 200

    except Exception as e:
        err_str = str(e)
        if "-1121" in err_str or str(getattr(e, "code", "")) == "1001":
            log.warning(f"Geçersiz sembol atlandı (yedek yakalama): {err_str[:80]}")
            return jsonify({"status": "skipped", "reason": "invalid_symbol"}), 200
        log.error(f"Webhook hatası: {e}")
        return jsonify({"error": err_str}), 500

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status"          : "running",
        "mode"            : "LONG+SHORT",
        "default_exchange": os.environ.get("EXCHANGE", "binance").lower(),
        "exchanges"       : ["binance", "mexc"],
        "platform"        : "heroku"
    }), 200

# Keep the existing live-trading Flask application intact at the root.
# Mount the separate Order Book observer under /observer. Its execution layer
# is hard-locked to paper mode and uses its own OBSERVER_WEBHOOK_SECRET.
legacy_app = app
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from observer_engine.app import app as observer_app
app = DispatcherMiddleware(legacy_app, {"/observer": observer_app})

if __name__ == "__main__":
    log.info(f"Long+Short Bot başlatıldı | Port: {PORT} | "
             f"Varsayılan borsa: {os.environ.get('EXCHANGE', 'binance')}")
    legacy_app.run(host="0.0.0.0", port=PORT, debug=False)
