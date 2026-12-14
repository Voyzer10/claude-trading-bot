# Crypto Spot & Derivatives Adapters (`ml_data/crypto`)

## 1. Scope & Providers
- **Spot**: Reuses `coinbase.py` public endpoints (`https://api.exchange.coinbase.com`, `wss://ws-feed.exchange.coinbase.com`, no API key).
- **Active spot adapter**: Coinbase Exchange public market data (`api.exchange.coinbase.com`). This adapter is read-only and does not submit orders.
- **Active derivatives adapter**: CoinDCX perpetual futures (`api.coindcx.com` / `public.coindcx.com`), as configured in `ml_data/crypto/config.py` and implemented by `ml_data/adapters/crypto_derivatives.py`. CoinDCX is the current project-selected crypto derivatives provider.
- **Inactive providers**: Binance USDⓈ-M and COIN-M are deactivated in the canonical provider registry (`selected=False`) and their hosts are not in `APPROVED_CRYPTO_HOSTS`; Deribit is not selected as an active adapter. Do not call these endpoints unless the provider decision is deliberately reopened and the allowlist/config/adapters are changed together.
- **Access and licensing gate**: Provider selection is not proof of account eligibility, successful credentials, data retention rights, commercial redistribution rights or permission to display derived analytics. CoinDCX terms currently note restrictions on redistribution/display/dissemination; internal research and intended data use must be cleared before use. Public market-data access does not imply trading eligibility in restricted jurisdictions.

## 2. Instrument Identity & Units
- Spot (`BTC/USD`), linear perpetuals (`BTCUSDT`), inverse perpetuals (`BTCUSD_PERP`), and dated futures (`BTCUSDT_261225`) map to distinct Identity v3 IDs and never collide.
- Linear (`base_asset`) and inverse (`contracts_usd`) quantities are preserved separately without conflating units.
- Funding rates (`fundingRate`, `markPrice`) and open interest (`openInterest`) are never fabricated when absent.
