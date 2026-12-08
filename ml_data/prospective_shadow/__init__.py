"""Stage A data-only prospective shadow pipeline (isolated under V3.8 / V3.9).

Strict architectural boundaries:
- LIVE_INGESTION_ENABLED defaults to False (no auto-connect to live IEX).
- Zero H5 structural candidates, synthetic stops, HQ-07 H2 logic, labels, ML, or broker orders.
- Zero writes to sealed historical holdout shards or Role-2 assets.
"""
from __future__ import annotations

LIVE_INGESTION_ENABLED: bool = False

FEED_IEX = "iex"
FEED_TEST = "test"
FEED_SIP = "sip"

IEX_WS_URL = "wss://stream.data.alpaca.markets/v2/iex"
TEST_WS_URL = "wss://stream.data.alpaca.markets/v2/test"
DATA_REST_HOST = "data.alpaca.markets"
STREAM_WS_HOST = "stream.data.alpaca.markets"
FORBIDDEN_TRADING_HOSTS = (
    "api.alpaca.markets",
    "paper-api.alpaca.markets",
    "broker-api.alpaca.markets",
)

FAKEPACA_SYMBOL = "FAKEPACA"
WEBSOCKET_SYMBOL_CAP = 30
MAX_PILOT_SYMBOLS = 24
RESERVED_SLOTS = WEBSOCKET_SYMBOL_CAP - MAX_PILOT_SYMBOLS

ALLOWED_PILOT_XNAS = (
    "AAPL", "ADBE", "AMD", "AMGN", "AMZN", "AVGO", "COST",
    "CSCO", "GOOGL", "INTC", "MSFT", "NFLX", "NVDA", "TSLA",
)
ALLOWED_PILOT_XNYS = (
    "CRM", "CVX", "DIS", "GS", "HD", "JPM", "LLY", "MA", "UNH", "XOM",
)
ALLOWED_PILOT_SYMBOLS = ALLOWED_PILOT_XNAS + ALLOWED_PILOT_XNYS

PILOT_SYMBOL_EXCHANGES = {
    **{sym: "XNAS" for sym in ALLOWED_PILOT_XNAS},
    **{sym: "XNYS" for sym in ALLOWED_PILOT_XNYS},
}

SCHEMA_VERSION = "shadow-5m-v1.0.0"

__all__ = [
    "ALLOWED_PILOT_SYMBOLS",
    "ALLOWED_PILOT_XNAS",
    "ALLOWED_PILOT_XNYS",
    "DATA_REST_HOST",
    "FAKEPACA_SYMBOL",
    "FEED_IEX",
    "FEED_SIP",
    "FEED_TEST",
    "FORBIDDEN_TRADING_HOSTS",
    "IEX_WS_URL",
    "LIVE_INGESTION_ENABLED",
    "MAX_PILOT_SYMBOLS",
    "PILOT_SYMBOL_EXCHANGES",
    "RESERVED_SLOTS",
    "SCHEMA_VERSION",
    "STREAM_WS_HOST",
    "TEST_WS_URL",
    "WEBSOCKET_SYMBOL_CAP",
]
