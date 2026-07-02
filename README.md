# Solana Telegram Trading Bot

A menu-driven Telegram trading and sniper bot for Solana. Paste a contract
address to trade instantly, execute swaps through Jupiter, snipe tokens the
moment they become tradeable, and track positions and PnL — all from an inline
Telegram keyboard.

## Overview

This is a self-hosted Telegram bot that turns a chat window into a Solana
trading terminal. It detects when you paste a token contract address (CA) and
opens a buy/sell menu, routes swaps through the Jupiter aggregator over a Solana
RPC endpoint, and manages in-bot custodial wallets whose private keys are
encrypted at rest. It is aimed at developers and traders who want a private,
bring-your-own-keys trading bot they run themselves rather than a hosted
service. Persistence degrades gracefully from Redis to PostgreSQL to a local
SQLite file, so it runs with zero external infrastructure out of the box.

## Features

- **Auto-buy on CA paste** — paste any Solana contract address and a buy menu
  opens immediately.
- **Quick trade buttons** — one-click buys (e.g. 0.1 / 0.5 / 1 SOL) and sells
  (e.g. 50% / 100%).
- **Jupiter swap execution** — routes through the Jupiter aggregator with retry
  logic, endpoint fallback, and optional API-key support.
- **CA sniping** — queue a snipe for a token that is not yet tradeable; the bot
  buys automatically once a route appears.
- **Limit / DCA / stop orders** — schedule buys and sells against price targets.
- **Position & PnL tracking** — track entries, exits, token balances, and
  approximate profit/loss per position.
- **In-bot wallet management** — create or import wallets; secrets are encrypted
  at rest with a Fernet key.
- **Token security checks** — mint/freeze authority, top-holder concentration,
  honeypot and high-tax heuristics before you buy.
- **MEV protection toggle** — optional Jito priority tip.
- **Referral system** — accrue referral balances and pay them out in batches.
- **Configurable fee collection** — optional per-trade fee to a treasury wallet,
  with optional per-user routing overrides.
- **Multi-backend persistence** — Redis → PostgreSQL → SQLite fallback.
- **Safety limits** — min/max trade size and per-user rate limiting.

## Tech stack

