"""Observer configuration. Execution is hard-locked to paper mode."""
import os
from dataclasses import dataclass
from dotenv import load_dotenv
load_dotenv()

@dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = int(os.getenv("PORT", "5000"))
    webhook_secret: str = os.getenv("OBSERVER_WEBHOOK_SECRET", "")
    mode: str = "paper"  # hard lock: never read live mode from environment
    score_threshold: float = float(os.getenv("OBSERVER_SCORE_THRESHOLD", "75"))
    signal_window_seconds: int = int(os.getenv("OBSERVER_SIGNAL_WINDOW_SECONDS", "600"))
    candle_seconds: int = int(os.getenv("OBSERVER_CANDLE_SECONDS", "180"))
    max_candles: int = int(os.getenv("OBSERVER_MAX_CANDLES", "3"))
    max_spread_bps: float = float(os.getenv("OBSERVER_MAX_SPREAD_BPS", "20"))
    min_depth_usdt: float = float(os.getenv("OBSERVER_MIN_DEPTH_USDT", "10000"))
    min_buy_ratio: float = float(os.getenv("OBSERVER_MIN_BUY_RATIO", "0.52"))
    stale_after_seconds: float = float(os.getenv("OBSERVER_STALE_AFTER_SECONDS", "3"))
    evaluation_interval_seconds: float = float(os.getenv("OBSERVER_EVALUATION_INTERVAL_SECONDS", "1"))
    binance_ws: str = os.getenv("BINANCE_WS", "wss://fstream.binance.com/stream")
    mexc_ws: str = os.getenv("MEXC_WS", "wss://contract.mexc.com/edge")
    mexc_api_key: str = os.getenv("MEXC_API_KEY", "")
    mexc_api_secret: str = os.getenv("MEXC_API_SECRET", "")
    telegram_token: str = os.getenv("TG_BOT_TOKEN", "")
    telegram_chat_id: str = os.getenv("TG_CHAT_ID", "")

settings = Settings()
