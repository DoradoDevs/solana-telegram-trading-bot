# Architecture

This document describes the components of the Solana Telegram Trading Bot and
how data flows through them.

## High-level overview

The bot is a single long-running Python process built on
`python-telegram-bot`. Telegram delivers user interactions (commands, button
taps, pasted text) as `Update` objects; handlers in `bot.py` turn those into
trading actions executed against the Jupiter aggregator and a Solana RPC
endpoint. User state (settings, wallets, positions, orders) lives in an
in-memory store that is persisted to Redis, PostgreSQL, or SQLite.

```
                +-------------------+
   Telegram <-->|   bot.py handlers |  commands, callbacks, pasted CAs
                +---------+---------+
                          |
     +--------------------+---------------------+
     |            |            |                |
     v            v            v                v
 ui/menus     trading/*     utils/store     database/repo
 (keyboards)  (execution)   (state, cache)  (persistence)
                  |                              |
                  v                              v
        Jupiter API / Solana RPC        Redis -> Postgres -> SQLite
        DexScreener / Helius
```

## Components

### Entry point — `bot.py`
- Builds the Telegram `Application`, registers command handlers (`/start`,
  `/help`), a `CallbackQueryHandler` for inline buttons, and a `MessageHandler`
  for free-text input (primarily pasted contract addresses).
- Orchestrates trades: validates amounts, applies per-user rate limiting,
  computes fees, calls the trading layer, and collects the fee to the treasury
  wallet after a successful swap.
- Owns the fee model: a fixed basis-point fee (`FEE_BPS`), a default treasury
  (`TREASURY_WALLET`), and optional per-user routing parsed from the
  `CUSTOM_FEE_ROUTING` env var — no user IDs or wallets are hardcoded.
- Starts background tasks: snipe watchers, order monitors, wallet/ticker
  monitors, and the referral payout loop.

### Configuration — `config.py`
- Loads environment variables via `python-dotenv` into a `pydantic` `Settings`
  model. Exposes a cached `ENV` singleton. Missing required variables abort
  startup with a clear message.

### UI layer — `ui/`
- `menus.py` builds the inline keyboard layouts (main menu, wallet menu,
  settings, orders, etc.).
- `trade_menus.py` renders the buy/sell menus and holdings lists from
  `TokenInfo` / `PositionInfo` view models.

### Trading layer — `trading/`
- `jupiter.py` — the core execution engine. Fetches quotes, builds and signs
  `VersionedTransaction`s, sends them to the network, and confirms them, with
  retry logic, rate-limit handling, and fallback between the primary
  (`api.jup.ag`) and public v6 (`quote-api.jup.ag`) Jupiter endpoints. Also
  provides balance lookups, SOL transfers (used for fee/referral payouts), and
  token metadata.
- `sniper.py` — heuristic tradability check: attempts a Jupiter quote and
  treats a valid route as "tradeable".
- `pricing.py` — approximate token price in SOL (Jupiter quote) and USD market
  cap (DexScreener).
- `security.py` — token risk report: mint/freeze authority, top-holder
  concentration, honeypot detection (can it be sold?), and high-tax heuristics,
  rolled into a 0-100 risk score.
- `monitor.py` — background monitoring of wallets and tickers; uses the Helius
  enhanced-transactions API when available.
- `transaction_sync.py` — pulls transaction history for reconciliation.
- `referral_payouts.py` — a 24-hour loop that batches and pays out accrued
  referral balances from the referral wallet.

### State & persistence — `utils/store.py`, `database/repo.py`
- `utils/store.py` holds the in-memory `STORE` and the `UserSettings`,
  `SnipeJob`, `TickerSnipe`, and related dataclasses, plus (de)serialization.
- `database/repo.py` implements a tiered persistence strategy:
  1. **Redis** — fast primary cache (`redis://...`), keyed by `volt:user:<id>`.
  2. **PostgreSQL** — durable store (`user_state` table, JSONB payload).
  3. **SQLite** — zero-config local fallback (`state.db`) when neither of the
     above is configured.
  Writes fan out to Redis and the durable store; reads try Redis, then
  Postgres, then SQLite.

### Wallets & crypto — `utils/wallets.py`, `utils/crypto.py`
- `wallets.py` generates new wallets with `solders.Keypair()` (CSPRNG-backed)
  and imports existing ones from base58. Every secret is encrypted before
  storage.
- `crypto.py` wraps Fernet encryption/decryption using `ENCRYPTION_KEY`. If no
  key is configured, values pass through unencrypted (development only — set a
  key for production).

### Admin & maintenance CLIs
- `admin_recover_wallet.py` — decrypts and prints a specific user's wallet for
  recovery, reading from whichever backend is configured.
- `migrate_encrypt_wallets.py` — one-off migration that re-encrypts any
  plaintext wallet secrets with the current `ENCRYPTION_KEY`.

## Data flow: a buy

1. User pastes a contract address in Telegram.
2. `bot.py`'s message handler validates it as a Solana address and (optionally)
   runs a `security.py` risk check.
3. `ui/trade_menus.py` renders a buy menu; the user taps an amount.
4. `bot.py` validates the amount and rate limit, then calls
   `trading/jupiter.py` to quote, build, sign, send, and confirm the swap using
   the user's active (decrypted) wallet.
5. On success, the position is recorded in `utils/store.py`, a fee is
   transferred to the treasury (if configured), and state is persisted via
   `database/repo.py`.
6. The updated menu / confirmation is sent back to Telegram.

## External services

All external endpoints are public, third-party services — none point at any
private infrastructure:

- **Jupiter** (`api.jup.ag`, `quote-api.jup.ag`) — swap quotes and routes.
- **Solana RPC** (your `HELIUS_RPC_URL`, or any provider) — transactions and
  account data.
- **Helius** (`api.helius.xyz`) — enhanced transaction history.
- **DexScreener** (`api.dexscreener.com`) — market-cap data.

You supply your own keys for these via `.env`.
