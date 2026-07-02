"""
Centralized trade menu builder for consistent UI across the bot.

All buy/sell menus should use these functions to ensure consistent display
of prices, balances, PnL, and formatting.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple, List

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from utils.helpers import (
    format_token_amount,
    format_sol_amount,
    format_price,
    format_pnl,
    format_ca,
    format_market_cap,
)


@dataclass
class TokenInfo:
    """Token information for display in menus."""
    ca: str
    name: Optional[str] = None
    symbol: Optional[str] = None
    price_sol: Optional[float] = None
    price_usd: Optional[float] = None
    market_cap: Optional[float] = None
    liquidity: Optional[float] = None


@dataclass
class PositionInfo:
    """Position information for display in menus."""
    ca: str
    entry_sol: float
    token_balance: float
    current_value_sol: float
    pnl_sol: Optional[float] = None
    pnl_percent: Optional[float] = None
    entry_estimated: bool = False


def build_buy_menu_text(
    token: TokenInfo,
    sol_balance: float,
    sol_price_usd: Optional[float] = None,
) -> str:
    """
    Build consistent buy menu message text.

    Args:
        token: Token information
        sol_balance: User's SOL balance
        sol_price_usd: Current SOL price in USD (for showing balance in USD)

    Returns:
        Formatted message text
    """
    lines = []

    # Header with token name
    if token.name and token.symbol:
        lines.append(f"*{token.name}* ({token.symbol})")
    elif token.symbol:
        lines.append(f"*{token.symbol}*")
    else:
        lines.append(f"*Token*")

    # Contract address
    lines.append(f"`{token.ca}`")
    lines.append("")

    # Price info
    if token.price_usd is not None:
        lines.append(f"💰 Price: {format_price(token.price_usd, in_usd=True)}")
    elif token.price_sol is not None:
        lines.append(f"💰 Price: {format_sol_amount(token.price_sol)} SOL")

    # Market data
    if token.market_cap is not None:
        lines.append(f"📊 MCap: {format_market_cap(token.market_cap)}")

    if token.liquidity is not None:
        lines.append(f"💧 Liq: {format_market_cap(token.liquidity)}")

    lines.append("")

    # User balance
    balance_usd = ""
    if sol_price_usd and sol_balance > 0:
        balance_usd = f" (~${sol_balance * sol_price_usd:.2f})"
    lines.append(f"👛 Balance: `{format_sol_amount(sol_balance)}` SOL{balance_usd}")

    return "\n".join(lines)


def build_buy_menu_keyboard(
    ca: str,
    presets: List[float],
    selected_amount: Optional[float] = None,
) -> InlineKeyboardMarkup:
    """
    Build consistent buy menu keyboard.

    Args:
        ca: Token contract address
        presets: List of SOL amount presets
        selected_amount: Currently selected amount (shows checkmark)

    Returns:
        InlineKeyboardMarkup
    """
    rows = []

    # Preset buttons (3 per row)
    for i in range(0, len(presets), 3):
        row = []
        for j in range(i, min(i + 3, len(presets))):
            amount = presets[j]
            label = f"✓ {amount} SOL" if amount == selected_amount else f"{amount} SOL"
            row.append(InlineKeyboardButton(label, callback_data=f"buy:select:{ca}:{amount}"))
        rows.append(row)

    # Buy button (only if amount selected)
    if selected_amount is not None:
        rows.append([
            InlineKeyboardButton(
                f"🟢 BUY {selected_amount} SOL",
                callback_data=f"buy:execute:{ca}:{selected_amount}"
            )
        ])

    # Additional options
    rows.extend([
        [InlineKeyboardButton("Custom Amount", callback_data=f"trade:buy_custom:{ca}")],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"buy:refresh:{ca}"),
            InlineKeyboardButton("🔒 Security", callback_data=f"security:check:{ca}"),
        ],
        [InlineKeyboardButton("< Back", callback_data="nav:main")],
    ])

    return InlineKeyboardMarkup(rows)


def build_sell_menu_text(
    token: TokenInfo,
    position: Optional[PositionInfo],
    sol_balance: float,
    sol_price_usd: Optional[float] = None,
) -> str:
    """
    Build consistent sell menu message text.

    Args:
        token: Token information
        position: User's position info (may be None for external tokens)
        sol_balance: User's SOL balance
        sol_price_usd: Current SOL price in USD

    Returns:
        Formatted message text
    """
    lines = []

    # Header
    if token.name and token.symbol:
        lines.append(f"*📤 SELL {token.name}* ({token.symbol})")
    elif token.symbol:
        lines.append(f"*📤 SELL {token.symbol}*")
    else:
        lines.append(f"*📤 SELL*")

    # Contract address
    lines.append(f"`{token.ca}`")
    lines.append("")

    # Current price
    if token.price_usd is not None:
        lines.append(f"💰 Current Price: {format_price(token.price_usd, in_usd=True)}")
    elif token.price_sol is not None:
        lines.append(f"💰 Current Price: {format_sol_amount(token.price_sol)} SOL")

    # Position info
    if position:
        # Entry price (calculated from entry_sol / tokens)
        if position.entry_sol > 0 and position.token_balance > 0:
            entry_price_per_token = position.entry_sol / position.token_balance
            lines.append(f"📈 Entry Price: {format_sol_amount(entry_price_per_token)} SOL/token")

        if position.entry_estimated:
            lines.append("_(entry price estimated)_")

        lines.append("")

        # Holdings
        lines.append(f"💼 Holdings: {format_token_amount(position.token_balance)} tokens")

        # Current value
        value_usd = ""
        if sol_price_usd and position.current_value_sol > 0:
            value_usd = f" (~${position.current_value_sol * sol_price_usd:.2f})"
        lines.append(f"💵 Value: {format_sol_amount(position.current_value_sol)} SOL{value_usd}")

        # PnL
        if position.pnl_sol is not None:
            pnl_display = format_pnl(position.pnl_sol, position.pnl_percent)
            lines.append(f"📊 PnL: {pnl_display}")
        else:
            lines.append("📊 PnL: _calculating..._")
    else:
        # External token - no position tracked
        lines.append("")
        lines.append("⚠️ _No entry data - token acquired externally_")
        lines.append("_Set entry price for PnL tracking_")

    lines.append("")

    # SOL balance
    balance_usd = ""
    if sol_price_usd and sol_balance > 0:
        balance_usd = f" (~${sol_balance * sol_price_usd:.2f})"
    lines.append(f"👛 SOL Balance: `{format_sol_amount(sol_balance)}` SOL{balance_usd}")

    return "\n".join(lines)


def build_sell_menu_keyboard(
    ca: str,
    presets: List[float],
    token_balance: float = 0,
    current_value: float = 0,
    selected_percent: Optional[float] = None,
    has_position: bool = True,
) -> InlineKeyboardMarkup:
    """
    Build consistent sell menu keyboard.

    Args:
        ca: Token contract address
        presets: List of percentage presets
        token_balance: Token balance for calculating values
        current_value: Current value in SOL
        selected_percent: Currently selected percentage
        has_position: Whether user has a tracked position

    Returns:
        InlineKeyboardMarkup
    """
    rows = []

    # Preset buttons with calculated values (2 per row for space)
    for i in range(0, len(presets), 2):
        row = []
        for j in range(i, min(i + 2, len(presets))):
            percent = presets[j]

            # Build label with value info
            if token_balance > 0 and current_value > 0:
                tokens_to_sell = token_balance * (percent / 100)
                sol_to_receive = current_value * (percent / 100)
                token_str = format_token_amount(tokens_to_sell)
                label = f"{percent:.0f}% ({token_str} ≈ {format_sol_amount(sol_to_receive)})"
            else:
                label = f"{percent:.0f}%"

            if percent == selected_percent:
                label = f"✓ {label}"

            row.append(InlineKeyboardButton(label, callback_data=f"sell:select:{ca}:{percent}"))
        rows.append(row)

    # Custom % button
    rows.append([InlineKeyboardButton("Custom %", callback_data=f"sell:custom:{ca}")])

    # Sell button (only if percent selected)
    if selected_percent is not None:
        rows.append([
            InlineKeyboardButton(
                f"🔴 SELL {selected_percent:.0f}%",
                callback_data=f"sell:execute:{ca}:{selected_percent}"
            )
        ])

    # Set entry price button for external tokens
    if not has_position:
        rows.append([
            InlineKeyboardButton("📝 Set Entry Price", callback_data=f"position:set_entry:{ca}")
        ])

    # Additional options
    rows.extend([
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"sell:refresh:{ca}"),
            InlineKeyboardButton("📊 Explorer", callback_data=f"explorer:token:{ca}"),
        ],
        [
            InlineKeyboardButton("Take Profit", callback_data=f"trade:limit:{ca}"),
            InlineKeyboardButton("Stop Loss", callback_data=f"trade:stop_loss:{ca}"),
        ],
        [InlineKeyboardButton("< Back", callback_data="action:sell")],
    ])

    return InlineKeyboardMarkup(rows)


def build_holdings_list_text(
    holdings: List[dict],
    sol_balance: float,
    total_pnl: Optional[float] = None,
    sol_price_usd: Optional[float] = None,
) -> str:
    """
    Build consistent holdings/sell list message text.

    Args:
        holdings: List of holdings with balance, value, pnl info
        sol_balance: User's SOL balance
        total_pnl: Total PnL across all positions
        sol_price_usd: SOL price in USD

    Returns:
        Formatted message text
    """
    lines = []
    lines.append(f"*Sell Tokens* ({len(holdings)} holdings)")
    lines.append("")

    # SOL balance
    balance_usd = ""
    if sol_price_usd and sol_balance > 0:
        balance_usd = f" (~${sol_balance * sol_price_usd:.2f})"
    lines.append(f"💰 SOL: `{format_sol_amount(sol_balance)}`{balance_usd}")

    # Total PnL
    if total_pnl is not None:
        pnl_display = format_pnl(total_pnl)
        lines.append(f"📊 Total PnL: {pnl_display}")

    lines.append("")

    # Holdings list
    for idx, h in enumerate(holdings, 1):
        mint = h.get("mint", h.get("ca", ""))
        balance = h.get("token_balance", h.get("uiAmount", 0))
        value = h.get("current_value_sol", 0)
        pnl_sol = h.get("pnl_sol")
        pnl_pct = h.get("pnl_percent")

        balance_str = format_token_amount(balance)
        short_ca = format_ca(mint)

        line = f"{idx}. `{short_ca}`\n"
        line += f"   Balance: {balance_str}\n"

        if value > 0:
            line += f"   Value: {format_sol_amount(value)} SOL"

        if pnl_sol is not None and pnl_pct is not None:
            emoji = "🟢" if pnl_sol >= 0 else "🔴"
            sign = "+" if pnl_sol >= 0 else ""
            line += f"\n   {emoji} PnL: {sign}{format_sol_amount(abs(pnl_sol))} SOL ({sign}{pnl_pct:.1f}%)"
        elif value > 0:
            line += "\n   _No entry data (external)_"

        lines.append(line)

    if not holdings:
        lines.append("_No token holdings found_")

    return "\n".join(lines)


async def build_buy_menu(
    ca: str,
    token: TokenInfo,
    sol_balance: float,
    buy_presets: List[float],
    selected_amount: Optional[float] = None,
    sol_price_usd: Optional[float] = None,
) -> Tuple[str, InlineKeyboardMarkup]:
    """
    Build complete buy menu (text + keyboard).

    Returns:
        Tuple of (message_text, keyboard)
    """
    text = build_buy_menu_text(token, sol_balance, sol_price_usd)
    keyboard = build_buy_menu_keyboard(ca, buy_presets, selected_amount)
    return text, keyboard


async def build_sell_menu(
    ca: str,
    token: TokenInfo,
    position: Optional[PositionInfo],
    sol_balance: float,
    sell_presets: List[float],
    selected_percent: Optional[float] = None,
    sol_price_usd: Optional[float] = None,
) -> Tuple[str, InlineKeyboardMarkup]:
    """
    Build complete sell menu (text + keyboard).

    Returns:
        Tuple of (message_text, keyboard)
    """
    token_balance = position.token_balance if position else 0
    current_value = position.current_value_sol if position else 0
    has_position = position is not None and position.entry_sol > 0

    text = build_sell_menu_text(token, position, sol_balance, sol_price_usd)
    keyboard = build_sell_menu_keyboard(
        ca, sell_presets, token_balance, current_value, selected_percent, has_position
    )
    return text, keyboard