- **Language:** Python 3.11+
- **Bot framework:** [python-telegram-bot](https://python-telegram-bot.org/) 21.x
- **Solana:** `solana` + `solders`
- **Swaps:** [Jupiter](https://station.jup.ag/) aggregator API
- **RPC / history:** any Solana JSON-RPC endpoint; enhanced transaction history
  via [Helius](https://helius.dev)
- **Market data:** DexScreener public API
- **Crypto:** `cryptography` (Fernet) for wallet-secret encryption
- **Persistence:** Redis, PostgreSQL (`psycopg`), or local SQLite
- **Config:** `python-dotenv` + `pydantic`

## Screenshots / demo

This is a Telegram bot — the UI is rendered as inline keyboards inside a chat.
Start the bot, send `/start`, and interact with the buttons.

> _Placeholder: drop screenshots of the `/start` menu, a buy menu, and a
> positions view into a `docs/screenshots/` folder and reference them here._

## Prerequisites

You must supply your own credentials and accounts:

- **Python 3.11 or newer**
- **A Telegram bot token** — create one for free via
  [@BotFather](https://t.me/BotFather).
- **A Solana RPC endpoint** — required for real trading. A free
  [Helius](https://helius.dev) key works out of the box; any standard Solana
  JSON-RPC URL is also accepted.
- **(Optional)** Redis and/or PostgreSQL for durable persistence. Without them
  the bot uses a local SQLite file.
- **(Optional)** A dedicated hot wallet + treasury wallet if you want to collect
  fees or run referral payouts.

## Setup & installation

```bash
# 1. Clone
git clone https://github.com/DoradoDevs/solana-telegram-trading-bot.git
cd solana-telegram-trading-bot

# 2. Create a virtual environment and install dependencies
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 3. Configure
cp .env.example .env
# Edit .env: set BOT_TOKEN (required) and HELIUS_RPC_URL (for trading).
# Generate an ENCRYPTION_KEY:
python -c "import secrets; print(secrets.token_urlsafe(32))"

# 4. Run
python bot.py
```

Then open Telegram, find your bot, and send `/start`.

## Configuration

All configuration is via environment variables (loaded from `.env`). Only
`BOT_TOKEN` is required to launch; `HELIUS_RPC_URL` is required for live trading.

| Name | Required? | What it does | Where to get it |
|------|-----------|--------------|-----------------|
| `BOT_TOKEN` | **Yes** | Telegram bot token used to authenticate the bot. | [@BotFather](https://t.me/BotFather) |
| `HELIUS_RPC_URL` | For trading | Solana RPC endpoint used for swaps and balances. | [helius.dev](https://helius.dev) or any Solana RPC provider |
| `HELIUS_API_KEY` | No | Helius API key for enhanced transaction history. Auto-extracted from `HELIUS_RPC_URL` if omitted. | [helius.dev](https://helius.dev) |
| `BOT_NAME` | No | Display name shown in menus, help, and logs. Defaults to `SolTrade Bot`. | You choose |
| `TREASURY_WALLET` | No | Solana address that receives the per-trade fee. Blank disables fee collection. | Your wallet |
| `CUSTOM_FEE_ROUTING` | No | Per-user fee overrides as `user_id:wallet,user_id:wallet`. | You define |
| `REBATE_WALLET` | No | Wallet that receives Jupiter referral rebates. | Your wallet |
| `REFERRAL_WALLET` | No | Public address of the referral payout wallet. | Your wallet |
| `REFERRAL_WALLET_SECRET` | No | Base58 private key of the referral payout wallet (dedicated hot wallet only). Required to run referral payouts. | Your wallet |
| `ENCRYPTION_KEY` | Recommended | Fernet-compatible key that encrypts stored wallet secrets at rest. Generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. | Self-generated |
| `TRADER_PRIVATE_KEY` | No | Optional default trader key (base58). Prefer the in-bot import flow. | Your wallet |
| `ENVIRONMENT` | No | `development` or `production`. Defaults to `development`. | You choose |
| `POSTGRES_DSN` | No | PostgreSQL DSN for durable persistence. | Your DB / provider |
| `REDIS_URL` | No | Redis URL for fast caching / persistence. | Your Redis / provider |
| `JITO_MICRO_LAMPORTS` | No | Jito MEV-protection tip in micro-lamports (0 = off). | You choose |
| `JUPITER_API_KEY` | No | Jupiter API key for higher rate limits. | [station.jup.ag](https://station.jup.ag) |

See [`.env.example`](.env.example) for the annotated reference.

## Usage

**Development**

```bash
source .venv/bin/activate
python bot.py
```

**Core flows**

- `/start` — open the main menu.
- `/help` — show help and command reference.
- Paste a Solana contract address to open a buy menu for that token.
- Use the inline buttons to buy/sell, manage wallets, set snipes, place
  limit/DCA/stop orders, and view positions/PnL.

**Production** — see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the
component overview and [deploy/systemd.service.example](deploy/systemd.service.example)
for a sample `systemd` unit. In short: set `ENVIRONMENT=production`, configure
`POSTGRES_DSN`/`REDIS_URL` for reliable persistence, set a strong
`ENCRYPTION_KEY`, and run `bot.py` under a process supervisor.

## Project structure

```
bot.py                       # Main bot: handlers, menus, trade orchestration
config.py                    # Env-var configuration (pydantic settings)
requirements.txt             # Python dependencies
admin_recover_wallet.py      # Admin CLI: decrypt & recover a user's wallet
migrate_encrypt_wallets.py   # One-off: re-encrypt plaintext wallet secrets
database/
  repo.py                    # Persistence: Redis -> Postgres -> SQLite fallback
trading/
  jupiter.py                 # Jupiter swap execution (quote, build, send, retry)
  sniper.py                  # Tradability checks
  pricing.py                 # Token price / market cap
  monitor.py                 # Wallet & ticker monitoring
  security.py                # Token risk analysis (authorities, holders, honeypot)
  referral_payouts.py        # Batched referral payout loop
  transaction_sync.py        # Transaction history sync
ui/
  menus.py                   # Inline keyboard layouts
  trade_menus.py             # Buy/sell menu rendering
utils/
  store.py                   # In-memory store + user settings dataclasses
  wallets.py                 # Wallet generation / import (encrypted at rest)
  crypto.py                  # Fernet encryption helpers
  positions.py               # Position dataclass
  helpers.py                 # CA validation, amount/format helpers
docs/
  ARCHITECTURE.md            # Components and data flow
deploy/
  systemd.service.example    # Sample systemd unit
```

## Security notes

- **Bring your own keys.** No credentials are bundled. You supply your own bot
  token, RPC key, and wallets via `.env`, which is git-ignored.
- **Wallet secrets are encrypted at rest** with a Fernet key
  (`ENCRYPTION_KEY`). If you do not set one, secrets are stored unencrypted —
  always set a strong key before handling real funds.
- **Wallet generation uses `solders.Keypair()`**, backed by a cryptographically
  secure RNG. No weak/`random`-based key material is used anywhere.
- **Use dedicated hot wallets only** — never import a personal or high-value
  wallet into a trading bot.
- **This bot can hold custodial funds.** If you offer it to others, you are
  responsible for the security and legal implications of custody. Restrict
  `.env` permissions (`chmod 600 .env`), keep the host patched, and back up your
  database.

## Disclaimer

For educational and research purposes only. Trading crypto carries significant
risk and may violate the terms of service of exchanges/launchpads. No warranty —
use at your own risk. Nothing here is financial advice.

## License

Released under the [MIT License](LICENSE).
