from typing import List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from utils.store import UserSettings
from utils.helpers import format_token_amount, format_sol_amount


def main_menu() -> InlineKeyboardMarkup:
    keyboard = [
        [
            InlineKeyboardButton("Buy", callback_data="action:buy"),
            InlineKeyboardButton("Sell", callback_data="action:sell"),
        ],
        [
            InlineKeyboardButton("Portfolio", callback_data="nav:portfolio"),
            InlineKeyboardButton("Orders", callback_data="nav:orders"),
        ],
        [
            InlineKeyboardButton("Snipe", callback_data="nav:snipe"),
            InlineKeyboardButton("Copy Trade", callback_data="nav:copy"),
        ],
        [
            InlineKeyboardButton("Stats", callback_data="nav:stats"),
            InlineKeyboardButton("Wallets", callback_data="nav:wallets"),
        ],
        [
            InlineKeyboardButton("Settings", callback_data="nav:settings"),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


def back_button() -> InlineKeyboardMarkup:
    """Simple back button for input prompts."""
    return InlineKeyboardMarkup([[InlineKeyboardButton("< Back", callback_data="nav:main")]])


def cancel_button() -> InlineKeyboardMarkup:
    """Cancel button for text input flows - clears awaiting state."""
    return InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Cancel", callback_data="cancel")]])


def snipe_menu() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton("Snipe by Contract Address", callback_data="snipe:ca")],
        [InlineKeyboardButton("Snipe by Ticker", callback_data="snipe:ticker")],
        [InlineKeyboardButton("Dev Wallet Launch", callback_data="snipe:dev_wallet")],
        [InlineKeyboardButton("Migration Snipe", callback_data="snipe:migration")],
        [
            InlineKeyboardButton("View Active", callback_data="snipe:active"),
            InlineKeyboardButton("Cancel", callback_data="snipe:cancel"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def settings_menu(settings: UserSettings) -> InlineKeyboardMarkup:
    """Main settings menu - comprehensive like Trojan bot."""
    auto_icon = "🟢" if settings.auto_buy_enabled else "🔴"
    mev_icon = "🟢" if settings.mev_protection else "🔴"
    confirm_icon = "🟢" if settings.confirm_trades else "🔴"

    # Gas fee display with checkmarks
    gas_sol = settings.priority_fee_lamports / 1_000_000_000

    # Determine which preset is selected
    fast_check = "✓ " if gas_sol == 0.001 else ""
    turbo_check = "✓ " if gas_sol == 0.003 else ""
    custom_check = "✓ " if gas_sol not in [0.001, 0.003] else ""

    keyboard = [
        # Priority Fee Presets
        [
            InlineKeyboardButton(f"{fast_check}Fast", callback_data="settings:gas:fast"),
            InlineKeyboardButton(f"{turbo_check}Turbo", callback_data="settings:gas:turbo"),
            InlineKeyboardButton(f"{custom_check}{gas_sol:.4f} SOL", callback_data="settings:gas_custom"),
        ],
        # Buy and Sell Settings
        [
            InlineKeyboardButton("Buy Settings", callback_data="settings:buy_menu"),
            InlineKeyboardButton("Sell Settings", callback_data="settings:sell_menu"),
        ],
        # MEV Protection toggle
        [
            InlineKeyboardButton(f"{mev_icon} MEV Protection", callback_data="settings:mev_toggle"),
        ],
        # Auto Buy toggle - opens submenu
        [
            InlineKeyboardButton(f"{auto_icon} Auto Buy", callback_data="settings:auto_menu"),
        ],
        # Confirm Trades toggle
        [
            InlineKeyboardButton(f"{confirm_icon} Confirm Trades", callback_data="settings:confirm_toggle"),
        ],
        # Language
        [
            InlineKeyboardButton(f"Language: {settings.language.upper()}", callback_data="settings:language"),
        ],
        # Referral Wallet
        [
            InlineKeyboardButton("Referral Wallet", callback_data="settings:referral_wallet"),
        ],
        # Back
        [InlineKeyboardButton("< Back", callback_data="nav:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def auto_buy_menu(settings: UserSettings) -> InlineKeyboardMarkup:
    """Auto-Buy submenu with toggle and amount settings."""
    auto_icon = "🟢" if settings.auto_buy_enabled else "🔴"
    keyboard = [
        [
            InlineKeyboardButton(
                f"{auto_icon} Auto-Buy: {'ON' if settings.auto_buy_enabled else 'OFF'}",
                callback_data="settings:auto_toggle"
            )
        ],
        [InlineKeyboardButton(f"Current: {settings.auto_buy_amount} SOL", callback_data="noop")],
        [
            InlineKeyboardButton("0.1 SOL", callback_data="settings:auto_amt:0.1"),
            InlineKeyboardButton("0.5 SOL", callback_data="settings:auto_amt:0.5"),
            InlineKeyboardButton("1 SOL", callback_data="settings:auto_amt:1"),
        ],
        [
            InlineKeyboardButton("2 SOL", callback_data="settings:auto_amt:2"),
            InlineKeyboardButton("5 SOL", callback_data="settings:auto_amt:5"),
            InlineKeyboardButton("Custom", callback_data="settings:auto_custom"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:settings")],
    ]
    return InlineKeyboardMarkup(keyboard)


def buy_settings_menu(settings: UserSettings) -> InlineKeyboardMarkup:
    """Buy-specific settings menu."""
    presets = settings.buy_presets
    keyboard = [
        [InlineKeyboardButton(f"Slippage: {settings.buy_slippage:.1f}%", callback_data="settings:buy_slippage")],
        [InlineKeyboardButton("--- Buy Amount Presets ---", callback_data="noop")],
        [
            InlineKeyboardButton(f"1: {presets[0]} SOL", callback_data="settings:buy_preset:0"),
            InlineKeyboardButton(f"2: {presets[1]} SOL", callback_data="settings:buy_preset:1"),
            InlineKeyboardButton(f"3: {presets[2]} SOL", callback_data="settings:buy_preset:2"),
        ],
        [
            InlineKeyboardButton("Add Preset", callback_data="settings:buy_add_preset"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:settings")],
    ]
    return InlineKeyboardMarkup(keyboard)


def sell_settings_menu(settings: UserSettings) -> InlineKeyboardMarkup:
    """Sell-specific settings menu."""
    presets = settings.sell_presets
    keyboard = [
        [InlineKeyboardButton(f"Slippage: {settings.sell_slippage:.1f}%", callback_data="settings:sell_slippage")],
        [InlineKeyboardButton("--- Sell Percent Presets ---", callback_data="noop")],
        [
            InlineKeyboardButton(f"1: {presets[0]:.0f}%", callback_data="settings:sell_preset:0"),
            InlineKeyboardButton(f"2: {presets[1]:.0f}%", callback_data="settings:sell_preset:1"),
            InlineKeyboardButton(f"3: {presets[2]:.0f}%", callback_data="settings:sell_preset:2"),
        ],
        [
            InlineKeyboardButton("Add Preset", callback_data="settings:sell_add_preset"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:settings")],
    ]
    return InlineKeyboardMarkup(keyboard)


def language_menu() -> InlineKeyboardMarkup:
    """Language selection menu."""
    keyboard = [
        [
            InlineKeyboardButton("🇺🇸 English", callback_data="settings:lang:en"),
            InlineKeyboardButton("🇪🇸 Español", callback_data="settings:lang:es"),
        ],
        [
            InlineKeyboardButton("🇨🇳 中文", callback_data="settings:lang:zh"),
            InlineKeyboardButton("🇯🇵 日本語", callback_data="settings:lang:ja"),
        ],
        [
            InlineKeyboardButton("🇰🇷 한국어", callback_data="settings:lang:ko"),
            InlineKeyboardButton("🇷🇺 Русский", callback_data="settings:lang:ru"),
        ],
        [
            InlineKeyboardButton("🇫🇷 Français", callback_data="settings:lang:fr"),
            InlineKeyboardButton("🇩🇪 Deutsch", callback_data="settings:lang:de"),
        ],
        [
            InlineKeyboardButton("🇵🇹 Português", callback_data="settings:lang:pt"),
            InlineKeyboardButton("🇹🇷 Türkçe", callback_data="settings:lang:tr"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:settings")],
    ]
    return InlineKeyboardMarkup(keyboard)


def buy_menu(ca: str, settings: UserSettings, selected_amount: Optional[float] = None) -> InlineKeyboardMarkup:
    """Buy menu for a specific token using user's custom presets."""
    presets = settings.buy_presets

    # Build preset buttons (up to 3 per row)
    preset_rows = []
    for i in range(0, len(presets), 3):
        row = []
        for j in range(i, min(i + 3, len(presets))):
            amount = presets[j]
            # Show checkmark if this amount is selected
            label = f"✓ {amount} SOL" if amount == selected_amount else f"{amount} SOL"
            row.append(InlineKeyboardButton(label, callback_data=f"buy:select:{ca}:{amount}"))
        preset_rows.append(row)

    keyboard = [
        *preset_rows,
    ]

    # If amount is selected, show the BUY button
    if selected_amount is not None:
        keyboard.append([
            InlineKeyboardButton(f"🟢 BUY {selected_amount} SOL", callback_data=f"buy:execute:{ca}:{selected_amount}")
        ])

    keyboard.extend([
        [
            InlineKeyboardButton("Custom Amount", callback_data=f"trade:buy_custom:{ca}"),
        ],
        [
            InlineKeyboardButton("Refresh", callback_data=f"buy:refresh:{ca}"),
            InlineKeyboardButton("Security", callback_data=f"security:check:{ca}"),
        ],
        [
            InlineKeyboardButton("DCA Buy", callback_data=f"trade:dca:{ca}"),
            InlineKeyboardButton("View Explorer", callback_data=f"explorer:token:{ca}"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:main")],
    ])
    return InlineKeyboardMarkup(keyboard)


def sell_menu(ca: str, settings: UserSettings, selected_percent: Optional[float] = None, token_balance: float = 0, current_value: float = 0) -> InlineKeyboardMarkup:
    """Sell menu for a specific token using user's custom presets with calculated values."""
    presets = settings.sell_presets

    # Build preset buttons (up to 2 per row to fit token amount and SOL value)
    preset_rows = []
    for i in range(0, len(presets), 2):
        row = []
        for j in range(i, min(i + 2, len(presets))):
            percent = presets[j]

            # Calculate what this percentage represents
            label = f"{percent:.0f}%"
            if token_balance > 0 and current_value > 0:
                tokens_to_sell = token_balance * (percent / 100)
                sol_to_receive = current_value * (percent / 100)

                # Format token amount
                token_str = format_token_amount(tokens_to_sell)
                label = f"{percent:.0f}% ({token_str} ≈ {format_sol_amount(sol_to_receive)} SOL)"

            # Show checkmark if this percent is selected
            if percent == selected_percent:
                label = f"✓ {label}"

            row.append(InlineKeyboardButton(label, callback_data=f"sell:select:{ca}:{percent}"))
        preset_rows.append(row)

    # Add Custom % button
    preset_rows.append([
        InlineKeyboardButton("Custom %", callback_data=f"sell:custom:{ca}")
    ])

    keyboard = [
        *preset_rows,
    ]

    # If percent is selected, show the SELL button
    if selected_percent is not None:
        keyboard.append([
            InlineKeyboardButton(f"🔴 SELL {selected_percent:.0f}%", callback_data=f"sell:execute:{ca}:{selected_percent}")
        ])

    keyboard.extend([
        [
            InlineKeyboardButton("Refresh", callback_data=f"sell:refresh:{ca}"),
            InlineKeyboardButton("View Explorer", callback_data=f"explorer:token:{ca}"),
        ],
        [
            InlineKeyboardButton("Take Profit", callback_data=f"trade:limit:{ca}"),
            InlineKeyboardButton("Stop Loss", callback_data=f"trade:stop_loss:{ca}"),
        ],
        [
            InlineKeyboardButton("Trailing Stop", callback_data=f"trade:trailing:{ca}"),
        ],
        [InlineKeyboardButton("< Back", callback_data="action:sell")],
    ])
    return InlineKeyboardMarkup(keyboard)


def positions_sell_menu(positions: list) -> InlineKeyboardMarkup:
    """Menu showing all positions with sell buttons. Handles both Position objects and dicts."""
    rows = []
    for idx, pos in enumerate(positions[:10]):
        # Handle both Position objects and dicts
        if isinstance(pos, dict):
            ca = pos["ca"]
            pnl_sol = pos.get("pnl_sol")
            count = pos.get("count", 1)
            closed = pos.get("closed", False)
        else:
            ca = pos.ca
            pnl_sol = pos.pnl_sol if not pos.closed else None
            count = 1
            closed = pos.closed

        if closed:
            continue

        short_ca = f"{ca[:6]}...{ca[-6:]}"

        # Get token balance, current value, and PnL percentage
        token_balance = pos.get("token_balance", 0) if isinstance(pos, dict) else 0
        current_value_sol = pos.get("current_value_sol", 0) if isinstance(pos, dict) else 0
        pnl_percent = pos.get("pnl_percent") if isinstance(pos, dict) else None

        # Format display text
        if token_balance > 0 and current_value_sol > 0:
            # Show balance and current SOL value
            balance_str = format_token_amount(token_balance)

            if pnl_sol is not None and pnl_percent is not None:
                pnl_sign = "+" if pnl_sol >= 0 else ""
                display_text = f"{short_ca} | {balance_str} ({format_sol_amount(current_value_sol)} SOL) {pnl_sign}{pnl_percent:.1f}%"
            else:
                display_text = f"{short_ca} | {balance_str} ({format_sol_amount(current_value_sol)} SOL)"
        else:
            # No balance - sold or loading
            if pnl_sol is not None and pnl_percent is not None:
                pnl_sign = "+" if pnl_sol >= 0 else ""
                display_text = f"{short_ca} | {pnl_sign}{pnl_percent:.1f}%"
            else:
                display_text = f"{short_ca} | --"

        rows.append([
            InlineKeyboardButton(
                display_text,
                callback_data=f"position:actions:{ca}",
            )
        ])
    if not rows:
        rows.append([InlineKeyboardButton("No open positions", callback_data="noop")])
    rows.append([InlineKeyboardButton("< Back", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def position_actions_menu(ca: str, position_data: dict = None) -> InlineKeyboardMarkup:
    """Quick actions menu for a specific position."""
    keyboard = [
        [
            InlineKeyboardButton("🟢 Buy", callback_data=f"action:buy_more:{ca}"),
            InlineKeyboardButton("🔴 Sell", callback_data=f"sell_position:{ca}"),
        ],
        [
            InlineKeyboardButton("View Explorer", callback_data=f"explorer:token:{ca}"),
        ],
        [InlineKeyboardButton("< Back", callback_data="action:sell")],
    ]
    return InlineKeyboardMarkup(keyboard)


def holdings_menu(holdings: list) -> InlineKeyboardMarkup:
    """Create menu for token holdings with sell buttons."""
    rows = []
    for idx, holding in enumerate(holdings[:10]):  # Max 10 tokens
        mint = holding["mint"]
        short_mint = f"{mint[:6]}...{mint[-6:]}"
        amount = holding["uiAmount"]
        amount_str = format_token_amount(amount)
        rows.append([
            InlineKeyboardButton(
                f"{short_mint}  |  {amount_str}",
                callback_data=f"holdings:select:{mint}",
            )
        ])
    rows.append([InlineKeyboardButton("Refresh", callback_data="nav:holdings")])
    rows.append([InlineKeyboardButton("< Back", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def holdings_sell_menu(holdings: list) -> InlineKeyboardMarkup:
    """Menu for selling ANY token holding (including externally bought tokens)."""
    rows = []
    for idx, holding in enumerate(holdings[:10]):  # Max 10 tokens
        mint = holding["mint"]
        short_mint = f"{mint[:6]}...{mint[-6:]}"
        amount = holding["uiAmount"]
        amount_str = format_token_amount(amount)
        rows.append([
            InlineKeyboardButton(
                f"{short_mint}  |  {amount_str}",
                callback_data=f"sell_position:{mint}",  # Use sell_position callback
            )
        ])
    rows.append([InlineKeyboardButton("Refresh", callback_data="action:sell")])
    rows.append([InlineKeyboardButton("< Back", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def portfolio_menu(holdings: list, positions: list) -> InlineKeyboardMarkup:
    """Combined portfolio view with holdings and open positions."""
    rows = []

    # Token holdings section
    if holdings:
        rows.append([InlineKeyboardButton("--- TOKEN HOLDINGS ---", callback_data="noop")])
        for holding in holdings[:5]:
            mint = holding["mint"]
            short_mint = f"{mint[:6]}...{mint[-6:]}"
            amount = holding["uiAmount"]
            amount_str = format_token_amount(amount)
            rows.append([
                InlineKeyboardButton(
                    f"{short_mint} | {amount_str}",
                    callback_data=f"holdings:select:{mint}",
                )
            ])

    # Open positions section (positions can be Position objects or dicts with pnl)
    if positions:
        rows.append([InlineKeyboardButton("--- OPEN POSITIONS ---", callback_data="noop")])
        for pos in positions[:10]:
            # Handle both Position objects and dicts
            if isinstance(pos, dict):
                ca = pos["ca"]
                pnl_sol = pos.get("pnl_sol")
                count = pos.get("count", 1)
            else:
                ca = pos.ca
                pnl_sol = pos.pnl_sol if not pos.closed else None
                count = 1

            short_ca = f"{ca[:6]}...{ca[-6:]}"

            if pnl_sol is not None:
                pnl_emoji = "🟢" if pnl_sol >= 0 else "🔴"
                pnl_sign = "+" if pnl_sol >= 0 else ""
                pnl_str = f"{pnl_emoji} {pnl_sign}{format_sol_amount(pnl_sol)}"
            else:
                pnl_str = "⏳ --"

            rows.append([
                InlineKeyboardButton(
                    f"{short_ca} | {pnl_str} SOL",
                    callback_data=f"sell_position:{ca}",
                )
            ])

    if not holdings and not positions:
        rows.append([InlineKeyboardButton("No holdings or positions", callback_data="noop")])

    rows.append([InlineKeyboardButton("Refresh", callback_data="nav:portfolio")])
    rows.append([InlineKeyboardButton("< Back", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def copy_trade_menu() -> InlineKeyboardMarkup:
    """Dedicated copy trading menu."""
    keyboard = [
        [InlineKeyboardButton("Copy Wallet", callback_data="copy:wallet")],
        [InlineKeyboardButton("View Active Copies", callback_data="copy:active")],
        [InlineKeyboardButton("Stop All Copies", callback_data="copy:stop_all")],
        [InlineKeyboardButton("< Back", callback_data="nav:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def trade_menu(ca: str, settings: UserSettings) -> InlineKeyboardMarkup:
    """Trade options for a specific token from holdings."""
    keyboard = [
        [
            InlineKeyboardButton("Buy", callback_data=f"action:buy_more:{ca}"),
            InlineKeyboardButton("Sell", callback_data=f"sell_position:{ca}"),
        ],
        [
            InlineKeyboardButton("Security Check", callback_data=f"security:check:{ca}"),
        ],
        [
            InlineKeyboardButton("Set Take Profit", callback_data=f"trade:limit:{ca}"),
            InlineKeyboardButton("Set Stop Loss", callback_data=f"trade:stop_loss:{ca}"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:portfolio")],
    ]
    return InlineKeyboardMarkup(keyboard)


def limit_orders_menu(settings: UserSettings) -> InlineKeyboardMarkup:
    """Menu for managing limit orders."""
    rows = []
    for idx, order in enumerate(settings.limit_orders[:10]):
        short_ca = f"{order.ca[:6]}...{order.ca[-6:]}"
        rows.append([
            InlineKeyboardButton(
                f"Cancel: {short_ca} @ {order.target_price_sol:.6f} SOL ({order.percent}%)",
                callback_data=f"limit:cancel:{idx}",
            )
        ])
    if not settings.limit_orders:
        rows.append([InlineKeyboardButton("No active orders", callback_data="noop")])
    rows.append([InlineKeyboardButton("< Back", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def active_orders_menu(settings: UserSettings) -> InlineKeyboardMarkup:
    """Menu showing all active orders (take profit, stop loss, trailing, DCA)."""
    rows = []

    # Take profit orders
    for idx, order in enumerate(settings.limit_orders[:5]):
        short_ca = f"{order.ca[:4]}...{order.ca[-4:]}"
        rows.append([
            InlineKeyboardButton(
                f"TP: {short_ca} @ {order.target_price_sol:.6f} SOL",
                callback_data=f"order:cancel_tp:{idx}",
            )
        ])

    # Stop loss orders
    for idx, order in enumerate(settings.stop_loss_orders[:5]):
        short_ca = f"{order.ca[:4]}...{order.ca[-4:]}"
        rows.append([
            InlineKeyboardButton(
                f"SL: {short_ca} @ {order.trigger_price_sol:.6f} SOL",
                callback_data=f"order:cancel_sl:{idx}",
            )
        ])

    # Trailing stops
    for idx, order in enumerate(settings.trailing_stops[:5]):
        short_ca = f"{order.ca[:4]}...{order.ca[-4:]}"
        rows.append([
            InlineKeyboardButton(
                f"TRAIL: {short_ca} -{order.trail_percent:.1f}%",
                callback_data=f"order:cancel_trail:{idx}",
            )
        ])

    # DCA orders
    for idx, order in enumerate(settings.dca_orders[:5]):
        short_ca = f"{order.ca[:4]}...{order.ca[-4:]}"
        remaining = order.num_orders - order.orders_executed
        rows.append([
            InlineKeyboardButton(
                f"DCA: {short_ca} {remaining}/{order.num_orders} buys left",
                callback_data=f"order:cancel_dca:{idx}",
            )
        ])

    if not rows:
        rows.append([InlineKeyboardButton("No active orders", callback_data="noop")])

    rows.append([InlineKeyboardButton("< Back", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def wallets_menu(settings: UserSettings) -> InlineKeyboardMarkup:
    rows = []
    for idx, w in enumerate(settings.wallets):
        prefix = "[ACTIVE]" if idx == settings.active_wallet_idx else ""
        # Show more of the address for clarity
        short_addr = f"{w.public_key[:8]}...{w.public_key[-8:]}"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{prefix} {short_addr}".strip(),
                    callback_data=f"wallets:set:{idx}",
                ),
                InlineKeyboardButton(
                    "🗑️ Delete",
                    callback_data=f"wallets:delete:{idx}",
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton("Create New", callback_data="wallets:create"),
                InlineKeyboardButton("Import", callback_data="wallets:import"),
            ],
            [
                InlineKeyboardButton("View Balance", callback_data="wallets:balance"),
                InlineKeyboardButton("Export Key", callback_data="wallets:export"),
            ],
            [
                InlineKeyboardButton("Withdraw/Send SOL", callback_data="wallets:withdraw"),
            ],
            [
                InlineKeyboardButton("🔄 Reload Wallets", callback_data="wallets:reload"),
            ],
            [InlineKeyboardButton("< Back", callback_data="nav:main")],
        ]
    )
    return InlineKeyboardMarkup(rows)
