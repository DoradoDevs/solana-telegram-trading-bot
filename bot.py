from __future__ import annotations

import logging
import time
from typing import Optional, Dict

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from config import ENV
from trading.jupiter import (
    buy_token,
    sell_token,
    get_sol_balance,
    confirm_transaction,
    transfer_sol,
    get_all_token_balances,
    get_token_metadata,
    RateLimitError,
    UnrecoverableError,
)
from trading.sniper import is_tradeable
from trading.pricing import token_price_in_sol
from trading.monitor import WALLET_MONITOR, TICKER_MONITOR
from trading.security import analyze_token_security, quick_security_check
from trading.referral_payouts import referral_payout_loop
from ui import menus
from utils.helpers import (
    is_solana_address,
    parse_amount,
    format_token_amount,
    format_sol_amount,
    format_usd_amount,
    format_price,
    format_pnl,
    format_ca,
    format_market_cap,
)
from ui.trade_menus import (
    TokenInfo,
    PositionInfo,
    build_buy_menu_text,
    build_buy_menu_keyboard,
    build_sell_menu_text,
    build_sell_menu_keyboard,
    build_holdings_list_text,
)
from utils.store import STORE, UserSettings
from utils.wallets import generate_wallet, import_wallet_from_base58
from database import repo
from utils.positions import Position

logging.basicConfig(
    format="%(asctime)s %(name)s %(levelname)s %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Reduce noise from third-party libraries
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)

FEE_BPS = 100  # 1.0%
MIN_TRADE_SOL = 0.001  # Minimum trade size
MAX_TRADE_SOL = 100.0  # Maximum trade size for safety

# Rate limiting: track last action time per user
_rate_limits: Dict[int, float] = {}
RATE_LIMIT_SECONDS = 2  # Minimum seconds between trades


def fee_from_amount(sol_amount: float) -> float:
    return round(sol_amount * FEE_BPS / 10_000, 6)


def _parse_custom_fee_routing(raw: Optional[str]) -> Dict[int, str]:
    """Parse the CUSTOM_FEE_ROUTING env var into a {user_id: wallet} mapping.

    Format: "<telegram_user_id>:<solana_wallet>,<telegram_user_id>:<solana_wallet>"
    Returns an empty mapping when unset or malformed.
    """
    routing: Dict[int, str] = {}
    if not raw:
        return routing
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        uid_str, wallet = pair.split(":", 1)
        try:
            routing[int(uid_str.strip())] = wallet.strip()
        except ValueError:
            logger.warning("Ignoring invalid CUSTOM_FEE_ROUTING entry: %s", pair)
    return routing


# Optional per-user custom fee routing (send a specific user's fees to a
# different treasury wallet). Loaded from the CUSTOM_FEE_ROUTING env var so no
# user IDs or wallet addresses are ever hardcoded in source.
# Format: "<telegram_user_id>:<solana_wallet>,<telegram_user_id>:<solana_wallet>"
CUSTOM_FEE_ROUTING = _parse_custom_fee_routing(ENV.custom_fee_routing)


def get_treasury_wallet(user_id: int) -> str:
    """Get the treasury wallet for fee collection. Supports custom routing for specific users."""
    # Check if user has custom fee routing
    if user_id in CUSTOM_FEE_ROUTING:
        return CUSTOM_FEE_ROUTING[user_id]
    # Default treasury
    return ENV.treasury_wallet


def validate_trade_amount(amount: float) -> tuple[bool, str]:
    """Validate trade amount. Returns (is_valid, error_message)."""
    if amount <= 0:
        return False, "Amount must be greater than 0"
    if amount < MIN_TRADE_SOL:
        return False, f"Minimum trade size is {MIN_TRADE_SOL} SOL"
    if amount > MAX_TRADE_SOL:
        return False, f"Maximum trade size is {MAX_TRADE_SOL} SOL (safety limit)"
    return True, ""


async def get_positions_with_pnl(user_id: int) -> tuple[list, float]:
    """
    Get all open positions with real-time PnL, token balance, and current value.
    Returns (positions_list, total_pnl).

    Each position dict contains:
    - ca: contract address
    - entry_sol: total entry amount
    - pnl_sol: current PnL (None if can't calculate)
    - pnl_percent: current PnL as percentage (None if can't calculate)
    - token_balance: current token balance
    - current_value_sol: current value in SOL
    - count: number of combined positions
    - closed: always False (only open positions)
    """
    settings = STORE.get_settings(user_id)
    active_wallet = STORE.get_active_wallet(user_id)

    # Get the active wallet address for filtering
    wallet_address = active_wallet.public_key if active_wallet else None

    # Filter for open positions only AND for current wallet (wallet isolation)
    # Also include positions with wallet_address=None for backward compatibility
    open_positions = [
        p for p in settings.positions
        if not p.closed and (p.wallet_address == wallet_address or p.wallet_address is None)
    ]

    if not open_positions:
        return [], 0.0

    # Get token balances
    token_balances = {}
    balances_fetched = False  # Track if we successfully fetched balances
    if active_wallet and ENV.helius_rpc_url:
        try:
            all_balances = await get_all_token_balances(ENV.helius_rpc_url, active_wallet.public_key)
            for token in all_balances:
                token_balances[token["mint"]] = token["uiAmount"]
            logger.info(f"Found {len(all_balances)} token balances for user {user_id}")
            balances_fetched = True
        except Exception as e:
            logger.warning(f"Failed to get token balances: {e}")

    # Combine positions by CA
    from collections import defaultdict
    combined_positions = defaultdict(lambda: {"entry_sol": 0.0, "count": 0, "positions": []})
    for pos in open_positions:
        combined_positions[pos.ca]["entry_sol"] += pos.entry_sol
        combined_positions[pos.ca]["count"] += 1
        combined_positions[pos.ca]["positions"].append(pos)

    # Calculate PnL for each position
    positions_for_menu = []
    total_pnl = 0.0
    positions_to_close = []  # Track stale positions to auto-close

    for ca, pos_data in combined_positions.items():
        entry_sol = pos_data["entry_sol"]
        count = pos_data["count"]
        token_balance = token_balances.get(ca, 0)
        pnl = None
        current_value = 0.0

        # Auto-close stale positions: if balance is 0 and we successfully fetched balances
        if token_balance == 0 and balances_fetched:
            logger.info(f"Auto-closing stale position {ca[:8]}... (balance is 0, likely sold externally)")
            positions_to_close.extend(pos_data["positions"])
            continue  # Don't show this position in the menu

        # Calculate PnL if we have balance
        pnl_percent = None
        if token_balance > 0 and ENV.helius_rpc_url:
            try:
                current_price = await token_price_in_sol(ENV.helius_rpc_url, ca)
                if current_price:
                    current_value = token_balance * current_price
                    pnl = current_value - entry_sol
                    pnl_percent = (pnl / entry_sol) * 100 if entry_sol > 0 else 0
                    total_pnl += pnl
                    logger.debug(f"Position {ca[:8]}: balance={token_balance}, value={current_value:.4f}, pnl={pnl:.4f} ({pnl_percent:.1f}%)")
            except Exception as e:
                logger.warning(f"Failed to calculate PnL for {ca[:8]}: {e}")

        positions_for_menu.append({
            "ca": ca,
            "entry_sol": entry_sol,
            "pnl_sol": pnl,
            "pnl_percent": pnl_percent,
            "token_balance": token_balance,
            "current_value_sol": current_value,
            "count": count,
            "closed": False
        })

    # Close stale positions in the background
    if positions_to_close:
        for pos in positions_to_close:
            pos.closed = True
            pos.exit_sol = 0  # External sell, no SOL tracked
            pos.pnl_sol = -pos.entry_sol  # Assume total loss (conservative)
        # Save changes
        from database import repo
        repo.save_user(user_id, settings)
        logger.info(f"Auto-closed {len(positions_to_close)} stale position(s) for user {user_id}")

    return positions_for_menu, total_pnl


async def show_buy_menu(
    query_or_message,
    user_id: int,
    ca: str,
    context: CallbackContext,
    selected_amount: Optional[float] = None,
    is_edit: bool = True,
) -> None:
    """
    Unified buy menu display - shows price, market cap, balance consistently.
    Used by ALL buy entry points for consistency.

    Args:
        query_or_message: Either CallbackQuery or Message object
        user_id: Telegram user ID
        ca: Token contract address
        context: Callback context
        selected_amount: Pre-selected amount (for confirm flow)
        is_edit: If True, edit existing message; if False, send new message
    """
    from trading.pricing import get_token_market_cap

    settings = STORE.get_settings(user_id)
    active_wallet = STORE.get_active_wallet(user_id)

    # Gather token info
    token_name = None
    token_symbol = None
    price_sol = None
    price_usd = None
    market_cap = None
    sol_balance = 0.0

    if active_wallet and ENV.helius_rpc_url:
        # Get SOL balance
        try:
            sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
        except Exception as e:
            logger.warning(f"Failed to get SOL balance: {e}")

        # Get token metadata
        try:
            metadata = await get_token_metadata(ENV.helius_rpc_url, ca)
            if metadata:
                token_name = metadata.get("name")
                token_symbol = metadata.get("symbol")
        except Exception as e:
            logger.warning(f"Failed to get token metadata: {e}")

        # Get token price
        try:
            price_sol = await token_price_in_sol(ENV.helius_rpc_url, ca)
        except Exception as e:
            logger.warning(f"Failed to get token price: {e}")

        # Get market cap
        try:
            market_cap = await get_token_market_cap(ca)
        except Exception:
            pass

    # Build token info
    token = TokenInfo(
        ca=ca,
        name=token_name,
        symbol=token_symbol,
        price_sol=price_sol,
        market_cap=market_cap,
    )

    # Build menu text and keyboard
    text = build_buy_menu_text(token, sol_balance)
    keyboard = build_buy_menu_keyboard(ca, settings.buy_presets, selected_amount)

    # Send or edit message
    if is_edit and hasattr(query_or_message, 'edit_message_text'):
        await query_or_message.edit_message_text(
            text,
            parse_mode="Markdown",
            reply_markup=keyboard,
        )
    else:
        # It's a Message object (new message)
        msg_obj = query_or_message if hasattr(query_or_message, 'reply_text') else query_or_message.message
        await msg_obj.reply_text(
            text,
            parse_mode="Markdown",
            reply_markup=keyboard,
        )


async def show_sell_menu(query, user_id: int, ca: str, context: CallbackContext) -> None:
    """
    Unified sell menu display - shows balance, current value, price, and PnL.
    Used by ALL sell entry points for consistency.
    """
    settings = STORE.get_settings(user_id)
    active_wallet = STORE.get_active_wallet(user_id)

    # Gather data
    token_balance = 0
    current_value = 0.0
    current_price = None
    sol_balance = 0.0
    token_name = None
    token_symbol = None

    if active_wallet and ENV.helius_rpc_url:
        # Get SOL balance
        try:
            sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
        except Exception as e:
            logger.warning(f"Failed to get SOL balance: {e}")

        # Get token balances
        try:
            all_balances = await get_all_token_balances(ENV.helius_rpc_url, active_wallet.public_key)
            for token in all_balances:
                if token["mint"] == ca:
                    token_balance = token["uiAmount"]
                    break
        except Exception as e:
            logger.warning(f"Failed to get token balance: {e}")

        # Get token metadata
        try:
            metadata = await get_token_metadata(ENV.helius_rpc_url, ca)
            if metadata:
                token_name = metadata.get("name")
                token_symbol = metadata.get("symbol")
        except Exception as e:
            logger.warning(f"Failed to get token metadata: {e}")

        # Get current price and value
        if token_balance > 0:
            try:
                current_price = await token_price_in_sol(ENV.helius_rpc_url, ca)
                if current_price:
                    current_value = token_balance * current_price
            except Exception as e:
                logger.warning(f"Failed to get token price: {e}")

    # Get position PnL data
    positions, _ = await get_positions_with_pnl(user_id)
    position_dict = next((p for p in positions if p["ca"] == ca), None)

    # Build TokenInfo
    token = TokenInfo(
        ca=ca,
        name=token_name,
        symbol=token_symbol,
        price_sol=current_price,
    )

    # Build PositionInfo if we have position data
    position_info = None
    has_position = False
    if position_dict:
        has_position = position_dict.get("entry_sol", 0) > 0
        position_info = PositionInfo(
            ca=ca,
            entry_sol=position_dict.get("entry_sol", 0),
            token_balance=token_balance,
            current_value_sol=current_value,
            pnl_sol=position_dict.get("pnl_sol"),
            pnl_percent=position_dict.get("pnl_percent"),
            entry_estimated=False,
        )
    elif token_balance > 0:
        # External token - create position info with current value as entry
        position_info = PositionInfo(
            ca=ca,
            entry_sol=current_value,  # Use current value as break-even entry
            token_balance=token_balance,
            current_value_sol=current_value,
            pnl_sol=0.0,
            pnl_percent=0.0,
            entry_estimated=True,  # Mark as estimated
        )
        has_position = False

    # Build menu using centralized builder
    text = build_sell_menu_text(token, position_info, sol_balance)
    keyboard = build_sell_menu_keyboard(
        ca,
        settings.sell_presets,
        token_balance=token_balance,
        current_value=current_value,
        has_position=has_position,
    )

    # Store token data in context for sell menu
    context.user_data["sell_token_balance"] = token_balance
    context.user_data["sell_current_value"] = current_value

    await query.edit_message_text(
        text,
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


def check_rate_limit(user_id: int) -> tuple[bool, float]:
    """Check if user is rate limited. Returns (is_allowed, seconds_to_wait)."""
    now = time.time()
    last_action = _rate_limits.get(user_id, 0)
    elapsed = now - last_action
    if elapsed < RATE_LIMIT_SECONDS:
        return False, RATE_LIMIT_SECONDS - elapsed
    _rate_limits[user_id] = now
    return True, 0


async def start(update: Update, context: CallbackContext) -> None:
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    # Check for referral code (passed as argument to /start)
    DEFAULT_REFERRER_ID = 7782987352  # Default referrer for users without a link

    if context.args and len(context.args) > 0:
        try:
            referrer_id = int(context.args[0])
            # Only set referrer if user doesn't have one and isn't referring themselves
            if settings.referred_by is None and referrer_id != user_id:
                referrer_settings = STORE.get_settings(referrer_id)
                # Check if referrer is a real user (has wallets or has been active)
                if referrer_settings.wallets or referrer_settings.total_fees_paid_sol > 0:
                    settings.referred_by = referrer_id
                    if user_id not in referrer_settings.referrals:
                        referrer_settings.referrals.append(user_id)
                    repo.save_user(user_id, settings)
                    repo.save_user(referrer_id, referrer_settings)
                    logger.info("User %s referred by %s", user_id, referrer_id)
        except (ValueError, TypeError):
            pass  # Invalid referral code

    # Set default referrer if user doesn't have one and didn't use a referral link
    if settings.referred_by is None and user_id != DEFAULT_REFERRER_ID:
        referrer_settings = STORE.get_settings(DEFAULT_REFERRER_ID)
        settings.referred_by = DEFAULT_REFERRER_ID
        if user_id not in referrer_settings.referrals:
            referrer_settings.referrals.append(user_id)
        repo.save_user(user_id, settings)
        repo.save_user(DEFAULT_REFERRER_ID, referrer_settings)
        logger.info("User %s assigned to default referrer %s", user_id, DEFAULT_REFERRER_ID)

    text = (
        f"*{ENV.bot_name}*\n\n"
        "⚡ Fast Solana trading with auto-buy\n\n"
        "Paste any contract address to trade.\n"
        "Type /help for commands.\n\n"
        "🌐 volumeterminal.com\n"
        "𝕏 @volumeterminal"
    )
    if settings.referred_by:
        text += f"\n\nReferred by: `{settings.referred_by}`"
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=menus.main_menu())
    logger.info("User %s started bot. Settings: %s", user_id, settings)


async def debug_command(update: Update, context: CallbackContext) -> None:
    """Test connectivity to Jupiter API and RPC."""
    await update.message.reply_text("🔍 Testing connectivity...", parse_mode="Markdown")

    from trading.jupiter import test_jupiter_connectivity

    # Test Jupiter API
    jup_result = await test_jupiter_connectivity()

    if jup_result["success"]:
        status = "✅ Jupiter API: Connected"
    else:
        status = f"❌ Jupiter API: Failed\n\nError: {jup_result['error']}\n\n{jup_result.get('suggestion', '')}"

    # Test RPC
    rpc_status = "✅ RPC URL configured" if ENV.helius_rpc_url else "❌ RPC URL not configured"

    await update.message.reply_text(
        f"*Connectivity Test*\n\n{status}\n\n{rpc_status}",
        parse_mode="Markdown",
        reply_markup=menus.main_menu()
    )


async def referral_command(update: Update, context: CallbackContext) -> None:
    """Show referral link and stats."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    # Generate referral link (using bot username from context if available)
    ref_link = f"https://t.me/{context.bot.username}?start={user_id}"

    # Calculate stats
    num_referrals = len(settings.referrals)
    total_earnings = settings.referral_earnings_sol

    text = (
        f"*Your Referral Program*\n\n"
        f"Referral Link:\n`{ref_link}`\n\n"
        f"Share this link to earn *25%* of trading fees from your referrals!\n\n"
        f"*Stats:*\n"
        f"Total Referrals: `{num_referrals}`\n"
        f"Total Earnings: `{total_earnings:.6f}` SOL\n"
    )

    if settings.referrals:
        text += f"\nReferral IDs: {', '.join(str(r) for r in settings.referrals[:5])}"
        if len(settings.referrals) > 5:
            text += f" +{len(settings.referrals) - 5} more"

    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=menus.main_menu())


async def snipestatus_command(update: Update, context: CallbackContext) -> None:
    """Show active snipes and orders with time remaining."""
    import time

    user_id = update.effective_user.id
    counts = STORE.count_active_tasks(user_id)
    settings = STORE.get_settings(user_id)

    # Check if user has any active tasks
    total_tasks = sum(counts.values())
    if total_tasks == 0:
        await update.message.reply_text(
            "📊 *Snipe Status*\n\nNo active snipes or orders.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    # Build status message
    lines = ["📊 *Active Snipes & Orders*\n"]

    # CA Snipes
    if counts["ca_snipes"] > 0:
        lines.append(f"🎯 *CA Snipes:* {counts['ca_snipes']}")
        for snipe in settings.snipes[:3]:
            remaining = int((snipe.expires_at - time.time()) / 60)
            lines.append(f"  • `{snipe.ca[:8]}...` - {snipe.amount_sol} SOL ({remaining}m left)")
        if len(settings.snipes) > 3:
            lines.append(f"  ... +{len(settings.snipes) - 3} more")
        lines.append("")

    # Ticker Snipes
    if counts["ticker_snipes"] > 0:
        lines.append(f"🔤 *Ticker Snipes:* {counts['ticker_snipes']}")
        for snipe in settings.ticker_snipes[:3]:
            remaining = int((snipe.expires_at - time.time()) / 60)
            lines.append(f"  • `{snipe.ticker}` - {snipe.amount_sol} SOL ({remaining}m left)")
        if len(settings.ticker_snipes) > 3:
            lines.append(f"  ... +{len(settings.ticker_snipes) - 3} more")
        lines.append("")

    # Wallet Snipes
    if counts["wallet_snipes"] > 0:
        lines.append(f"👛 *Wallet Snipes:* {counts['wallet_snipes']}")
        for snipe in settings.wallet_snipes[:3]:
            remaining = int((snipe.expires_at - time.time()) / 60)
            lines.append(f"  • `{snipe.wallet[:8]}...` - {snipe.amount_sol} SOL ({remaining}m left)")
        if len(settings.wallet_snipes) > 3:
            lines.append(f"  ... +{len(settings.wallet_snipes) - 3} more")
        lines.append("")

    # Limit Orders
    if counts["limit_orders"] > 0:
        lines.append(f"📈 *Limit Orders:* {counts['limit_orders']}")
        for order in settings.limit_orders[:3]:
            lines.append(f"  • `{order.ca[:8]}...` - {order.trigger_sol} SOL trigger")
        if len(settings.limit_orders) > 3:
            lines.append(f"  ... +{len(settings.limit_orders) - 3} more")
        lines.append("")

    # Stop Losses
    if counts["stop_losses"] > 0:
        lines.append(f"🛑 *Stop Losses:* {counts['stop_losses']}")
        for sl in settings.stop_loss_orders[:3]:
            lines.append(f"  • `{sl.ca[:8]}...` - {sl.trigger_percent}% trigger")
        if len(settings.stop_loss_orders) > 3:
            lines.append(f"  ... +{len(settings.stop_loss_orders) - 3} more")
        lines.append("")

    # DCA Orders
    if counts["dca_orders"] > 0:
        lines.append(f"💰 *DCA Orders:* {counts['dca_orders']}")
        for dca in settings.dca_orders[:3]:
            lines.append(f"  • `{dca.ca[:8]}...` - {dca.amount_sol} SOL")
        if len(settings.dca_orders) > 3:
            lines.append(f"  ... +{len(settings.dca_orders) - 3} more")
        lines.append("")

    # Migration Snipes
    if counts["migration_snipes"] > 0:
        lines.append(f"🔄 *Migration Snipes:* {counts['migration_snipes']}")
        for mig in settings.migration_snipes[:3]:
            lines.append(f"  • `{mig.old_ca[:8]}...` → New CA")
        if len(settings.migration_snipes) > 3:
            lines.append(f"  ... +{len(settings.migration_snipes) - 3} more")

    text = "\n".join(lines)
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=menus.main_menu())


async def testapi_command(update: Update, _context: CallbackContext) -> None:
    """Test Jupiter API connectivity and diagnose network issues."""
    from trading.jupiter import test_jupiter_connectivity

    await update.message.reply_text(
        "🔍 Testing connectivity to Jupiter API...\n\nThis may take a few moments.",
        parse_mode="Markdown"
    )

    result = await test_jupiter_connectivity()

    if result.get("connected"):
        await update.message.reply_text(
            f"✅ *Jupiter API Connection: OK*\n\n"
            f"Endpoint: {result.get('endpoint', 'N/A')}\n"
            f"Response time: {result.get('response_time_ms', 0):.0f}ms\n\n"
            f"Your bot can connect to Jupiter successfully!",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
    else:
        error_details = result.get("error", "Unknown error")
        suggestions = []

        if "dns" in str(error_details).lower() or "getaddrinfo" in str(error_details).lower():
            suggestions.extend([
                "• Check your internet connection",
                "• Try disabling VPN/proxy",
                "• Check firewall/antivirus settings",
                "• Try using Google DNS (8.8.8.8)",
            ])
        elif "timeout" in str(error_details).lower():
            suggestions.extend([
                "• Your connection may be slow",
                "• Try again in a few moments",
                "• Check if Jupiter is experiencing issues",
            ])
        else:
            suggestions.append("• Contact support with the error details")

        suggestions_text = "\n".join(suggestions)

        await update.message.reply_text(
            f"❌ *Jupiter API Connection: FAILED*\n\n"
            f"Error: {error_details}\n\n"
            f"*Suggestions:*\n{suggestions_text}",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )


async def help_command(update: Update, context: CallbackContext) -> None:
    """Show help information."""
    help_text = (
        f"*{ENV.bot_name} Commands*\n\n"
        "*Navigation:*\n"
        "`/start` - Main menu\n"
        "`/help` - Show this help\n"
        "`/wallets` - Manage wallets\n"
        "`/settings` - Bot settings\n\n"
        "*Trading:*\n"
        "`/buy` - Buy token (paste CA)\n"
        "`/sell` - View positions to sell\n"
        "`/portfolio` - View holdings & PnL\n"
        "`/stats` - Your trading stats\n\n"
        "*Advanced:*\n"
        "`/snipe` - Snipe menu\n"
        "`/orders` - Active orders\n"
        "`/copytrade` - Copy trading\n"
        "`/snipestatus` - Active snipes/orders\n\n"
        "*Other:*\n"
        "`/ref` - Referral link & earnings\n"
        "`/testapi` - Test Jupiter connectivity\n\n"
        "*Quick Start:*\n"
        "1. Go to Wallets > Create New Wallet\n"
        "2. Fund your wallet with SOL\n"
        "3. Paste a token contract address\n"
        "4. Click Buy amount or enable Auto-Buy\n\n"
        "*Features:*\n"
        "- Quick buy (0.1, 0.5, 1 SOL)\n"
        "- Percentage sells (25%, 50%, 100%)\n"
        "- Stop loss & trailing stops\n"
        "- Take profit orders\n"
        "- DCA (Dollar Cost Averaging)\n"
        "- Migration sniping\n"
        "- Token security analysis\n"
        "- MEV protection\n"
        "- Wallet copy trading\n"
        "- Ticker sniping\n"
        "- Position tracking\n"
        "- Referral rewards (25% of fees)\n\n"
        "*Limits:*\n"
        f"Min: {MIN_TRADE_SOL} SOL | Max: {MAX_TRADE_SOL} SOL\n"
        "Platform fee: 1.0%"
    )
    await update.message.reply_text(help_text, parse_mode="Markdown", reply_markup=menus.main_menu())


async def wallets_command(update: Update, _context: CallbackContext) -> None:
    """Show wallets menu."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    # Fetch balance for active wallet if RPC is configured
    balance_msg = ""
    active_wallet = STORE.get_active_wallet(user_id)
    if active_wallet and ENV.helius_rpc_url:
        try:
            from trading.jupiter import get_sol_balance
            sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
            balance_msg = f"\n\n*Balance:* `{sol_balance:.4f}` SOL"
        except Exception as e:
            logger.warning("Failed to fetch wallet balance: %s", e)
            balance_msg = "\n\nCould not fetch balance"

    # Build wallet list with full addresses
    wallet_list = []
    for idx, w in enumerate(settings.wallets):
        prefix = "🟢" if idx == settings.active_wallet_idx else "⚪"
        wallet_list.append(f"{prefix} `{w.public_key}`")

    wallets_text = "\n".join(wallet_list) if wallet_list else "No wallets yet"

    await update.message.reply_text(
        f"*Your Wallets*\n\n{wallets_text}{balance_msg}\n\nClick button to set active wallet.",
        parse_mode="Markdown",
        reply_markup=menus.wallets_menu(settings),
    )


async def settings_command(update: Update, _context: CallbackContext) -> None:
    """Show settings menu."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    await update.message.reply_text(
        "*Settings*\n\nConfigure your trading preferences.",
        parse_mode="Markdown",
        reply_markup=menus.settings_menu(settings)
    )


async def buy_command(update: Update, _context: CallbackContext) -> None:
    """Prompt user to paste token address to buy."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    await update.message.reply_text(
        "*Buy Token*\n\n"
        "Paste the token contract address you want to buy.\n\n"
        "Example:\n"
        "`3bV6a2fBT9EzWBbXiphnLMmmAEQ1faYwppCY2Fnhpump`",
        parse_mode="Markdown",
        reply_markup=menus.main_menu()
    )


async def sell_command(update: Update, _context: CallbackContext) -> None:
    """Show ALL token holdings to sell (not just tracked positions)."""
    user_id = update.effective_user.id
    active_wallet = STORE.get_active_wallet(user_id)

    if not active_wallet:
        await update.message.reply_text(
            "*Sell Tokens*\n\nNo wallet configured.\nCreate or import a wallet first.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    if not ENV.helius_rpc_url:
        await update.message.reply_text(
            "*Sell Tokens*\n\nRPC not configured.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    # Fetch ALL token balances from on-chain (not just positions)
    try:
        holdings = await get_all_token_balances(ENV.helius_rpc_url, active_wallet.public_key)
        sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
    except Exception as e:
        logger.warning(f"Failed to fetch token balances: {e}")
        await update.message.reply_text(
            f"*Sell Tokens*\n\nFailed to fetch balances: {e}",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    # Filter holdings with actual balance
    holdings_with_balance = [h for h in holdings if h.get("uiAmount", 0) > 0]

    if not holdings_with_balance:
        await update.message.reply_text(
            "*Sell Tokens*\n\nNo token holdings found.\nBuy tokens first!",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    # Get positions for PnL data (if any)
    positions, total_pnl = await get_positions_with_pnl(user_id)
    position_map = {p["ca"]: p for p in positions}

    # Build display - show ALL holdings
    lines = []
    for idx, holding in enumerate(holdings_with_balance[:10]):
        mint = holding["mint"]
        token_balance = holding["uiAmount"]
        balance_str = format_token_amount(token_balance)

        # Check if we have position data for PnL
        pos = position_map.get(mint)
        if pos and pos.get("pnl_sol") is not None:
            pnl = pos["pnl_sol"]
            entry_sol = pos.get("entry_sol", 0)
            current_value = pos.get("current_value_sol", 0)
            pnl_pct = (pnl / entry_sol * 100) if entry_sol > 0 else 0
            pnl_emoji = "🟢" if pnl >= 0 else "🔴"
            pnl_sign = "+" if pnl >= 0 else ""
            lines.append(
                f"{idx+1}. `{mint[:6]}...{mint[-4:]}`\n"
                f"   Balance: {balance_str}\n"
                f"   Value: {current_value:.4f} SOL\n"
                f"   {pnl_emoji} PnL: {pnl_sign}{pnl:.4f} SOL ({pnl_sign}{pnl_pct:.1f}%)"
            )
        else:
            # External token - no position tracked
            lines.append(
                f"{idx+1}. `{mint[:6]}...{mint[-4:]}`\n"
                f"   Balance: {balance_str}\n"
                f"   _No entry data (external buy)_"
            )

    msg = (
        f"*Sell Tokens* ({len(holdings_with_balance)})\n"
        f"💰 SOL: `{sol_balance:.4f}`\n\n"
        + "\n\n".join(lines)
    )

    if len(holdings_with_balance) > 10:
        msg += f"\n\n_... +{len(holdings_with_balance) - 10} more tokens_"

    # Use holdings menu instead of positions menu
    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=menus.holdings_sell_menu(holdings_with_balance))


async def portfolio_command(update: Update, context: CallbackContext) -> None:
    """Show portfolio with holdings and PnL."""
    user_id = update.effective_user.id

    # Get active wallet
    active_wallet = STORE.get_active_wallet(user_id)
    if not active_wallet:
        await update.message.reply_text(
            "*Portfolio*\n\nNo wallet configured.\nCreate or import a wallet first.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    if not ENV.helius_rpc_url:
        await update.message.reply_text(
            "*Portfolio*\n\nRPC not configured.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    try:
        # Show loading message
        loading_msg = await update.message.reply_text("Fetching portfolio...")

        # Fetch wallet holdings and positions using shared function
        holdings = await get_all_token_balances(ENV.helius_rpc_url, active_wallet.public_key)
        sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
        positions, total_pnl = await get_positions_with_pnl(user_id)

        context.user_data["holdings"] = holdings

        pnl_sign = "+" if total_pnl >= 0 else ""
        pnl_emoji_str = "🟢" if total_pnl >= 0 else "🔴"

        await loading_msg.edit_text(
            f"*Your Portfolio*\n\n"
            f"💰 SOL: {sol_balance:.4f}\n"
            f"🪙 Tokens: {len(holdings)}\n"
            f"📊 Positions: {len(positions)}\n"
            f"{pnl_emoji_str} Total PnL: {pnl_sign}{total_pnl:.4f} SOL\n\n"
            f"Click to trade:",
            parse_mode="Markdown",
            reply_markup=menus.portfolio_menu(holdings, positions),
        )
    except Exception as e:
        logger.warning("Failed to fetch portfolio: %s", e)
        await update.message.reply_text(
            f"*Portfolio*\n\nFailed to fetch: {e}",
            parse_mode="Markdown",
            reply_markup=menus.main_menu(),
        )


async def close_command(update: Update, _context: CallbackContext) -> None:
    """Manually close a position (mark as closed without selling)."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    # Get open positions
    open_positions = [p for p in settings.positions if not p.closed]
    if not open_positions:
        await update.message.reply_text(
            "📊 *Close Position*\n\nNo open positions to close.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    # Show positions
    lines = []
    for idx, pos in enumerate(open_positions[:10]):
        lines.append(f"{idx+1}. `{pos.ca}`\n   Entry: {pos.entry_sol:.4f} SOL")

    msg = (
        "📊 *Close Position*\n\n"
        "Reply with the position number to close:\n\n"
        + "\n\n".join(lines) +
        "\n\n_This marks the position as closed without selling._"
    )

    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=menus.back_button())

    # Store positions in context for followup
    _context.user_data["close_positions"] = open_positions


async def snipe_command(update: Update, _context: CallbackContext) -> None:
    """Show snipe menu."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    await update.message.reply_text(
        "*Snipe Menu*\n\n"
        "Choose snipe type:\n"
        "• CA Snipe - Auto-buy when token is tradeable\n"
        "• Ticker Snipe - Auto-buy when ticker appears\n"
        "• Wallet Snipe - Copy when wallet buys\n"
        "• Migration Snipe - Auto-buy after migration",
        parse_mode="Markdown",
        reply_markup=menus.snipe_menu(settings)
    )


async def orders_command(update: Update, _context: CallbackContext) -> None:
    """Show active orders menu."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    total_orders = (
        len(settings.limit_orders) +
        len(settings.stop_loss_orders) +
        len(settings.trailing_stops) +
        len(settings.dca_orders)
    )

    await update.message.reply_text(
        f"*Orders Menu*\n\n"
        f"Active orders: {total_orders}\n\n"
        f"• Limit Orders: {len(settings.limit_orders)}\n"
        f"• Stop Losses: {len(settings.stop_loss_orders)}\n"
        f"• Trailing Stops: {len(settings.trailing_stops)}\n"
        f"• DCA Orders: {len(settings.dca_orders)}",
        parse_mode="Markdown",
        reply_markup=menus.orders_menu(settings)
    )


async def copytrade_command(update: Update, _context: CallbackContext) -> None:
    """Show copy trading menu."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    await update.message.reply_text(
        "*Copy Trading*\n\n"
        "Copy trade successful wallets automatically.\n\n"
        f"Active wallet snipes: {len(settings.wallet_snipes)}\n"
        f"Active dev wallet snipes: {len(settings.dev_wallet_snipes)}",
        parse_mode="Markdown",
        reply_markup=menus.copy_trade_menu(settings)
    )


async def stats_command(update: Update, _context: CallbackContext) -> None:
    """Show user statistics."""
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)

    # Calculate stats
    open_positions = sum(1 for p in settings.positions if not p.closed)
    closed_positions = sum(1 for p in settings.positions if p.closed)
    total_pnl = sum(p.pnl_sol for p in settings.positions if p.pnl_sol is not None)

    # Count active tasks
    total_snipes = len(settings.snipes) + len(settings.ticker_snipes) + len(settings.wallet_snipes)
    total_orders = (
        len(settings.limit_orders) +
        len(settings.stop_loss_orders) +
        len(settings.trailing_stops) +
        len(settings.dca_orders)
    )

    await update.message.reply_text(
        f"*Your Stats*\n\n"
        f"*Trading:*\n"
        f"Open Positions: `{open_positions}`\n"
        f"Closed Positions: `{closed_positions}`\n"
        f"Total P&L: `{total_pnl:.4f}` SOL\n"
        f"Fees Paid: `{settings.total_fees_paid_sol:.4f}` SOL\n\n"
        f"*Active Tasks:*\n"
        f"Snipes: `{total_snipes}`\n"
        f"Orders: `{total_orders}`\n\n"
        f"*Referral:*\n"
        f"Referrals: `{len(settings.referrals)}`\n"
        f"Earnings: `{settings.referral_earnings_sol:.6f}` SOL",
        parse_mode="Markdown",
        reply_markup=menus.main_menu()
    )


async def handle_callback(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        # Callback query expired or already answered - ignore
        pass
    user_id = query.from_user.id
    data = query.data or ""
    settings = STORE.get_settings(user_id)

    if data.startswith("nav:"):
        dest = data.split(":", 1)[1]
        if dest == "main":
            await query.edit_message_text(
                f"*{ENV.bot_name}*\n\nPaste a contract address to trade.",
                parse_mode="Markdown",
                reply_markup=menus.main_menu()
            )
        elif dest == "snipe":
            await query.edit_message_text(
                "*Snipe Configuration*\n\nSet up automatic buys.",
                parse_mode="Markdown",
                reply_markup=menus.snipe_menu()
            )
        elif dest == "settings":
            await query.edit_message_text(
                "*Settings*\n\nConfigure your trading preferences.",
                parse_mode="Markdown",
                reply_markup=menus.settings_menu(settings)
            )
        elif dest == "wallets":
            # Fetch balance for active wallet if RPC is configured
            balance_msg = ""
            active_wallet = STORE.get_active_wallet(user_id)
            if active_wallet and ENV.helius_rpc_url:
                try:
                    sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
                    balance_msg = f"\n\n*Balance:* `{sol_balance:.4f}` SOL"
                except Exception as e:
                    logger.warning("Failed to fetch wallet balance: %s", e)
                    balance_msg = "\n\nCould not fetch balance"

            # Build wallet list with full addresses
            wallet_list = []
            for idx, w in enumerate(settings.wallets):
                prefix = "🟢" if idx == settings.active_wallet_idx else "⚪"
                wallet_list.append(f"{prefix} `{w.public_key}`")

            wallets_text = "\n".join(wallet_list) if wallet_list else "No wallets yet"

            await query.edit_message_text(
                f"*Your Wallets*\n\n{wallets_text}{balance_msg}\n\nClick button to set active wallet.",
                parse_mode="Markdown",
                reply_markup=menus.wallets_menu(settings),
            )
        elif dest == "positions":
            positions = settings.positions
            if not positions:
                msg = "*Positions*\n\nNo positions yet. Buy tokens to start tracking."
            else:
                lines = []
                for idx, pos in enumerate(positions):
                    status = "CLOSED" if pos.closed else "OPEN"
                    pnl_str = f"\nPnL: `{pos.pnl_sol:.4f}` SOL" if pos.pnl_sol is not None else ""
                    lines.append(
                        f"*{idx+1}.* `{pos.ca[:12]}...`\n"
                        f"Entry: `{pos.entry_sol:.4f}` SOL\n"
                        f"Tokens: `{pos.amount_tokens:,}`\n"
                        f"Status: {status}{pnl_str}"
                    )
                msg = "*Your Positions*\n\n" + "\n\n".join(lines)
            await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=menus.main_menu())
        elif dest == "stats":
            # Calculate basic stats
            total_trades = len(settings.positions)
            closed_positions = [p for p in settings.positions if p.closed]
            total_pnl = sum(p.pnl_sol or 0 for p in closed_positions)
            winning = sum(1 for p in closed_positions if (p.pnl_sol or 0) > 0)
            msg = (
                f"*Trading Stats*\n\n"
                f"Total Trades: `{total_trades}`\n"
                f"Closed: `{len(closed_positions)}`\n"
                f"Win Rate: `{(winning/len(closed_positions)*100) if closed_positions else 0:.1f}%`\n"
                f"Total PnL: `{total_pnl:.4f}` SOL\n"
                f"Total Fees Paid: `{settings.total_fees_paid_sol:.6f}` SOL"
            )
            await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=menus.back_button())
        elif dest == "holdings":
            # Fetch all token holdings
            active_wallet = STORE.get_active_wallet(user_id)
            if not active_wallet:
                await query.edit_message_text(
                    "*Holdings*\n\nNo wallet configured.\nCreate or import a wallet first.",
                    parse_mode="Markdown",
                    reply_markup=menus.main_menu(),
                )
            elif not ENV.helius_rpc_url:
                await query.edit_message_text(
                    "*Holdings*\n\nRPC not configured.",
                    parse_mode="Markdown",
                    reply_markup=menus.main_menu(),
                )
            else:
                try:
                    await query.edit_message_text("Fetching holdings...")
                    holdings = await get_all_token_balances(ENV.helius_rpc_url, active_wallet.public_key)
                    sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
                    if not holdings:
                        await query.edit_message_text(
                            f"*Your Holdings*\n\n"
                            f"SOL: `{sol_balance:.4f}`\n\n"
                            f"No token holdings found.",
                            parse_mode="Markdown",
                            reply_markup=menus.main_menu(),
                        )
                    else:
                        context.user_data["holdings"] = holdings
                        await query.edit_message_text(
                            f"*Your Holdings*\n\n"
                            f"SOL: `{sol_balance:.4f}`\n"
                            f"Tokens: `{len(holdings)}`\n\n"
                            f"Click a token to trade:",
                            parse_mode="Markdown",
                            reply_markup=menus.holdings_menu(holdings),
                        )
                except Exception as e:
                    logger.warning("Failed to fetch holdings: %s", e)
                    await query.edit_message_text(
                        f"*Holdings*\n\nFailed to fetch: {e}",
                        parse_mode="Markdown",
                        reply_markup=menus.main_menu(),
                    )
        elif dest == "limit_orders":
            await query.edit_message_text(
                "*Limit Orders*\n\nClick to cancel:",
                parse_mode="Markdown",
                reply_markup=menus.limit_orders_menu(settings),
            )
        elif dest == "orders":
            total_orders = (
                len(settings.limit_orders)
                + len(settings.stop_loss_orders)
                + len(settings.trailing_stops)
                + len(settings.dca_orders)
            )
            await query.edit_message_text(
                f"*Active Orders*\n\n"
                f"Total: `{total_orders}` orders\n\n"
                f"Click an order to cancel it:",
                parse_mode="Markdown",
                reply_markup=menus.active_orders_menu(settings),
            )
        elif dest == "portfolio":
            # Fetch holdings and show with open positions
            active_wallet = STORE.get_active_wallet(user_id)
            if not active_wallet:
                await query.edit_message_text(
                    "*Portfolio*\n\nNo wallet configured.\nCreate or import a wallet first.",
                    parse_mode="Markdown",
                    reply_markup=menus.main_menu(),
                )
            elif not ENV.helius_rpc_url:
                await query.edit_message_text(
                    "*Portfolio*\n\nRPC not configured.",
                    parse_mode="Markdown",
                    reply_markup=menus.main_menu(),
                )
            else:
                try:
                    await query.edit_message_text("Fetching portfolio...")
                    holdings = await get_all_token_balances(ENV.helius_rpc_url, active_wallet.public_key)
                    sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
                    context.user_data["holdings"] = holdings

                    # Get open positions and combine duplicates
                    open_positions = [p for p in settings.positions if not p.closed]
                    from collections import defaultdict
                    combined_positions = defaultdict(lambda: {"entry_sol": 0.0, "count": 0})
                    for pos in open_positions:
                        combined_positions[pos.ca]["entry_sol"] += pos.entry_sol
                        combined_positions[pos.ca]["count"] += 1

                    # Calculate real-time PnL for each position
                    token_balances = {h["mint"]: h["uiAmount"] for h in holdings}
                    positions_with_pnl = []
                    total_pnl = 0.0

                    for ca, pos_data in combined_positions.items():
                        entry_sol = pos_data["entry_sol"]
                        token_balance = token_balances.get(ca, 0)
                        pnl = None

                        if token_balance > 0:
                            try:
                                current_price = await token_price_in_sol(ENV.helius_rpc_url, ca)
                                if current_price:
                                    current_value = token_balance * current_price
                                    pnl = current_value - entry_sol
                                    total_pnl += pnl
                            except Exception:
                                pass

                        # Create a display object with PnL
                        positions_with_pnl.append({
                            "ca": ca,
                            "entry_sol": entry_sol,
                            "pnl_sol": pnl,
                            "count": pos_data["count"]
                        })

                    pnl_sign = "+" if total_pnl >= 0 else ""
                    pnl_emoji_str = "🟢" if total_pnl >= 0 else "🔴"
                    await query.edit_message_text(
                        f"*Your Portfolio*\n\n"
                        f"💰 SOL: {sol_balance:.4f}\n"
                        f"🪙 Tokens: {len(holdings)}\n"
                        f"📊 Positions: {len(combined_positions)}\n"
                        f"{pnl_emoji_str} Total PnL: {pnl_sign}{total_pnl:.4f} SOL\n\n"
                        f"Click to trade:",
                        parse_mode="Markdown",
                        reply_markup=menus.portfolio_menu(holdings, positions_with_pnl),
                    )
                except Exception as e:
                    logger.warning("Failed to fetch portfolio: %s", e)
                    await query.edit_message_text(
                        f"*Portfolio*\n\nFailed to fetch: {e}",
                        parse_mode="Markdown",
                        reply_markup=menus.main_menu(),
                    )
        elif dest == "copy":
            active_copies = len(settings.wallet_snipes)
            await query.edit_message_text(
                f"*Copy Trading*\n\n"
                f"Active Copies: `{active_copies}`\n\n"
                f"Copy successful traders automatically.",
                parse_mode="Markdown",
                reply_markup=menus.copy_trade_menu(),
            )
        else:
            await query.edit_message_text(
                f"{dest} coming soon.", reply_markup=menus.main_menu()
            )
        return

    # Buy/Sell action handlers
    if data == "action:buy":
        context.user_data["awaiting"] = "buy_ca"
        await query.edit_message_text(
            "*Buy Token*\n\nPaste the contract address or ticker:",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "action:sell":
        # Fetch ALL token balances from on-chain (not just positions)
        active_wallet = STORE.get_active_wallet(user_id)
        if not active_wallet:
            await query.edit_message_text(
                "*Sell Tokens*\n\nNo wallet configured.\nCreate or import a wallet first.",
                parse_mode="Markdown",
                reply_markup=menus.back_button(),
            )
            return

        if not ENV.helius_rpc_url:
            await query.edit_message_text(
                "*Sell Tokens*\n\nRPC not configured.",
                parse_mode="Markdown",
                reply_markup=menus.back_button(),
            )
            return

        try:
            holdings = await get_all_token_balances(ENV.helius_rpc_url, active_wallet.public_key)
            sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
        except Exception as e:
            logger.warning(f"Failed to fetch token balances: {e}")
            await query.edit_message_text(
                f"*Sell Tokens*\n\nFailed to fetch balances: {e}",
                parse_mode="Markdown",
                reply_markup=menus.back_button(),
            )
            return

        # Filter holdings with actual balance
        holdings_with_balance = [h for h in holdings if h.get("uiAmount", 0) > 0]

        if not holdings_with_balance:
            await query.edit_message_text(
                "*Sell Tokens*\n\nNo token holdings found.\nBuy tokens first!",
                parse_mode="Markdown",
                reply_markup=menus.back_button(),
            )
            return

        # Get positions for PnL display
        positions, total_pnl = await get_positions_with_pnl(user_id)

        pnl_str = ""
        if positions:
            pnl_sign = "+" if total_pnl >= 0 else ""
            pnl_str = f"\nPnL: `{pnl_sign}{format_sol_amount(total_pnl)}` SOL"

        await query.edit_message_text(
            f"*Sell Tokens* ({len(holdings_with_balance)})\n"
            f"💰 SOL: `{sol_balance:.4f}`{pnl_str}\n\n"
            f"Select token to sell:",
            parse_mode="Markdown",
            reply_markup=menus.holdings_sell_menu(holdings_with_balance),
        )
        return

    # Cancel button - clear awaiting state and return to main menu
    if data == "cancel":
        context.user_data.pop("awaiting", None)
        context.user_data.pop("sell_custom_ca", None)
        context.user_data.pop("custom_buy_ca", None)
        context.user_data.pop("preset_index", None)
        await query.edit_message_text(
            "*Operation Cancelled*\n\nReturned to main menu.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu()
        )
        return

    if data.startswith("position:actions:"):
        ca = data.split(":", 2)[2]

        # Show quick actions menu for this position
        positions, _ = await get_positions_with_pnl(user_id)
        position = next((p for p in positions if p["ca"] == ca), None)

        if not position:
            await query.edit_message_text(
                "*Error*\n\nPosition not found.",
                parse_mode="Markdown",
                reply_markup=menus.back_button(),
            )
            return

        # Get position info for display
        pnl_sol = position.get("pnl_sol", 0)
        pnl_percent = position.get("pnl_percent")
        token_balance = position.get("token_balance", 0)
        current_value_sol = position.get("current_value_sol", 0)

        # Format display message
        short_ca = f"{ca[:6]}...{ca[-6:]}"
        balance_str = format_token_amount(token_balance) if token_balance > 0 else "0"
        value_str = format_sol_amount(current_value_sol) if current_value_sol > 0 else "0"

        pnl_str = ""
        if pnl_sol is not None and pnl_percent is not None:
            pnl_sign = "+" if pnl_sol >= 0 else ""
            pnl_str = f"\nPnL: `{pnl_sign}{format_sol_amount(pnl_sol)}` SOL ({pnl_sign}{pnl_percent:.1f}%)"

        await query.edit_message_text(
            f"*Position*\n\n"
            f"Token: `{short_ca}`\n"
            f"Balance: `{balance_str}`\n"
            f"Value: `{value_str}` SOL{pnl_str}\n\n"
            f"Select action:",
            parse_mode="Markdown",
            reply_markup=menus.position_actions_menu(ca, position),
        )
        return

    if data.startswith("sell_position:"):
        ca = data.split(":", 1)[1]
        await show_sell_menu(query, user_id, ca, context)
        return

    if data.startswith("action:buy_more:"):
        ca = data.split(":", 2)[2]
        await show_buy_menu(query, user_id, ca, context)
        return

    if data.startswith("buy:refresh:"):
        ca = data.split(":", 2)[2]
        await show_buy_menu(query, user_id, ca, context)
        return

    # Gas fee presets
    if data == "settings:gas:fast":
        settings.priority_fee_lamports = 1000000  # 0.001 SOL
        repo.save_user(user_id, settings)
        await query.edit_message_text(
            "Gas fee set to *Fast* (0.001 SOL)",
            parse_mode="Markdown",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if data == "settings:gas:turbo":
        settings.priority_fee_lamports = 3000000  # 0.003 SOL
        repo.save_user(user_id, settings)
        await query.edit_message_text(
            "Gas fee set to *Turbo* (0.003 SOL)",
            parse_mode="Markdown",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if data == "settings:gas_custom":
        context.user_data["awaiting"] = "gas_fee"
        await query.edit_message_text(
            "*Set Custom Gas Fee*\n\nEnter gas fee in SOL (e.g., 0.005):\n\nMinimum: 0.001 SOL",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    # Settings submenus
    if data == "settings:buy_menu":
        await query.edit_message_text(
            "*Buy Settings*\n\nCustomize your buy preferences:",
            parse_mode="Markdown",
            reply_markup=menus.buy_settings_menu(settings),
        )
        return

    if data == "settings:sell_menu":
        await query.edit_message_text(
            "*Sell Settings*\n\nCustomize your sell preferences:",
            parse_mode="Markdown",
            reply_markup=menus.sell_settings_menu(settings),
        )
        return

    if data == "settings:auto_menu":
        await query.edit_message_text(
            "*Auto-Buy Settings*\n\nConfigure automatic buying:",
            parse_mode="Markdown",
            reply_markup=menus.auto_buy_menu(settings),
        )
        return

    if data.startswith("settings:auto_toggle"):
        updated = STORE.toggle_auto_buy(user_id)
        repo.save_user(user_id, updated)
        await query.edit_message_text(
            f"Auto-Buy toggled to {'ON' if updated.auto_buy_enabled else 'OFF'}.",
            reply_markup=menus.auto_buy_menu(updated),
        )
        return

    if data.startswith("settings:auto_amt:"):
        _, _, amount_str = data.split(":")
        amount = float(amount_str)
        updated = STORE.set_auto_buy_amount(user_id, amount)
        repo.save_user(user_id, updated)
        await query.edit_message_text(
            f"Auto-Buy amount set to {amount} SOL.",
            reply_markup=menus.auto_buy_menu(updated),
        )
        return

    if data == "settings:auto_custom":
        context.user_data["awaiting"] = "auto_amount"
        await query.edit_message_text(
            "Send the SOL amount to use for auto-buy:",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "settings:confirm_toggle":
        settings.confirm_trades = not settings.confirm_trades
        repo.save_user(user_id, settings)
        status = "ON" if settings.confirm_trades else "OFF"
        await query.edit_message_text(
            f"Confirm Trades set to *{status}*",
            parse_mode="Markdown",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if data == "settings:language":
        await query.edit_message_text(
            "*Language*\n\nSelect your preferred language:",
            parse_mode="Markdown",
            reply_markup=menus.language_menu(),
        )
        return

    if data.startswith("settings:lang:"):
        _, _, lang_code = data.split(":")
        settings.language = lang_code
        repo.save_user(user_id, settings)
        await query.edit_message_text(
            f"Language set to *{lang_code.upper()}*",
            parse_mode="Markdown",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if data == "settings:referral_wallet":
        current_wallet = settings.referral_payout_wallet or "Not set"
        context.user_data["awaiting"] = "referral_wallet"
        await query.edit_message_text(
            f"*Referral Payout Wallet*\n\n"
            f"Current: `{current_wallet}`\n\n"
            f"Your pending referral balance: `{settings.pending_referral_balance_sol:.6f}` SOL\n"
            f"All-time earnings: `{settings.referral_earnings_sol:.6f}` SOL\n\n"
            f"Enter a Solana wallet address to receive your referral payouts.\n"
            f"Payouts are sent automatically every 24 hours when balance ≥ 0.02 SOL.",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    # Buy/Sell specific settings
    if data == "settings:buy_slippage":
        context.user_data["awaiting"] = "buy_slippage"
        await query.edit_message_text(
            f"*Buy Slippage*\n\nCurrent: `{settings.buy_slippage:.1f}%`\n\nEnter new slippage percent (e.g., 15):",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "settings:sell_slippage":
        context.user_data["awaiting"] = "sell_slippage"
        await query.edit_message_text(
            f"*Sell Slippage*\n\nCurrent: `{settings.sell_slippage:.1f}%`\n\nEnter new slippage percent (e.g., 15):",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data.startswith("settings:buy_preset:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        context.user_data["awaiting"] = "buy_preset_value"
        context.user_data["preset_index"] = idx
        await query.edit_message_text(
            f"*Edit Buy Preset #{idx+1}*\n\nCurrent: `{settings.buy_presets[idx]}` SOL\n\nEnter new SOL amount:",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data.startswith("settings:sell_preset:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        context.user_data["awaiting"] = "sell_preset_value"
        context.user_data["preset_index"] = idx
        await query.edit_message_text(
            f"*Edit Sell Preset #{idx+1}*\n\nCurrent: `{settings.sell_presets[idx]}%`\n\nEnter new percentage:",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "settings:buy_add_preset":
        context.user_data["awaiting"] = "buy_add_preset"
        await query.edit_message_text(
            f"*Add Buy Preset*\n\nCurrent presets: {', '.join(str(p) for p in settings.buy_presets)} SOL\n\nEnter new SOL amount to add:",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "settings:sell_add_preset":
        context.user_data["awaiting"] = "sell_add_preset"
        await query.edit_message_text(
            f"*Add Sell Preset*\n\nCurrent presets: {', '.join(str(p) for p in settings.sell_presets)}%\n\nEnter new percentage to add:",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "settings:slippage":
        context.user_data["awaiting"] = "slippage"
        await query.edit_message_text(
            "Send default slippage percent (e.g., 10).",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if data == "settings:mev_toggle":
        settings.mev_protection = not settings.mev_protection
        repo.save_user(user_id, settings)
        await query.edit_message_text(
            f"MEV protection set to {'ON' if settings.mev_protection else 'OFF'}.",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if data == "settings:priority_custom":
        context.user_data["awaiting"] = "priority_fee"
        await query.edit_message_text(
            "Send priority fee in lamports (e.g., 500000 for 0.0005 SOL).",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "settings:gas_fee":
        context.user_data["awaiting"] = "gas_fee"
        await query.edit_message_text(
            "*Set Gas Fee*\n\nEnter gas fee in SOL (e.g., 0.001):\n\nMinimum: 0.001 SOL",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "settings:tip":
        context.user_data["awaiting"] = "tip_amount"
        await query.edit_message_text(
            "*Set Tip Amount*\n\nEnter tip in lamports (e.g., 100000):\n\nHigher tips = faster inclusion.\nRecommended: 10000-500000 lamports",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data == "snipe:ticker":
        context.user_data["awaiting"] = "snipe_ticker"
        await query.edit_message_text(
            "Send ticker and SOL amount. Format: <TICKER> <amount_sol>",
            reply_markup=menus.snipe_menu(),
        )
        return

    if data == "snipe:wallet":
        context.user_data["awaiting"] = "snipe_wallet_address"
        await query.edit_message_text(
            "*Copy Wallet Trades*\n\nPaste the wallet address you want to copy:",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    # New buy/sell flow with selection + execute
    if data.startswith("buy:select:"):
        _, _, ca, amount_str = data.split(":")
        amount = float(amount_str)
        user_settings = STORE.get_settings(user_id)

        # If confirm_trades is ON, show menu with BUY button (selected amount shown)
        if user_settings.confirm_trades:
            await show_buy_menu(query, user_id, ca, context, selected_amount=amount)
        else:
            # If confirm_trades is OFF, execute immediately
            await execute_buy_from_callback(query, context, ca=ca, amount=amount)
        return

    if data.startswith("buy:execute:"):
        _, _, ca, amount_str = data.split(":")
        amount = float(amount_str)
        await execute_buy_from_callback(query, context, ca=ca, amount=amount, skip_confirm=True)
        return

    if data.startswith("sell:select:"):
        _, _, ca, pct_str = data.split(":")
        pct = float(pct_str)
        user_settings = STORE.get_settings(user_id)

        # Get token data from context
        token_balance = context.user_data.get("sell_token_balance", 0)
        current_value = context.user_data.get("sell_current_value", 0)

        # If confirm_trades is ON, show menu with SELL button
        if user_settings.confirm_trades:
            await query.edit_message_text(
                f"*Sell Token*\n\nCA: `{ca}`\n\nSelected: **{pct:.0f}%**\n\nClick SELL button to execute.",
                parse_mode="Markdown",
                reply_markup=menus.sell_menu(ca, user_settings, selected_percent=pct, token_balance=token_balance, current_value=current_value)
            )
        else:
            # If confirm_trades is OFF, execute immediately
            await execute_sell(query.message.chat_id, user_id, context, ca, pct)
        return

    if data.startswith("quick_sell:"):
        # Redirect to unified sell menu instead of executing directly
        _, ca, _ = data.split(":")
        await show_sell_menu(query, user_id, ca, context)
        return

    if data.startswith("sell:execute:"):
        _, _, ca, pct_str = data.split(":")
        pct = float(pct_str)
        await execute_sell(query.message.chat_id, user_id, context, ca, pct, skip_confirm=True)
        return

    if data.startswith("sell:custom:"):
        ca = data.split(":", 2)[2]
        context.user_data["awaiting"] = "sell_custom_percent"
        context.user_data["sell_custom_ca"] = ca
        await query.edit_message_text(
            f"*Custom Sell Percentage*\n\nCA: `{ca}`\n\nEnter the percentage you want to sell (1-100):",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data.startswith("sell:refresh:"):
        ca = data.split(":", 2)[2]
        # Use unified sell menu function (refreshes automatically)
        await show_sell_menu(query, user_id, ca, context)
        return

    # Legacy buy/sell handlers (for backward compatibility)
    if data.startswith("trade:buy:"):
        _, _, ca, amount_str = data.split(":")
        amount = float(amount_str)
        await execute_buy_from_callback(query, context, ca=ca, amount=amount)
        return

    if data.startswith("trade:sell:"):
        _, _, ca, pct_str = data.split(":")
        pct = float(pct_str)
        await execute_sell(query.message.chat_id, user_id, context, ca, pct)
        return

    if data.startswith("confirm_buy:"):
        _, ca, amount_str = data.split(":")
        amount = float(amount_str)
        await execute_buy_confirmed(query, context, ca=ca, amount=amount)
        return

    if data.startswith("confirm_sell:"):
        _, ca, pct_str = data.split(":")
        pct = float(pct_str)
        await execute_sell_confirmed(query.message.chat_id, user_id, context, ca, pct)
        return

    if data.startswith("trade:buy_custom:"):
        _, _, ca = data.split(":", 2)
        context.user_data["awaiting"] = "custom_buy"
        context.user_data["custom_buy_ca"] = ca

        # Get SOL balance
        active_wallet = STORE.get_active_wallet(user_id)
        balance_str = ""
        if active_wallet and ENV.helius_rpc_url:
            try:
                balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
                balance_str = f"\n💰 Available: `{balance:.4f}` SOL"
            except Exception as e:
                logger.warning(f"Failed to get SOL balance for buy menu: {e}")
                balance_str = "\n💰 Available: -- SOL (error fetching)"

        await query.edit_message_text(
            f"💵 *Enter Custom Amount*\n\n"
            f"CA: `{ca[:8]}...`{balance_str}\n\n"
            f"Min: `{MIN_TRADE_SOL}` SOL | Max: `{MAX_TRADE_SOL}` SOL\n\n"
            f"_Send amount as message (e.g., 0.5 or .5)_",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data.startswith("trade:limit:"):
        _, _, ca = data.split(":", 2)
        context.user_data["awaiting"] = "limit_order"
        context.user_data["limit_order_ca"] = ca
        await query.edit_message_text(
            f"Set limit order for:\nCA: `{ca}`\n\n"
            f"Format: <target_price_sol> <sell_percent>\n"
            f"Example: 0.001 50 (sell 50% when price hits 0.001 SOL)",
            parse_mode="Markdown",
            reply_markup=menus.main_menu(),
        )
        return

    if data.startswith("trade:stop_loss:"):
        _, _, ca = data.split(":", 2)
        context.user_data["awaiting"] = "stop_loss"
        context.user_data["stop_loss_ca"] = ca
        await query.edit_message_text(
            f"*Set Stop Loss*\n\n"
            f"CA: `{ca}`\n\n"
            f"Format: <trigger_price_sol> <sell_percent>\n"
            f"Example: 0.0005 100 (sell 100% when price drops to 0.0005 SOL)",
            parse_mode="Markdown",
            reply_markup=menus.cancel_button(),
        )
        return

    if data.startswith("trade:trailing:"):
        _, _, ca = data.split(":", 2)
        context.user_data["awaiting"] = "trailing_stop"
        context.user_data["trailing_stop_ca"] = ca
        await query.edit_message_text(
            f"*Set Trailing Stop*\n\n"
            f"CA: `{ca}`\n\n"
            f"Format: <trail_percent> <sell_percent>\n"
            f"Example: 20 100 (sell 100% if price drops 20% from peak)",
            parse_mode="Markdown",
            reply_markup=menus.back_button(),
        )
        return

    if data.startswith("trade:dca:"):
        _, _, ca = data.split(":", 2)
        context.user_data["awaiting"] = "dca_order"
        context.user_data["dca_ca"] = ca
        await query.edit_message_text(
            f"*DCA Buy Setup*\n\n"
            f"CA: `{ca}`\n\n"
            f"Format: <total_sol> <num_orders> <interval_minutes>\n"
            f"Example: 1.0 5 10 (buy 1 SOL total across 5 orders, 10 min apart)",
            parse_mode="Markdown",
            reply_markup=menus.back_button(),
        )
        return

    if data.startswith("security:check:"):
        _, _, ca = data.split(":", 2)
        if not ENV.helius_rpc_url:
            await query.edit_message_text(
                "RPC not configured for security check.",
                reply_markup=menus.buy_menu(ca, settings),
            )
            return
        await query.edit_message_text(
            f"Analyzing token security...\n\nCA: `{ca}`",
            parse_mode="Markdown",
        )
        try:
            report = await analyze_token_security(ENV.helius_rpc_url, ca)
            await query.message.reply_text(
                report.to_message(),
                parse_mode="Markdown",
                reply_markup=menus.buy_menu(ca, settings),
            )
        except Exception as e:
            await query.message.reply_text(
                f"Security check failed: {e}",
                reply_markup=menus.buy_menu(ca, settings),
            )
        return

    if data.startswith("explorer:token:"):
        _, _, ca = data.split(":", 2)
        solscan_url = f"https://solscan.io/token/{ca}"
        await query.answer(f"Opening Solscan...", show_alert=False)
        await query.message.reply_text(
            f"*View on Explorer*\n\n`{ca}`\n\n[Open on Solscan]({solscan_url})",
            parse_mode="Markdown",
            disable_web_page_preview=True
        )
        return

    if data.startswith("holdings:select:"):
        _, _, mint = data.split(":", 2)
        await query.edit_message_text(
            f"Selected token:\n`{mint}`\n\nChoose action:",
            parse_mode="Markdown",
            reply_markup=menus.trade_menu(mint, settings),
        )
        return

    if data == "snipe:cancel":
        if not settings.snipes:
            await query.edit_message_text(
                "No active snipes to cancel.", reply_markup=menus.snipe_menu()
            )
        else:
            context.user_data["awaiting"] = "cancel_snipe"
            lines = [f"{idx+1}. {job.ca}" for idx, job in enumerate(settings.snipes)]
            await query.edit_message_text(
                "Enter snipe number to cancel:\n\n" + "\n".join(lines),
                reply_markup=menus.snipe_menu(),
            )
        return

    if data.startswith("limit:cancel:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        if 0 <= idx < len(settings.limit_orders):
            removed = settings.limit_orders.pop(idx)
            repo.save_user(user_id, settings)
            await query.edit_message_text(
                f"❌ Cancelled limit order for {removed.ca[:8]}...",
                reply_markup=menus.limit_orders_menu(settings),
            )
        else:
            await query.edit_message_text(
                "Invalid order index.", reply_markup=menus.main_menu()
            )
        return

    if data.startswith("order:cancel_tp:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        if 0 <= idx < len(settings.limit_orders):
            removed = settings.limit_orders.pop(idx)
            repo.save_user(user_id, settings)
            await query.edit_message_text(
                f"Cancelled take profit for `{removed.ca[:8]}...`",
                parse_mode="Markdown",
                reply_markup=menus.active_orders_menu(settings),
            )
        return

    if data.startswith("order:cancel_sl:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        if 0 <= idx < len(settings.stop_loss_orders):
            removed = settings.stop_loss_orders.pop(idx)
            repo.save_user(user_id, settings)
            await query.edit_message_text(
                f"Cancelled stop loss for `{removed.ca[:8]}...`",
                parse_mode="Markdown",
                reply_markup=menus.active_orders_menu(settings),
            )
        return

    if data.startswith("order:cancel_trail:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        if 0 <= idx < len(settings.trailing_stops):
            removed = settings.trailing_stops.pop(idx)
            repo.save_user(user_id, settings)
            await query.edit_message_text(
                f"Cancelled trailing stop for `{removed.ca[:8]}...`",
                parse_mode="Markdown",
                reply_markup=menus.active_orders_menu(settings),
            )
        return

    if data.startswith("order:cancel_dca:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        if 0 <= idx < len(settings.dca_orders):
            removed = settings.dca_orders.pop(idx)
            repo.save_user(user_id, settings)
            await query.edit_message_text(
                f"Cancelled DCA for `{removed.ca[:8]}...`\n"
                f"Executed {removed.orders_executed}/{removed.num_orders} orders",
                parse_mode="Markdown",
                reply_markup=menus.active_orders_menu(settings),
            )
        return

    if data == "noop":
        # Do nothing (placeholder button)
        return

    if data == "snipe:ca":
        context.user_data["awaiting"] = "snipe_ca"
        await query.edit_message_text(
            "Send the CA and SOL amount to snipe when tradeable.\nFormat: <CA> <amount_sol>",
            reply_markup=menus.snipe_menu(),
        )
        return

    if data == "snipe:migration":
        context.user_data["awaiting"] = "migration_snipe"
        await query.edit_message_text(
            "*Migration Snipe*\n\n"
            "Auto-buy when token migrates from Pump.fun to Raydium.\n\n"
            "Send the Pump.fun token CA and SOL amount.\n"
            "Format: <CA> <amount_sol>\n\n"
            "Example: 7xKXt...abc 0.5",
            parse_mode="Markdown",
            reply_markup=menus.back_button(),
        )
        return

    if data == "snipe:dev_wallet":
        context.user_data["awaiting"] = "dev_wallet_snipe"
        await query.edit_message_text(
            "*Dev Wallet Launch Snipe*\n\n"
            "Auto-buy when a dev wallet deploys a new token.\n\n"
            "Send the dev wallet address and SOL amount.\n"
            "Format: <wallet_address> <amount_sol>\n\n"
            "Example: DYw8j...xyz 0.5",
            parse_mode="Markdown",
            reply_markup=menus.back_button(),
        )
        return

    # Copy Trade handlers
    if data == "copy:wallet":
        context.user_data["awaiting"] = "copy_wallet_address"
        await query.edit_message_text(
            "*Copy Wallet*\n\n"
            "Enter the wallet address and SOL amount per trade.\n\n"
            "Format: <wallet_address> <amount_sol>\n\n"
            "Example: ABC123...xyz 0.5",
            parse_mode="Markdown",
            reply_markup=menus.back_button(),
        )
        return

    if data == "copy:active":
        if not settings.wallet_snipes:
            msg = "*Active Copies*\n\nNo active wallet copies."
        else:
            lines = ["*Active Copies*\n"]
            for idx, ws in enumerate(settings.wallet_snipes):
                lines.append(f"{idx+1}. `{ws.wallet[:12]}...`\n   Amount: `{ws.amount_sol}` SOL")
            msg = "\n".join(lines)
        await query.edit_message_text(
            msg,
            parse_mode="Markdown",
            reply_markup=menus.copy_trade_menu(),
        )
        return

    if data == "copy:stop_all":
        count = len(settings.wallet_snipes)
        settings.wallet_snipes.clear()
        repo.save_user(user_id, settings)
        await query.edit_message_text(
            f"Stopped copying `{count}` wallets.",
            parse_mode="Markdown",
            reply_markup=menus.copy_trade_menu(),
        )
        return

    if data == "snipe:active":
        lines = []
        # CA snipes
        if settings.snipes:
            lines.append("*CA Snipes:*")
            for idx, job in enumerate(settings.snipes):
                lines.append(f"  {idx+1}. `{job.ca[:12]}...` @ `{job.amount_sol}` SOL")
        # Ticker snipes
        if settings.ticker_snipes:
            lines.append("\n*Ticker Snipes:*")
            for idx, ts in enumerate(settings.ticker_snipes):
                lines.append(f"  {idx+1}. ${ts.ticker.upper()} @ `{ts.amount_sol}` SOL")
        # Wallet snipes
        if settings.wallet_snipes:
            lines.append("\n*Wallet Copies:*")
            for idx, ws in enumerate(settings.wallet_snipes):
                lines.append(f"  {idx+1}. `{ws.wallet[:12]}...` @ `{ws.amount_sol}` SOL")
        # Migration snipes
        if settings.migration_snipes:
            lines.append("\n*Migration Snipes:*")
            for idx, ms in enumerate(settings.migration_snipes):
                lines.append(f"  {idx+1}. `{ms.ca[:12]}...` @ `{ms.amount_sol}` SOL")
        # Dev wallet snipes
        if settings.dev_wallet_snipes:
            lines.append("\n*Dev Wallet Snipes:*")
            for idx, ds in enumerate(settings.dev_wallet_snipes):
                lines.append(f"  {idx+1}. `{ds.dev_wallet[:12]}...` @ `{ds.amount_sol}` SOL")

        if not lines:
            msg = "*Active Snipes*\n\nNo active snipes."
        else:
            msg = "*Active Snipes*\n\n" + "\n".join(lines)
        await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=menus.snipe_menu())
        return

    if data == "wallets:create":
        new_wallet = generate_wallet()
        settings.wallets.append(new_wallet)
        settings.active_wallet_idx = len(settings.wallets) - 1
        repo.save_user(user_id, settings)
        await query.edit_message_text(
            f"*Wallet Created*\n\n"
            f"Public Key:\n`{new_wallet.public_key}`\n\n"
            f"*Important:* Fund this wallet with SOL before trading.\n"
            f"This is now your active wallet.",
            parse_mode="Markdown",
            reply_markup=menus.wallets_menu(settings),
        )
        return

    if data == "wallets:import":
        context.user_data["awaiting"] = "wallet_import"
        await query.edit_message_text(
            "Send the base58 private key to import.\n"
            "We will encrypt it using ENCRYPTION_KEY if provided.",
            reply_markup=menus.wallets_menu(settings),
        )
        return

    if data.startswith("wallets:set:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        chosen = STORE.set_active_wallet(user_id, idx)
        msg = (
            f"⭐ Active wallet set to {chosen.public_key}"
            if chosen
            else "Could not set wallet (index out of range)."
        )
        repo.save_user(user_id, STORE.get_settings(user_id))
        await query.edit_message_text(
            msg, reply_markup=menus.wallets_menu(STORE.get_settings(user_id))
        )
        return

    if data.startswith("wallets:delete:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        settings = STORE.get_settings(user_id)

        # First click: Ask for confirmation
        if 0 <= idx < len(settings.wallets):
            wallet_addr = settings.wallets[idx].public_key
            is_active = (idx == settings.active_wallet_idx)

            # Create confirmation buttons
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            confirm_buttons = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "⚠️ Confirm Delete",
                        callback_data=f"wallets:delete_confirm:{idx}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "❌ Cancel",
                        callback_data="nav:wallets"
                    )
                ]
            ])

            msg = (
                f"⚠️ **Delete Wallet?**\n\n"
                f"Address:\n`{wallet_addr[:8]}...{wallet_addr[-8:]}`\n\n"
            )
            if is_active:
                msg += "**This is your ACTIVE wallet!**\n\n"
            msg += "This action cannot be undone.\nTap 'Confirm Delete' to proceed."

            await query.edit_message_text(
                msg,
                parse_mode="Markdown",
                reply_markup=confirm_buttons
            )
        else:
            await query.edit_message_text(
                "❌ Invalid wallet index.",
                reply_markup=menus.wallets_menu(settings)
            )
        return

    if data.startswith("wallets:delete_confirm:"):
        _, _, idx_str = data.split(":")
        idx = int(idx_str)
        settings = STORE.get_settings(user_id)

        # Second click: Actually delete
        if 0 <= idx < len(settings.wallets):
            wallet_addr = settings.wallets[idx].public_key
            success = STORE.delete_wallet(user_id, idx)

            if success:
                updated_settings = STORE.get_settings(user_id)
                msg = f"✅ Wallet deleted:\n`{wallet_addr[:8]}...{wallet_addr[-8:]}`"
                if not updated_settings.wallets:
                    msg += "\n\n⚠️ No wallets remaining. Create or import a wallet to start trading."
                await query.edit_message_text(
                    msg,
                    parse_mode="Markdown",
                    reply_markup=menus.wallets_menu(updated_settings)
                )
            else:
                await query.edit_message_text(
                    "❌ Failed to delete wallet.",
                    reply_markup=menus.wallets_menu(settings)
                )
        else:
            await query.edit_message_text(
                "❌ Invalid wallet index.",
                reply_markup=menus.wallets_menu(settings)
            )
        return

    if data == "wallets:export":
        active_wallet = STORE.get_active_wallet(user_id)
        if not active_wallet:
            await query.edit_message_text(
                "No active wallet to export.",
                reply_markup=menus.wallets_menu(settings),
            )
            return
        # Show private key (encrypted, user must decrypt)
        secret = active_wallet.reveal_secret()
        await query.message.reply_text(
            f"*Export Private Key*\n\n"
            f"Public Key:\n`{active_wallet.public_key}`\n\n"
            f"Private Key (base58):\n`{secret}`\n\n"
            f"⚠️ **NEVER SHARE THIS KEY!** ⚠️\n"
            f"Anyone with this key has FULL ACCESS to your funds.\n\n"
            f"You can import this key into Phantom, Solflare, or other Solana wallets.",
            parse_mode="Markdown",
            reply_markup=menus.wallets_menu(settings),
        )
        return

    if data == "wallets:balance":
        active_wallet = STORE.get_active_wallet(user_id)
        if not active_wallet:
            await query.edit_message_text(
                "No active wallet.",
                reply_markup=menus.wallets_menu(settings),
            )
            return
        if not ENV.helius_rpc_url:
            await query.edit_message_text(
                "RPC not configured.",
                reply_markup=menus.wallets_menu(settings),
            )
            return
        try:
            # Get SOL balance
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    ENV.helius_rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "getBalance",
                        "params": [active_wallet.public_key]
                    }
                )
                data_resp = resp.json()
                if "result" in data_resp and "value" in data_resp["result"]:
                    lamports = data_resp["result"]["value"]
                    sol_balance = lamports / 1_000_000_000
                    await query.edit_message_text(
                        f"*Wallet Balance*\n\n"
                        f"Address:\n`{active_wallet.public_key}`\n\n"
                        f"Balance: `{sol_balance:.6f}` SOL",
                        parse_mode="Markdown",
                        reply_markup=menus.wallets_menu(settings),
                    )
                else:
                    await query.edit_message_text(
                        "Failed to fetch balance.",
                        reply_markup=menus.wallets_menu(settings),
                    )
        except Exception as e:
            await query.edit_message_text(
                f"Error fetching balance: {e}",
                reply_markup=menus.wallets_menu(settings),
            )
        return

    if data == "wallets:withdraw":
        active_wallet = STORE.get_active_wallet(user_id)
        if not active_wallet:
            await query.edit_message_text(
                "No active wallet.",
                reply_markup=menus.wallets_menu(settings),
            )
            return
        context.user_data["awaiting"] = "withdraw_sol"
        await query.edit_message_text(
            "*Withdraw SOL*\n\n"
            f"Active wallet:\n`{active_wallet.public_key}`\n\n"
            "Send withdrawal details in format:\n"
            "`<recipient_address> <amount_sol>`\n\n"
            "Example:\n"
            "`DLoCK...Mh1n 1.5`\n\n"
            "⚠️ **Double-check the address!** Transactions are irreversible.",
            parse_mode="Markdown",
            reply_markup=menus.back_button(),
        )
        return

    if data == "wallets:reload":
        # Force reload from database (fixes lazy-loading issues)
        await query.edit_message_text("🔄 Reloading wallets from database...", parse_mode="Markdown")

        # Reset the lazy load flag and force reload
        STORE._loaded = False
        STORE._ensure_loaded()

        # Get fresh settings
        settings = STORE.get_settings(user_id)

        # Fetch balance for active wallet
        balance_msg = ""
        active_wallet = STORE.get_active_wallet(user_id)
        if active_wallet and ENV.helius_rpc_url:
            try:
                sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
                balance_msg = f"\n\n*Balance:* `{sol_balance:.4f}` SOL"
            except Exception as e:
                logger.warning("Failed to fetch wallet balance: %s", e)
                balance_msg = "\n\nCould not fetch balance"

        # Build wallet list
        wallet_list = []
        for idx, w in enumerate(settings.wallets):
            prefix = "🟢" if idx == settings.active_wallet_idx else "⚪"
            wallet_list.append(f"{prefix} `{w.public_key}`")

        wallets_text = "\n".join(wallet_list) if wallet_list else "No wallets found"

        await query.edit_message_text(
            f"✅ *Wallets Reloaded!*\n\n{wallets_text}{balance_msg}\n\n"
            f"Found {len(settings.wallets)} wallet(s) in database.",
            parse_mode="Markdown",
            reply_markup=menus.wallets_menu(settings),
        )
        return

    await query.edit_message_text("Unhandled action.", reply_markup=menus.main_menu())


async def handle_text(update: Update, context: CallbackContext) -> None:
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)
    text = update.message.text.strip()

    awaiting = context.user_data.get("awaiting")
    if awaiting:
        await handle_user_input(update, context, awaiting, text)
        context.user_data.pop("awaiting", None)
        return

    if is_solana_address(text):
        if settings.auto_buy_enabled:
            # Check rate limit for auto-buy
            is_allowed, wait_time = check_rate_limit(user_id)
            if not is_allowed:
                await update.message.reply_text(
                    f"⏳ Rate limited. Wait {wait_time:.1f}s before next trade.",
                    reply_markup=menus.main_menu(),
                )
                return
            await simulate_buy(update, context, ca=text, amount=settings.auto_buy_amount)
        else:
            # Show unified buy menu with token info
            await show_buy_menu(update.message, user_id, text, context, is_edit=False)
        return

    await update.message.reply_text(
        f"*{ENV.bot_name}*\n\nPaste a contract address to trade.",
        parse_mode="Markdown",
        reply_markup=menus.main_menu(),
    )


async def handle_user_input(
    update: Update, context: CallbackContext, awaiting: str, text: str
) -> None:
    user_id = update.effective_user.id
    settings = STORE.get_settings(user_id)
    amount = parse_amount(text)

    if awaiting == "auto_amount":
        if amount is None:
            await update.message.reply_text("Could not parse amount. Try again.")
            return
        STORE.set_auto_buy_amount(user_id, amount)
        repo.save_user(user_id, STORE.get_settings(user_id))
        await update.message.reply_text(
            f"Auto-Buy amount set to {amount} SOL.",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if awaiting == "slippage":
        if amount is None:
            await update.message.reply_text("Could not parse slippage. Try again.")
            return
        STORE.set_slippage(user_id, amount)
        repo.save_user(user_id, STORE.get_settings(user_id))
        await update.message.reply_text(
            f"Slippage set to {amount}%.", reply_markup=menus.settings_menu(settings)
        )
        return

    if awaiting == "wallet_import":
        try:
            wallet = import_wallet_from_base58(text.strip())
            settings = STORE.add_wallet(user_id, wallet)
            repo.save_user(user_id, settings)
            await update.message.reply_text(
                "✅ Wallet imported.\n"
                f"Public: `{wallet.public_key}`\n"
                "Saved as active wallet.",
                parse_mode="Markdown",
                reply_markup=menus.wallets_menu(settings),
            )
        except Exception as exc:  # pylint: disable=broad-except
            await update.message.reply_text(f"Import failed: {exc}")
        return

    if awaiting == "withdraw_sol":
        parts = text.split()
        if len(parts) != 2:
            await update.message.reply_text(
                "Invalid format. Use:\n`<recipient_address> <amount_sol>`\n\nExample:\n`DLoCK...Mh1n 1.5`",
                parse_mode="Markdown",
            )
            return

        recipient_address = parts[0].strip()
        amount_str = parts[1].strip()

        # Validate amount
        try:
            amount_sol = float(amount_str)
            if amount_sol <= 0:
                await update.message.reply_text("Amount must be greater than 0.")
                return
        except ValueError:
            await update.message.reply_text("Invalid amount. Enter a number like 1.5")
            return

        # Validate address (basic check)
        if len(recipient_address) < 32 or len(recipient_address) > 44:
            await update.message.reply_text("Invalid Solana address. Check the address and try again.")
            return

        active_wallet = STORE.get_active_wallet(user_id)
        if not active_wallet:
            await update.message.reply_text("No active wallet.", reply_markup=menus.main_menu())
            return

        if not ENV.helius_rpc_url:
            await update.message.reply_text("RPC not configured.", reply_markup=menus.main_menu())
            return

        # Show confirmation
        await update.message.reply_text(
            f"*Withdrawing SOL*\n\n"
            f"From: `{active_wallet.public_key}`\n"
            f"To: `{recipient_address}`\n"
            f"Amount: `{amount_sol}` SOL\n\n"
            f"⏳ Processing transaction...",
            parse_mode="Markdown",
        )

        try:
            from trading.jupiter import transfer_sol

            sig = await transfer_sol(
                rpc_url=ENV.helius_rpc_url,
                from_secret=active_wallet.reveal_secret(),
                to_address=recipient_address,
                amount_sol=amount_sol,
            )

            if sig:
                await update.message.reply_text(
                    f"✅ *Withdrawal Successful!*\n\n"
                    f"Amount: `{amount_sol}` SOL\n"
                    f"To: `{recipient_address}`\n\n"
                    f"Signature:\n`{sig}`\n\n"
                    f"View on Solscan:\nhttps://solscan.io/tx/{sig}",
                    parse_mode="Markdown",
                    reply_markup=menus.main_menu(),
                )
            else:
                await update.message.reply_text(
                    "❌ Withdrawal failed. Check your balance and try again.",
                    reply_markup=menus.main_menu(),
                )
        except Exception as exc:
            await update.message.reply_text(
                f"❌ Withdrawal error: {exc}",
                reply_markup=menus.main_menu(),
            )
        return

    if awaiting == "snipe_ca":
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <CA> <amount_sol>")
            return
        ca, amt_str = parts[0], parts[1]
        amount = parse_amount(amt_str)
        if not is_solana_address(ca) or amount is None:
            await update.message.reply_text("Invalid input. Format: <CA> <amount_sol>")
            return
        STORE.add_snipe(user_id, ca, amount)
        repo.save_user(user_id, STORE.get_settings(user_id))
        await update.message.reply_text(
            f"🎯 Snipe set for {ca} at {amount} SOL.\nWe'll buy when tradeable.",
            reply_markup=menus.snipe_menu(),
        )
        return

    if awaiting == "snipe_ticker":
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <TICKER> <amount_sol>")
            return
        ticker, amt_str = parts[0], parts[1]
        amount = parse_amount(amt_str)
        if amount is None:
            await update.message.reply_text("Could not parse amount.")
            return
        STORE.add_ticker_snipe(user_id, ticker, amount)
        TICKER_MONITOR.add_ticker_snipe(ticker, user_id, amount)  # Add to live monitor
        repo.save_user(user_id, STORE.get_settings(user_id))
        await update.message.reply_text(
            f"🎯 Ticker snipe ACTIVE!\n\n"
            f"Watching for: ${ticker.upper()}\n"
            f"Buy amount: {amount} SOL\n\n"
            f"Will auto-buy when new token with this ticker launches.",
            reply_markup=menus.snipe_menu(),
        )
        return

    if awaiting == "migration_snipe":
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <CA> <amount_sol>")
            return
        ca, amt_str = parts[0], parts[1]
        amount = parse_amount(amt_str)
        if not is_solana_address(ca) or amount is None:
            await update.message.reply_text("Invalid input. Format: <CA> <amount_sol>")
            return
        STORE.add_migration_snipe(user_id, ca, amount)
        repo.save_user(user_id, STORE.get_settings(user_id))
        await update.message.reply_text(
            f"*Migration Snipe Set*\n\n"
            f"Token: `{ca}`\n"
            f"Amount: `{amount}` SOL\n\n"
            f"Will auto-buy when this token migrates to Raydium.",
            parse_mode="Markdown",
            reply_markup=menus.snipe_menu(),
        )
        return

    if awaiting == "dev_wallet_snipe":
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <wallet_address> <amount_sol>")
            return
        wallet, amt_str = parts[0], parts[1]
        amount = parse_amount(amt_str)
        if not is_solana_address(wallet) or amount is None:
            await update.message.reply_text("Invalid input. Format: <wallet_address> <amount_sol>")
            return
        STORE.add_dev_wallet_snipe(user_id, wallet, amount)
        repo.save_user(user_id, STORE.get_settings(user_id))
        await update.message.reply_text(
            f"*Dev Wallet Snipe Set*\n\n"
            f"Watching: `{wallet}`\n"
            f"Amount: `{amount}` SOL\n\n"
            f"Will auto-buy when this dev deploys a new token.",
            parse_mode="Markdown",
            reply_markup=menus.snipe_menu(),
        )
        return

    if awaiting == "copy_wallet_address":
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <wallet_address> <amount_sol>")
            return
        wallet, amt_str = parts[0], parts[1]
        amount = parse_amount(amt_str)
        if not is_solana_address(wallet) or amount is None:
            await update.message.reply_text("Invalid input. Format: <wallet_address> <amount_sol>")
            return
        STORE.add_wallet_snipe(user_id, wallet, amount)
        WALLET_MONITOR.add_wallet_snipe(wallet, user_id, amount)
        repo.save_user(user_id, STORE.get_settings(user_id))
        await update.message.reply_text(
            f"*Copy Trading Active*\n\n"
            f"Copying: `{wallet}`\n"
            f"Amount per trade: `{amount}` SOL\n\n"
            f"Will auto-buy when this wallet buys new tokens.",
            parse_mode="Markdown",
            reply_markup=menus.copy_trade_menu(),
        )
        return

    if awaiting == "snipe_wallet_address":
        wallet = text.strip()
        if not is_solana_address(wallet):
            await update.message.reply_text(
                "Invalid wallet address. Please paste a valid Solana address.",
                reply_markup=menus.back_button(),
            )
            return
        context.user_data["snipe_wallet_target"] = wallet
        context.user_data["awaiting"] = "snipe_wallet_amount"
        await update.message.reply_text(
            f"*Wallet:* `{wallet}`\n\nNow enter the SOL amount to buy with:",
            parse_mode="Markdown",
            reply_markup=menus.back_button(),
        )
        return

    if awaiting == "snipe_wallet_amount":
        amount = parse_amount(text)
        if amount is None:
            await update.message.reply_text("Invalid amount. Enter a number (e.g., 0.5).")
            return
        wallet = context.user_data.get("snipe_wallet_target", "")
        if not wallet:
            await update.message.reply_text("Error: wallet not found. Start over.")
            return
        STORE.add_wallet_snipe(user_id, wallet, amount)
        WALLET_MONITOR.add_wallet_snipe(wallet, user_id, amount)
        repo.save_user(user_id, STORE.get_settings(user_id))
        context.user_data.pop("snipe_wallet_target", None)
        await update.message.reply_text(
            f"*Wallet Copy Active*\n\n"
            f"Watching: `{wallet}`\n"
            f"Buy amount: `{amount}` SOL\n\n"
            f"Will auto-buy when this wallet trades new tokens.",
            parse_mode="Markdown",
            reply_markup=menus.snipe_menu(),
        )
        return

    if awaiting == "buy_ca":
        # User pasted a CA or ticker for buying
        text = text.strip()
        if is_solana_address(text):
            # It's a contract address, show unified buy menu
            await show_buy_menu(update.message, user_id, text, context, is_edit=False)
        else:
            # Treat as ticker - search for it
            await update.message.reply_text(
                f"Searching for ticker: {text.upper()}...",
                reply_markup=menus.back_button(),
            )
            # TODO: Implement ticker search and show buy menu
        return

    if awaiting == "gas_fee":
        amount = parse_amount(text)
        if amount is None or amount < 0.001:
            await update.message.reply_text("Invalid amount. Minimum gas fee is 0.001 SOL.")
            return
        # Convert SOL to lamports
        lamports = int(amount * 1_000_000_000)
        settings.priority_fee_lamports = lamports
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"*Gas Fee Updated*\n\nSet to: `{amount}` SOL ({lamports} lamports)",
            parse_mode="Markdown",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if awaiting == "tip_amount":
        amt = parse_amount(text)
        if amt is None or amt <= 0:
            await update.message.reply_text("Invalid amount. Enter lamports (e.g., 100000).")
            return
        settings.priority_fee_lamports = int(amt)
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"*Tip Updated*\n\nSet to: `{int(amt)}` lamports",
            parse_mode="Markdown",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if awaiting == "buy_slippage":
        amount = parse_amount(text)
        if amount is None or amount <= 0 or amount > 100:
            await update.message.reply_text("Invalid slippage. Enter 0.1-100%.")
            return
        settings.buy_slippage = amount
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"*Buy Slippage Updated*\n\nSet to: `{amount}%`",
            parse_mode="Markdown",
            reply_markup=menus.buy_settings_menu(settings),
        )
        return

    if awaiting == "sell_slippage":
        amount = parse_amount(text)
        if amount is None or amount <= 0 or amount > 100:
            await update.message.reply_text("Invalid slippage. Enter 0.1-100%.")
            return
        settings.sell_slippage = amount
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"*Sell Slippage Updated*\n\nSet to: `{amount}%`",
            parse_mode="Markdown",
            reply_markup=menus.sell_settings_menu(settings),
        )
        return

    if awaiting == "buy_preset_value":
        amount = parse_amount(text)
        idx = context.user_data.get("preset_index", 0)
        if amount is None or amount <= 0:
            await update.message.reply_text("Invalid amount. Enter SOL amount (e.g., 0.5).")
            return
        settings.buy_presets[idx] = amount
        repo.save_user(user_id, settings)
        context.user_data.pop("preset_index", None)
        await update.message.reply_text(
            f"*Buy Preset #{idx+1} Updated*\n\nSet to: `{amount}` SOL",
            parse_mode="Markdown",
            reply_markup=menus.buy_settings_menu(settings),
        )
        return

    if awaiting == "sell_preset_value":
        amount = parse_amount(text)
        idx = context.user_data.get("preset_index", 0)
        if amount is None or amount <= 0 or amount > 100:
            await update.message.reply_text("Invalid percent. Enter 1-100%.")
            return
        settings.sell_presets[idx] = amount
        repo.save_user(user_id, settings)
        context.user_data.pop("preset_index", None)
        await update.message.reply_text(
            f"*Sell Preset #{idx+1} Updated*\n\nSet to: `{amount}%`",
            parse_mode="Markdown",
            reply_markup=menus.sell_settings_menu(settings),
        )
        return

    if awaiting == "buy_add_preset":
        amount = parse_amount(text)
        if amount is None or amount <= 0:
            await update.message.reply_text("Invalid amount. Enter SOL amount (e.g., 0.5).")
            return
        settings.buy_presets.append(amount)
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"*Buy Preset Added*\n\nAdded: `{amount}` SOL\n\nTotal presets: {len(settings.buy_presets)}",
            parse_mode="Markdown",
            reply_markup=menus.buy_settings_menu(settings),
        )
        return

    if awaiting == "sell_add_preset":
        amount = parse_amount(text)
        if amount is None or amount <= 0 or amount > 100:
            await update.message.reply_text("Invalid percent. Enter 1-100%.")
            return
        settings.sell_presets.append(amount)
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"*Sell Preset Added*\n\nAdded: `{amount}%`\n\nTotal presets: {len(settings.sell_presets)}",
            parse_mode="Markdown",
            reply_markup=menus.sell_settings_menu(settings),
        )
        return

    if awaiting == "referral_wallet":
        wallet_address = text.strip()
        if not is_solana_address(wallet_address):
            await update.message.reply_text(
                "Invalid Solana address. Please enter a valid wallet address.",
                reply_markup=menus.settings_menu(settings),
            )
            return

        settings.referral_payout_wallet = wallet_address
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"*Referral Payout Wallet Set*\n\n"
            f"Wallet: `{wallet_address}`\n\n"
            f"You will receive payouts every 24 hours when your pending balance reaches 0.02 SOL.\n\n"
            f"Current pending balance: `{settings.pending_referral_balance_sol:.6f}` SOL",
            parse_mode="Markdown",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if awaiting == "sell_custom_percent":
        ca = context.user_data.get("sell_custom_ca")
        if not ca:
            await update.message.reply_text("No token specified. Try again.", reply_markup=menus.main_menu())
            return

        percent = parse_amount(text)
        if percent is None or percent <= 0 or percent > 100:
            await update.message.reply_text("❌ Invalid percentage. Enter a number between 1-100.")
            return

        # Get token data from context
        token_balance = context.user_data.get("sell_token_balance", 0)
        current_value = context.user_data.get("sell_current_value", 0)

        # If confirm_trades is ON, show confirmation menu
        if settings.confirm_trades:
            await update.message.reply_text(
                f"*Sell Token*\n\nCA: `{ca}`\n\nSelected: **{percent:.1f}%**\n\nClick SELL button to execute.",
                parse_mode="Markdown",
                reply_markup=menus.sell_menu(ca, settings, selected_percent=percent, token_balance=token_balance, current_value=current_value)
            )
        else:
            # If confirm_trades is OFF, execute immediately
            await execute_sell(update.message.chat_id, user_id, context, ca, percent)

        context.user_data.pop("sell_custom_ca", None)
        return

    if awaiting == "priority_fee":
        amt = parse_amount(text)
        if amt is None:
            await update.message.reply_text("Could not parse priority fee.")
            return
        settings.priority_fee_lamports = int(amt)
        repo.save_user(user_id, settings)
        await update.message.reply_text(
            f"Priority fee set to {settings.priority_fee_lamports} lamports.",
            reply_markup=menus.settings_menu(settings),
        )
        return

    if awaiting == "custom_buy":
        ca = context.user_data.get("custom_buy_ca")
        if not ca:
            await update.message.reply_text("No CA specified. Try again.", reply_markup=menus.main_menu())
            return
        amount = parse_amount(text)
        if amount is None:
            await update.message.reply_text("❌ Could not parse amount. Try again (e.g., 0.5 or .5)")
            return
        is_valid, error_msg = validate_trade_amount(amount)
        if not is_valid:
            await update.message.reply_text(f"❌ {error_msg}")
            return

        context.user_data.pop("awaiting", None)
        context.user_data.pop("custom_buy_ca", None)

        # If confirm_trades is ON, show confirmation with selected amount
        if settings.confirm_trades:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup

            # Get balance for display
            active_wallet = STORE.get_active_wallet(user_id)
            balance_str = ""
            if active_wallet and ENV.helius_rpc_url:
                try:
                    balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
                    fee = fee_from_amount(amount)
                    required = amount + fee + 0.005  # amount + fee + rent
                    balance_str = f"\n💰 Available: `{balance:.4f}` SOL\n💸 Required: `{required:.4f}` SOL (incl. {fee:.4f} SOL fee)"
                except Exception:
                    pass

            confirm_button = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    f"✅ BUY {amount} SOL",
                    callback_data=f"confirm_buy:{ca}:{amount}"
                )
            ], [
                InlineKeyboardButton("❌ Cancel", callback_data="nav:main")
            ]])

            await update.message.reply_text(
                f"💵 *Confirm Buy*\n\n"
                f"CA: `{ca[:8]}...{ca[-4:]}`\n"
                f"Amount: **{amount} SOL**{balance_str}\n\n"
                f"_Tap button below to execute trade_",
                parse_mode="Markdown",
                reply_markup=confirm_button
            )
        else:
            # Execute immediately if confirm is OFF
            await execute_buy(update, context, ca=ca, amount=amount)
        return

    if awaiting == "limit_order":
        ca = context.user_data.get("limit_order_ca")
        if not ca:
            await update.message.reply_text("No CA specified. Try again.", reply_markup=menus.main_menu())
            return
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <target_price_sol> <sell_percent>")
            return
        target_price = parse_amount(parts[0])
        percent = parse_amount(parts[1])
        if target_price is None or percent is None:
            await update.message.reply_text("Could not parse values. Format: <price> <percent>")
            return
        if percent <= 0 or percent > 100:
            await update.message.reply_text("Percent must be between 1 and 100.")
            return
        STORE.add_limit_order(user_id, ca, target_price, percent)
        repo.save_user(user_id, STORE.get_settings(user_id))
        context.user_data.pop("limit_order_ca", None)
        await update.message.reply_text(
            f"*Take Profit Set*\n\n"
            f"CA: `{ca[:8]}...`\n"
            f"Target: `{target_price}` SOL\n"
            f"Sell: `{percent}%`\n\n"
            f"Will auto-sell when price hits target.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu(),
        )
        return

    if awaiting == "stop_loss":
        ca = context.user_data.get("stop_loss_ca")
        if not ca:
            await update.message.reply_text("No CA specified. Try again.", reply_markup=menus.main_menu())
            return
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <trigger_price_sol> <sell_percent>")
            return
        trigger_price = parse_amount(parts[0])
        percent = parse_amount(parts[1])
        if trigger_price is None or percent is None:
            await update.message.reply_text("Could not parse values. Format: <price> <percent>")
            return
        if percent <= 0 or percent > 100:
            await update.message.reply_text("Percent must be between 1 and 100.")
            return
        STORE.add_stop_loss(user_id, ca, trigger_price, percent)
        repo.save_user(user_id, STORE.get_settings(user_id))
        context.user_data.pop("stop_loss_ca", None)
        await update.message.reply_text(
            f"*Stop Loss Set*\n\n"
            f"CA: `{ca[:8]}...`\n"
            f"Trigger: `{trigger_price}` SOL\n"
            f"Sell: `{percent}%`\n\n"
            f"Will auto-sell when price drops to trigger.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu(),
        )
        return

    if awaiting == "trailing_stop":
        ca = context.user_data.get("trailing_stop_ca")
        if not ca:
            await update.message.reply_text("No CA specified. Try again.", reply_markup=menus.main_menu())
            return
        parts = text.split()
        if len(parts) < 2:
            await update.message.reply_text("Format: <trail_percent> <sell_percent>")
            return
        trail_pct = parse_amount(parts[0])
        sell_pct = parse_amount(parts[1])
        if trail_pct is None or sell_pct is None:
            await update.message.reply_text("Could not parse values. Format: <trail%> <sell%>")
            return
        if trail_pct <= 0 or trail_pct > 100:
            await update.message.reply_text("Trail percent must be between 1 and 100.")
            return
        if sell_pct <= 0 or sell_pct > 100:
            await update.message.reply_text("Sell percent must be between 1 and 100.")
            return
        # Get current price for initial peak
        current_price = 0.0
        if ENV.helius_rpc_url:
            try:
                current_price = await token_price_in_sol(ENV.helius_rpc_url, ca) or 0.0
            except Exception:
                pass
        STORE.add_trailing_stop(user_id, ca, trail_pct, current_price, sell_pct)
        repo.save_user(user_id, STORE.get_settings(user_id))
        context.user_data.pop("trailing_stop_ca", None)
        await update.message.reply_text(
            f"*Trailing Stop Set*\n\n"
            f"CA: `{ca[:8]}...`\n"
            f"Trail: `{trail_pct}%` from peak\n"
            f"Sell: `{sell_pct}%`\n"
            f"Current peak: `{current_price:.6f}` SOL\n\n"
            f"Will auto-sell if price drops {trail_pct}% from highest.",
            parse_mode="Markdown",
            reply_markup=menus.main_menu(),
        )
        return

    if awaiting == "dca_order":
        ca = context.user_data.get("dca_ca")
        if not ca:
            await update.message.reply_text("No CA specified. Try again.", reply_markup=menus.main_menu())
            return
        parts = text.split()
        if len(parts) < 3:
            await update.message.reply_text("Format: <total_sol> <num_orders> <interval_minutes>")
            return
        total_sol = parse_amount(parts[0])
        num_orders = parse_amount(parts[1])
        interval_min = parse_amount(parts[2])
        if total_sol is None or num_orders is None or interval_min is None:
            await update.message.reply_text("Could not parse values.")
            return
        num_orders = int(num_orders)
        if num_orders < 2 or num_orders > 100:
            await update.message.reply_text("Number of orders must be between 2 and 100.")
            return
        if total_sol <= 0:
            await update.message.reply_text("Total SOL must be positive.")
            return
        interval_seconds = int(interval_min * 60)
        STORE.add_dca_order(user_id, ca, total_sol, num_orders, interval_seconds)
        repo.save_user(user_id, STORE.get_settings(user_id))
        context.user_data.pop("dca_ca", None)
        amount_per = total_sol / num_orders
        await update.message.reply_text(
            f"*DCA Order Set*\n\n"
            f"CA: `{ca[:8]}...`\n"
            f"Total: `{total_sol}` SOL\n"
            f"Orders: `{num_orders}` buys\n"
            f"Amount per buy: `{amount_per:.4f}` SOL\n"
            f"Interval: `{interval_min}` minutes\n\n"
            f"First buy executing now...",
            parse_mode="Markdown",
            reply_markup=menus.main_menu(),
        )
        return

    if awaiting == "cancel_snipe":
        try:
            idx = int(text.strip()) - 1  # User enters 1-based index
            if 0 <= idx < len(settings.snipes):
                removed = settings.snipes.pop(idx)
                repo.save_user(user_id, settings)
                await update.message.reply_text(
                    f"❌ Cancelled snipe for {removed.ca}",
                    reply_markup=menus.snipe_menu(),
                )
            else:
                await update.message.reply_text("Invalid snipe number.", reply_markup=menus.snipe_menu())
        except ValueError:
            await update.message.reply_text("Enter a valid number.", reply_markup=menus.snipe_menu())
        return


async def simulate_buy(
    update: Update, context: CallbackContext, ca: str, amount: float
) -> None:
    await execute_buy(update, context, ca=ca, amount=amount)


async def send_trade_confirmation(
    chat_id: int, context: CallbackContext, ca: str, amount: float, side: str
) -> None:
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"🧾 {side.upper()} request\nCA: `{ca}`\n"
            f"Amount: {amount} SOL\n"
            "Status: queued (stub)"
        ),
        parse_mode="Markdown",
        reply_markup=menus.main_menu(),
    )


async def execute_buy(
    update: Update, context: CallbackContext, ca: str, amount: float
) -> None:
    # Validate amount first
    is_valid, error_msg = validate_trade_amount(amount)
    if not is_valid:
        await update.message.reply_text(
            f"❌ Invalid amount: {error_msg}", reply_markup=menus.main_menu()
        )
        return

    fee = fee_from_amount(amount)
    user_settings = STORE.get_settings(update.effective_user.id)
    slippage_bps = int(user_settings.buy_slippage * 100)  # Use buy-specific slippage
    priority_fee_lamports = user_settings.priority_fee_lamports
    jito_micro = ENV.jito_micro_lamports if user_settings.mev_protection else None

    if not ENV.helius_rpc_url:
        await update.message.reply_text(
            "RPC not configured. Set HELIUS_RPC_URL in .env.", reply_markup=menus.main_menu()
        )
        return
    active_wallet = STORE.get_active_wallet(update.effective_user.id)
    if not active_wallet:
        await update.message.reply_text(
            "No active wallet. Create/import in Wallets menu.", reply_markup=menus.main_menu()
        )
        return

    # Check SOL balance before attempting buy
    try:
        sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
        required_sol = amount + fee + 0.005  # Amount + fee + rent reserve
        if sol_balance < required_sol:
            await update.message.reply_text(
                f"❌ Insufficient SOL balance!\n\n"
                f"Available: {sol_balance:.4f} SOL\n"
                f"Required: {required_sol:.4f} SOL (includes {fee:.4f} SOL fee + 0.005 SOL rent)",
                reply_markup=menus.main_menu()
            )
            return
    except Exception as e:
        logger.warning("Failed to check SOL balance: %s", e)
        # Continue anyway - the transaction will fail if insufficient balance

    await update.message.reply_text(
        "⏳ Executing buy...\n"
        f"CA: `{ca}`\n"
        f"Amount: {amount} SOL",
        parse_mode="Markdown",
    )

    try:
        sig, out_amt = await buy_token(
            rpc_url=ENV.helius_rpc_url,
            rebate_wallet=get_treasury_wallet(update.effective_user.id),  # Jupiter rebates go to treasury
            trader_secret=active_wallet.reveal_secret(),
            token_mint=ca,
            amount_sol=amount,
            slippage_bps=slippage_bps,
            priority_lamports=priority_fee_lamports,
            jito_micro_lamports=jito_micro,
        )

        await update.message.reply_text(
            f"📤 Transaction sent! Signature:\n`{sig}`\n\n⏳ Waiting for confirmation...",
            parse_mode="Markdown",
        )

        # Wait for on-chain confirmation
        confirmed = await confirm_transaction(ENV.helius_rpc_url, sig, max_attempts=30)

        if confirmed:
            # Track position (est tokens)
            STORE.add_position(
                update.effective_user.id,
                Position(ca=ca, entry_sol=amount, amount_tokens=out_amt),
            )
            repo.save_user(update.effective_user.id, STORE.get_settings(update.effective_user.id))

            # Collect fee (non-blocking, best effort)
            fee_msg = ""
            treasury = get_treasury_wallet(update.effective_user.id)
            if treasury and fee > 0:
                try:
                    # Track user's total fees
                    user_settings.total_fees_paid_sol += fee
                    repo.save_user(update.effective_user.id, user_settings)

                    # Send full fee to treasury (referral is now batched)
                    fee_sig = await transfer_sol(
                        ENV.helius_rpc_url,
                        active_wallet.reveal_secret(),
                        treasury,
                        fee,
                    )
                    if fee_sig:
                        fee_msg = f"\nFee collected: {fee:.6f} SOL"
                        logger.info("Fee collected: %s SOL to treasury, sig: %s", fee, fee_sig)

                        # Track pending referral balance for referrer (25% of fee)
                        if user_settings.referred_by:
                            referral_cut = fee * 0.25
                            referrer_settings = STORE.get_settings(user_settings.referred_by)
                            referrer_settings.pending_referral_balance_sol += referral_cut
                            referrer_settings.referral_earnings_sol += referral_cut  # Track all-time
                            repo.save_user(user_settings.referred_by, referrer_settings)
                            fee_msg += f"\n(Referrer earns {referral_cut:.6f} SOL - batched payout)"
                            logger.info("Added %s SOL to referrer %s pending balance", referral_cut, user_settings.referred_by)
                except Exception as e:
                    logger.warning("Fee collection failed: %s", e)

            explorer_button = InlineKeyboardMarkup([[
                InlineKeyboardButton("View on Solscan", url=f"https://solscan.io/tx/{sig}")
            ], [
                InlineKeyboardButton("< Back to Main", callback_data="nav:main")
            ]])
            await update.message.reply_text(
                f"✅ Buy CONFIRMED!\n\nSignature: `{sig}`\nTokens received: ~{out_amt:,}{fee_msg}",
                parse_mode="Markdown",
                reply_markup=explorer_button,
            )
        else:
            await update.message.reply_text(
                f"⚠️ Transaction sent but confirmation timed out.\n\nSignature: `{sig}`\n\nCheck on Solscan: https://solscan.io/tx/{sig}",
                parse_mode="Markdown",
                reply_markup=menus.main_menu(),
            )
    except UnrecoverableError as exc:
        logger.error("Buy failed - unrecoverable: %s", exc)
        await update.message.reply_text(
            f"❌ Buy failed (unrecoverable):\n\n{exc}\n\nPlease check token validity and wallet balance.",
            reply_markup=menus.main_menu()
        )
    except RateLimitError as exc:
        logger.warning("Buy failed - rate limited: %s", exc)
        retry_button = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Retry", callback_data=f"buy:execute:{ca}:{amount}")
        ], [
            InlineKeyboardButton("< Back to Main", callback_data="nav:main")
        ]])
        await update.message.reply_text(
            f"⏳ Rate limited:\n\n{exc}\n\nWait a moment and retry.",
            reply_markup=retry_button
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("Buy failed")
        error_msg = str(exc)
        # Provide helpful error messages for common issues
        if "dns" in error_msg.lower() or "getaddrinfo" in error_msg.lower():
            await update.message.reply_text(
                f"❌ Network/DNS Error\n\n"
                f"Cannot connect to Jupiter API. This could be:\n"
                f"• No internet connection\n"
                f"• Firewall/antivirus blocking\n"
                f"• VPN/proxy issue\n"
                f"• DNS server problem\n\n"
                f"Try:\n"
                f"1. Check your internet connection\n"
                f"2. Disable firewall/VPN temporarily\n"
                f"3. Run /testapi to diagnose\n\n"
                f"Error: {exc}",
                reply_markup=menus.main_menu()
            )
        elif "timeout" in error_msg.lower():
            retry_button = InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Retry", callback_data=f"buy:execute:{ca}:{amount}")
            ], [
                InlineKeyboardButton("< Back to Main", callback_data="nav:main")
            ]])
            await update.message.reply_text(
                f"❌ Transaction timed out:\n\n{exc}\n\nNetwork may be congested. Try again or increase priority fee.",
                reply_markup=retry_button
            )
        else:
            await update.message.reply_text(
                f"❌ Buy failed:\n\n{exc}\n\nPlease try again or contact support if the issue persists.",
                reply_markup=menus.main_menu()
            )


async def execute_buy_from_callback(
    query, context: CallbackContext, ca: str, amount: float, skip_confirm: bool = False
) -> None:
    """Execute buy from inline button callback (uses query.message instead of update.message)."""
    user_id = query.from_user.id

    # Check rate limit
    is_allowed, wait_time = check_rate_limit(user_id)
    if not is_allowed:
        await query.message.reply_text(
            f"⏳ Rate limited. Wait {wait_time:.1f}s before next trade.",
            reply_markup=menus.main_menu(),
        )
        return

    # Validate amount first
    is_valid, error_msg = validate_trade_amount(amount)
    if not is_valid:
        await query.message.reply_text(
            f"❌ Invalid amount: {error_msg}", reply_markup=menus.main_menu()
        )
        return

    fee = fee_from_amount(amount)
    user_settings = STORE.get_settings(user_id)
    slippage_bps = int(user_settings.buy_slippage * 100)  # Use buy-specific slippage
    priority_fee_lamports = user_settings.priority_fee_lamports
    jito_micro = ENV.jito_micro_lamports if user_settings.mev_protection else None

    if not ENV.helius_rpc_url:
        await query.message.reply_text(
            "RPC not configured. Set HELIUS_RPC_URL in .env.", reply_markup=menus.main_menu()
        )
        return
    active_wallet = STORE.get_active_wallet(user_id)
    if not active_wallet:
        await query.message.reply_text(
            "No active wallet. Create/import in Wallets menu.", reply_markup=menus.main_menu()
        )
        return

    # Check SOL balance before attempting buy
    try:
        sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
        required_sol = amount + fee + 0.005  # Amount + fee + rent reserve
        if sol_balance < required_sol:
            await query.message.reply_text(
                f"❌ Insufficient SOL balance!\n\n"
                f"Available: {sol_balance:.4f} SOL\n"
                f"Required: {required_sol:.4f} SOL (includes {fee:.4f} SOL fee + 0.005 SOL rent)",
                reply_markup=menus.main_menu()
            )
            return
    except Exception as e:
        logger.warning("Failed to check SOL balance: %s", e)
        # Continue anyway - the transaction will fail if insufficient balance

    # Skip confirmation if skip_confirm is True (user already clicked BUY button)
    # This happens when confirm_trades is ON and they clicked the BUY button
    if not skip_confirm and user_settings.confirm_trades:
        keyboard = [
            [
                InlineKeyboardButton("✅ Confirm Buy", callback_data=f"confirm_buy:{ca}:{amount}"),
                InlineKeyboardButton("❌ Cancel", callback_data="nav:main"),
            ],
        ]
        await query.message.reply_text(
            f"*Confirm Buy*\n\n"
            f"CA: `{ca}`\n"
            f"Amount: {amount} SOL\n"
            f"Slippage: {user_settings.buy_slippage}%\n\n"
            f"Proceed with this trade?",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    await query.message.reply_text(
        "⏳ Executing buy...\n"
        f"CA: `{ca}`\n"
        f"Amount: {amount} SOL",
        parse_mode="Markdown",
    )

    try:
        sig, out_amt = await buy_token(
            rpc_url=ENV.helius_rpc_url,
            rebate_wallet=get_treasury_wallet(user_id),  # Jupiter rebates go to treasury
            trader_secret=active_wallet.reveal_secret(),
            token_mint=ca,
            amount_sol=amount,
            slippage_bps=slippage_bps,
            priority_lamports=priority_fee_lamports,
            jito_micro_lamports=jito_micro,
        )

        await query.message.reply_text(
            f"📤 Transaction sent! Signature:\n`{sig}`\n\n⏳ Waiting for confirmation...",
            parse_mode="Markdown",
        )

        # Wait for on-chain confirmation
        confirmed = await confirm_transaction(ENV.helius_rpc_url, sig, max_attempts=30)

        if confirmed:
            # Track position (est tokens)
            STORE.add_position(user_id, Position(ca=ca, entry_sol=amount, amount_tokens=out_amt))
            repo.save_user(user_id, STORE.get_settings(user_id))

            # Collect fee (non-blocking, best effort)
            fee_msg = ""
            treasury = get_treasury_wallet(user_id)
            if treasury and fee > 0:
                try:
                    # Track user's total fees
                    user_settings.total_fees_paid_sol += fee
                    repo.save_user(user_id, user_settings)

                    fee_sig = await transfer_sol(
                        ENV.helius_rpc_url,
                        active_wallet.reveal_secret(),
                        treasury,
                        fee,
                    )
                    if fee_sig:
                        fee_msg = f"\nFee collected: {fee:.6f} SOL"
                        logger.info("Fee collected: %s SOL to treasury, sig: %s", fee, fee_sig)

                        # Track pending referral balance for referrer (25% of fee)
                        if user_settings.referred_by:
                            referral_cut = fee * 0.25
                            referrer_settings = STORE.get_settings(user_settings.referred_by)
                            referrer_settings.pending_referral_balance_sol += referral_cut
                            referrer_settings.referral_earnings_sol += referral_cut
                            repo.save_user(user_settings.referred_by, referrer_settings)
                            fee_msg += f"\n(Referrer earns {referral_cut:.6f} SOL - batched payout)"
                            logger.info("Added %s SOL to referrer %s pending balance", referral_cut, user_settings.referred_by)
                except Exception as e:
                    logger.warning("Fee collection failed: %s", e)

            explorer_button = InlineKeyboardMarkup([[
                InlineKeyboardButton("View on Solscan", url=f"https://solscan.io/tx/{sig}")
            ], [
                InlineKeyboardButton("< Back to Main", callback_data="nav:main")
            ]])
            await query.message.reply_text(
                f"✅ Buy CONFIRMED!\n\nSignature: `{sig}`\nTokens received: ~{out_amt:,}{fee_msg}",
                parse_mode="Markdown",
                reply_markup=explorer_button,
            )
        else:
            await query.message.reply_text(
                f"⚠️ Transaction sent but confirmation timed out.\n\nSignature: `{sig}`\n\nCheck on Solscan: https://solscan.io/tx/{sig}",
                parse_mode="Markdown",
                reply_markup=menus.main_menu(),
            )
    except UnrecoverableError as exc:
        logger.error("Buy failed - unrecoverable: %s", exc)
        await query.message.reply_text(
            f"❌ Buy failed (unrecoverable):\n\n{exc}\n\nPlease check token validity and wallet balance.",
            reply_markup=menus.main_menu()
        )
    except RateLimitError as exc:
        logger.warning("Buy failed - rate limited: %s", exc)
        retry_button = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Retry", callback_data=f"buy:execute:{ca}:{amount}")
        ], [
            InlineKeyboardButton("< Back to Main", callback_data="nav:main")
        ]])
        await query.message.reply_text(
            f"⏳ Rate limited:\n\n{exc}\n\nWait a moment and retry.",
            reply_markup=retry_button
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("Buy failed")
        error_msg = str(exc)
        # Provide helpful error messages for common issues
        if "dns" in error_msg.lower() or "getaddrinfo" in error_msg.lower():
            await query.message.reply_text(
                f"❌ Network error (DNS/connectivity issue):\n\n{exc}\n\nPlease check your internet connection and try again.",
                reply_markup=menus.main_menu()
            )
        elif "timeout" in error_msg.lower():
            await query.message.reply_text(
                f"❌ Transaction timed out:\n\n{exc}\n\nThe network may be congested. Try increasing priority fee or try again later.",
                reply_markup=menus.main_menu()
            )
        else:
            await query.message.reply_text(
                f"❌ Buy failed:\n\n{exc}\n\nPlease try again or contact support if the issue persists.",
                reply_markup=menus.main_menu()
            )


async def execute_buy_confirmed(
    query, context: CallbackContext, ca: str, amount: float
) -> None:
    """Execute buy after user confirmation (skips confirm_trades check)."""
    user_id = query.from_user.id

    # Check rate limit
    is_allowed, wait_time = check_rate_limit(user_id)
    if not is_allowed:
        await query.message.reply_text(
            f"⏳ Rate limited. Wait {wait_time:.1f}s before next trade.",
            reply_markup=menus.main_menu(),
        )
        return

    # Validate amount first
    is_valid, error_msg = validate_trade_amount(amount)
    if not is_valid:
        await query.message.reply_text(
            f"❌ Invalid amount: {error_msg}", reply_markup=menus.main_menu()
        )
        return

    fee = fee_from_amount(amount)
    user_settings = STORE.get_settings(user_id)
    slippage_bps = int(user_settings.buy_slippage * 100)
    priority_fee_lamports = user_settings.priority_fee_lamports
    jito_micro = ENV.jito_micro_lamports if user_settings.mev_protection else None

    if not ENV.helius_rpc_url:
        await query.message.reply_text(
            "RPC not configured. Set HELIUS_RPC_URL in .env.", reply_markup=menus.main_menu()
        )
        return
    active_wallet = STORE.get_active_wallet(user_id)
    if not active_wallet:
        await query.message.reply_text(
            "No active wallet. Create/import in Wallets menu.", reply_markup=menus.main_menu()
        )
        return

    # Check SOL balance before attempting buy
    try:
        sol_balance = await get_sol_balance(ENV.helius_rpc_url, active_wallet.public_key)
        required_sol = amount + fee + 0.005  # Amount + fee + rent reserve
        if sol_balance < required_sol:
            await query.message.reply_text(
                f"❌ Insufficient SOL balance!\n\n"
                f"Available: {sol_balance:.4f} SOL\n"
                f"Required: {required_sol:.4f} SOL (includes {fee:.4f} SOL fee + 0.005 SOL rent)",
                reply_markup=menus.main_menu()
            )
            return
    except Exception as e:
        logger.warning("Failed to check SOL balance: %s", e)
        # Continue anyway - the transaction will fail if insufficient balance

    await query.message.reply_text(
        "⏳ Executing buy...\n"
        f"CA: `{ca}`\n"
        f"Amount: {amount} SOL",
        parse_mode="Markdown",
    )

    try:
        sig, out_amt = await buy_token(
            rpc_url=ENV.helius_rpc_url,
            rebate_wallet=get_treasury_wallet(user_id),  # Jupiter rebates go to treasury
            trader_secret=active_wallet.reveal_secret(),
            token_mint=ca,
            amount_sol=amount,
            slippage_bps=slippage_bps,
            priority_lamports=priority_fee_lamports,
            jito_micro_lamports=jito_micro,
        )

        await query.message.reply_text(
            f"📤 Transaction sent! Signature:\n`{sig}`\n\n⏳ Waiting for confirmation...",
            parse_mode="Markdown",
        )

        # Wait for on-chain confirmation
        confirmed = await confirm_transaction(ENV.helius_rpc_url, sig, max_attempts=30)

        if confirmed:
            # Track position with token amount
            pos = Position(
                ca=ca,
                entry_sol=amount,
                amount_tokens=int(out_amt),
                entry_ts=time.time(),
            )
            STORE.add_position(user_id, pos)
            # Track fees for referrals
            user_settings.total_fees_paid_sol += fee
            repo.save_user(user_id, STORE.get_settings(user_id))

            # Collect fee (non-blocking, best effort)
            fee_msg = ""
            treasury = get_treasury_wallet(user_id)
            if treasury and fee > 0:
                try:
                    # Track user's total fees
                    user_settings.total_fees_paid_sol += fee
                    repo.save_user(user_id, user_settings)

                    fee_sig = await transfer_sol(
                        ENV.helius_rpc_url,
                        active_wallet.reveal_secret(),
                        treasury,
                        fee,
                    )
                    if fee_sig:
                        fee_msg = f"\nFee collected: {fee:.6f} SOL"
                        logger.info("Fee collected: %s SOL to treasury, sig: %s", fee, fee_sig)

                        # Track pending referral balance for referrer (25% of fee)
                        if user_settings.referred_by:
                            referral_cut = fee * 0.25
                            referrer_settings = STORE.get_settings(user_settings.referred_by)
                            referrer_settings.pending_referral_balance_sol += referral_cut
                            referrer_settings.referral_earnings_sol += referral_cut
                            repo.save_user(user_settings.referred_by, referrer_settings)
                            fee_msg += f"\n(Referrer earns {referral_cut:.6f} SOL - batched payout)"
                            logger.info("Added %s SOL to referrer %s pending balance", referral_cut, user_settings.referred_by)
                except Exception as e:
                    logger.warning("Fee collection failed: %s", e)

            explorer_button = InlineKeyboardMarkup([[
                InlineKeyboardButton("View on Solscan", url=f"https://solscan.io/tx/{sig}")
            ], [
                InlineKeyboardButton("< Back to Main", callback_data="nav:main")
            ]])
            await query.message.reply_text(
                f"✅ Buy CONFIRMED!\n\nSignature: `{sig}`\nTokens received: ~{out_amt:,}{fee_msg}",
                parse_mode="Markdown",
                reply_markup=explorer_button,
            )
        else:
            await query.message.reply_text(
                f"⚠️ Transaction sent but confirmation timed out.\n\nSignature: `{sig}`\n\nCheck on Solscan: https://solscan.io/tx/{sig}",
                parse_mode="Markdown",
                reply_markup=menus.main_menu(),
            )
    except UnrecoverableError as exc:
        logger.error("Buy failed - unrecoverable: %s", exc)
        await query.message.reply_text(
            f"❌ Buy failed (unrecoverable):\n\n{exc}\n\nPlease check token validity and wallet balance.",
            reply_markup=menus.main_menu()
        )
    except RateLimitError as exc:
        logger.warning("Buy failed - rate limited: %s", exc)
        retry_button = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Retry", callback_data=f"buy:execute:{ca}:{amount}")
        ], [
            InlineKeyboardButton("< Back to Main", callback_data="nav:main")
        ]])
        await query.message.reply_text(
            f"⏳ Rate limited:\n\n{exc}\n\nWait a moment and retry.",
            reply_markup=retry_button
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("Buy failed")
        error_msg = str(exc)
        # Provide helpful error messages for common issues
        if "dns" in error_msg.lower() or "getaddrinfo" in error_msg.lower():
            await query.message.reply_text(
                f"❌ Network error (DNS/connectivity issue):\n\n{exc}\n\nPlease check your internet connection and try again.",
                reply_markup=menus.main_menu()
            )
        elif "timeout" in error_msg.lower():
            await query.message.reply_text(
                f"❌ Transaction timed out:\n\n{exc}\n\nThe network may be congested. Try increasing priority fee or try again later.",
                reply_markup=menus.main_menu()
            )
        else:
            await query.message.reply_text(
                f"❌ Buy failed:\n\n{exc}\n\nPlease try again or contact support if the issue persists.",
                reply_markup=menus.main_menu()
            )


async def execute_sell(
    chat_id: int, user_id: int, context: CallbackContext, ca: str, percent: float, skip_confirm: bool = False
) -> None:
    settings = STORE.get_settings(user_id)
    slippage_bps = int(settings.sell_slippage * 100)  # Use sell-specific slippage
    priority_fee_lamports = settings.priority_fee_lamports
    jito_micro = ENV.jito_micro_lamports if settings.mev_protection else None

    if not ENV.helius_rpc_url:
        await context.bot.send_message(
            chat_id=chat_id,
            text="RPC not configured. Set HELIUS_RPC_URL in .env.",
            reply_markup=menus.main_menu(),
        )
        return
    active_wallet = STORE.get_active_wallet(user_id)
    if not active_wallet:
        await context.bot.send_message(
            chat_id=chat_id,
            text="No active wallet. Create/import in Wallets menu.",
            reply_markup=menus.main_menu(),
        )
        return

    # Skip confirmation if skip_confirm is True (user already clicked SELL button)
    if not skip_confirm and settings.confirm_trades:
        keyboard = [
            [
                InlineKeyboardButton("✅ Confirm Sell", callback_data=f"confirm_sell:{ca}:{percent}"),
                InlineKeyboardButton("❌ Cancel", callback_data="nav:main"),
            ],
        ]
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"*Confirm Sell*\n\n"
                f"CA: `{ca}`\n"
                f"Amount: {percent}%\n"
                f"Slippage: {settings.sell_slippage}%\n\n"
                f"Proceed with this trade?"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"⏳ Executing sell...\nCA: `{ca}`\n"
            f"Percent: {percent}%"
        ),
        parse_mode="Markdown",
    )

    try:
        sig, sol_received = await sell_token(
            rpc_url=ENV.helius_rpc_url,
            rebate_wallet=get_treasury_wallet(user_id),  # Jupiter rebates go to treasury
            trader_secret=active_wallet.reveal_secret(),
            token_mint=ca,
            percent=percent,
            slippage_bps=slippage_bps,
            priority_lamports=priority_fee_lamports,
            jito_micro_lamports=jito_micro,
        )

        await context.bot.send_message(
            chat_id=chat_id,
            text=f"📤 Sell transaction sent! Signature:\n`{sig}`\n\n⏳ Waiting for confirmation...",
            parse_mode="Markdown",
        )

        # Wait for on-chain confirmation
        confirmed = await confirm_transaction(ENV.helius_rpc_url, sig, max_attempts=30)

        if confirmed:
            # Update position tracking with actual exit SOL and percentage sold
            STORE.close_position(user_id, ca, exit_sol=sol_received, percent_sold=percent)
            repo.save_user(user_id, settings)

            # Collect fee from sell proceeds (1% of SOL received)
            fee_msg = ""
            treasury = get_treasury_wallet(user_id)
            if treasury and sol_received > 0:
                fee_sol = sol_received * FEE_BPS / 10000
                if fee_sol >= 0.0001:  # Min fee threshold to avoid dust
                    try:
                        # Track user's total fees
                        settings.total_fees_paid_sol += fee_sol
                        repo.save_user(user_id, settings)

                        # Send fee to treasury
                        fee_sig = await transfer_sol(
                            ENV.helius_rpc_url,
                            active_wallet.reveal_secret(),
                            treasury,
                            fee_sol,
                        )
                        if fee_sig:
                            fee_msg = f"\nFee: {fee_sol:.6f} SOL"
                            logger.info("Sell fee collected: %s SOL to treasury, sig: %s", fee_sol, fee_sig)

                            # Track pending referral balance for referrer (25% of fee)
                            if settings.referred_by:
                                referral_cut = fee_sol * 0.25
                                referrer_settings = STORE.get_settings(settings.referred_by)
                                referrer_settings.pending_referral_balance_sol += referral_cut
                                referrer_settings.referral_earnings_sol += referral_cut
                                repo.save_user(settings.referred_by, referrer_settings)
                                logger.info("Added %s SOL to referrer %s pending balance (sell)", referral_cut, settings.referred_by)
                    except Exception as e:
                        logger.warning("Sell fee collection failed: %s", e)

            explorer_button = InlineKeyboardMarkup([[
                InlineKeyboardButton("View on Solscan", url=f"https://solscan.io/tx/{sig}")
            ], [
                InlineKeyboardButton("< Back to Main", callback_data="nav:main")
            ]])
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"✅ Sell CONFIRMED!\n\nSignature: `{sig}`\nSold {percent}% of tokens\nReceived: ~{format_sol_amount(sol_received)} SOL{fee_msg}",
                parse_mode="Markdown",
                reply_markup=explorer_button,
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ Transaction sent but confirmation timed out.\n\nSignature: `{sig}`\n\nCheck on Solscan: https://solscan.io/tx/{sig}",
                parse_mode="Markdown",
                reply_markup=menus.main_menu(),
            )
    except UnrecoverableError as exc:
        logger.error("Sell failed - unrecoverable: %s", exc)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"❌ Sell failed (unrecoverable):\n\n{exc}\n\nPlease check your token balance.",
            reply_markup=menus.main_menu()
        )
    except RateLimitError as exc:
        logger.warning("Sell failed - rate limited: %s", exc)
        retry_button = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Retry", callback_data=f"sell:execute:{ca}:{percent}")
        ], [
            InlineKeyboardButton("< Back to Main", callback_data="nav:main")
        ]])
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ Rate limited:\n\n{exc}\n\nWait a moment and retry.",
            reply_markup=retry_button
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("Sell failed")
        error_msg = str(exc)
        # Provide helpful error messages
        if "dns" in error_msg.lower() or "getaddrinfo" in error_msg.lower():
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Network error (DNS/connectivity issue):\n\n{exc}\n\nPlease check your internet connection and try again.",
                reply_markup=menus.main_menu()
            )
        elif "timeout" in error_msg.lower():
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Transaction timed out:\n\n{exc}\n\nThe network may be congested. Try increasing priority fee or try again later.",
                reply_markup=menus.main_menu()
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Sell failed:\n\n{exc}\n\nPlease try again or contact support if the issue persists.",
                reply_markup=menus.main_menu()
            )


async def execute_sell_confirmed(
    chat_id: int, user_id: int, context: CallbackContext, ca: str, percent: float
) -> None:
    """Execute sell after user confirmation (skips confirm_trades check)."""
    settings = STORE.get_settings(user_id)
    slippage_bps = int(settings.sell_slippage * 100)
    priority_fee_lamports = settings.priority_fee_lamports
    jito_micro = ENV.jito_micro_lamports if settings.mev_protection else None

    if not ENV.helius_rpc_url:
        await context.bot.send_message(
            chat_id=chat_id,
            text="RPC not configured. Set HELIUS_RPC_URL in .env.",
            reply_markup=menus.main_menu(),
        )
        return
    active_wallet = STORE.get_active_wallet(user_id)
    if not active_wallet:
        await context.bot.send_message(
            chat_id=chat_id,
            text="No active wallet. Create/import in Wallets menu.",
            reply_markup=menus.main_menu(),
        )
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"⏳ Executing sell...\nCA: `{ca}`\n"
            f"Percent: {percent}%"
        ),
        parse_mode="Markdown",
    )

    try:
        sig, sol_received = await sell_token(
            rpc_url=ENV.helius_rpc_url,
            rebate_wallet=get_treasury_wallet(user_id),  # Jupiter rebates go to treasury
            trader_secret=active_wallet.reveal_secret(),
            token_mint=ca,
            percent=percent,
            slippage_bps=slippage_bps,
            priority_lamports=priority_fee_lamports,
            jito_micro_lamports=jito_micro,
        )

        await context.bot.send_message(
            chat_id=chat_id,
            text=f"📤 Sell transaction sent! Signature:\n`{sig}`\n\n⏳ Waiting for confirmation...",
            parse_mode="Markdown",
        )

        # Wait for on-chain confirmation
        confirmed = await confirm_transaction(ENV.helius_rpc_url, sig, max_attempts=30)

        if confirmed:
            # Update position tracking with actual exit SOL and percentage sold
            STORE.close_position(user_id, ca, exit_sol=sol_received, percent_sold=percent)
            repo.save_user(user_id, settings)

            # Collect fee from sell proceeds (1% of SOL received)
            fee_msg = ""
            treasury = get_treasury_wallet(user_id)
            if treasury and sol_received > 0:
                fee_sol = sol_received * FEE_BPS / 10000
                if fee_sol >= 0.0001:  # Min fee threshold to avoid dust
                    try:
                        # Track user's total fees
                        settings.total_fees_paid_sol += fee_sol
                        repo.save_user(user_id, settings)

                        # Send fee to treasury
                        fee_sig = await transfer_sol(
                            ENV.helius_rpc_url,
                            active_wallet.reveal_secret(),
                            treasury,
                            fee_sol,
                        )
                        if fee_sig:
                            fee_msg = f"\nFee: {fee_sol:.6f} SOL"
                            logger.info("Sell fee collected: %s SOL to treasury, sig: %s", fee_sol, fee_sig)

                            # Track pending referral balance for referrer (25% of fee)
                            if settings.referred_by:
                                referral_cut = fee_sol * 0.25
                                referrer_settings = STORE.get_settings(settings.referred_by)
                                referrer_settings.pending_referral_balance_sol += referral_cut
                                referrer_settings.referral_earnings_sol += referral_cut
                                repo.save_user(settings.referred_by, referrer_settings)
                                logger.info("Added %s SOL to referrer %s pending balance (sell)", referral_cut, settings.referred_by)
                    except Exception as e:
                        logger.warning("Sell fee collection failed: %s", e)

            explorer_button = InlineKeyboardMarkup([[
                InlineKeyboardButton("View on Solscan", url=f"https://solscan.io/tx/{sig}")
            ], [
                InlineKeyboardButton("< Back to Main", callback_data="nav:main")
            ]])
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"✅ Sell CONFIRMED!\n\nSignature: `{sig}`\nSold {percent}% of tokens\nReceived: ~{format_sol_amount(sol_received)} SOL{fee_msg}",
                parse_mode="Markdown",
                reply_markup=explorer_button,
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ Transaction sent but confirmation timed out.\n\nSignature: `{sig}`\n\nCheck on Solscan: https://solscan.io/tx/{sig}",
                parse_mode="Markdown",
                reply_markup=menus.main_menu(),
            )
    except UnrecoverableError as exc:
        logger.error("Sell failed - unrecoverable: %s", exc)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"❌ Sell failed (unrecoverable):\n\n{exc}\n\nPlease check your token balance.",
            reply_markup=menus.main_menu()
        )
    except RateLimitError as exc:
        logger.warning("Sell failed - rate limited: %s", exc)
        retry_button = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Retry", callback_data=f"sell:execute:{ca}:{percent}")
        ], [
            InlineKeyboardButton("< Back to Main", callback_data="nav:main")
        ]])
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ Rate limited:\n\n{exc}\n\nWait a moment and retry.",
            reply_markup=retry_button
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("Sell failed")
        error_msg = str(exc)
        # Provide helpful error messages
        if "dns" in error_msg.lower() or "getaddrinfo" in error_msg.lower():
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Network error (DNS/connectivity issue):\n\n{exc}\n\nPlease check your internet connection and try again.",
                reply_markup=menus.main_menu()
            )
        elif "timeout" in error_msg.lower():
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Transaction timed out:\n\n{exc}\n\nThe network may be congested. Try increasing priority fee or try again later.",
                reply_markup=menus.main_menu()
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Sell failed:\n\n{exc}\n\nPlease try again or contact support if the issue persists.",
                reply_markup=menus.main_menu()
            )


def main() -> None:
    logger.info("=" * 50)
    logger.info("%s Starting...", ENV.bot_name)
    logger.info("=" * 50)

    # Validate critical configuration
    if not ENV.bot_token:
        logger.error("BOT_TOKEN not configured. Exiting.")
        raise SystemExit("BOT_TOKEN is required")

    # Configuration check
    if not ENV.helius_rpc_url:
        logger.warning("⚠️  HELIUS_RPC_URL not configured. Trading will be disabled.")

    if not ENV.encryption_key:
        logger.warning("⚠️  Wallet encryption DISABLED (set ENCRYPTION_KEY for security)")

    # Load persisted users into memory
    loaded_users = repo.load_all()
    STORE._settings.update(loaded_users)  # type: ignore[attr-defined]

    # Reload existing wallet/ticker snipes into monitors
    wallet_snipes_count = 0
    ticker_snipes_count = 0
    for user_id, settings in loaded_users.items():
        for ws in settings.wallet_snipes:
            WALLET_MONITOR.add_wallet_snipe(ws.wallet, user_id, ws.amount_sol)
            wallet_snipes_count += 1
        for ts in settings.ticker_snipes:
            TICKER_MONITOR.add_ticker_snipe(ts.ticker, user_id, ts.amount_sol)
            ticker_snipes_count += 1

    logger.info("📦 Loaded %d users, %d wallet snipes, %d ticker snipes",
                len(loaded_users), wallet_snipes_count, ticker_snipes_count)

    app = ApplicationBuilder().token(ENV.bot_token).build()

    # Navigation commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("wallets", wallets_command))
    app.add_handler(CommandHandler("settings", settings_command))

    # Trading commands
    app.add_handler(CommandHandler("buy", buy_command))
    app.add_handler(CommandHandler("sell", sell_command))
    app.add_handler(CommandHandler("portfolio", portfolio_command))
    app.add_handler(CommandHandler("close", close_command))
    app.add_handler(CommandHandler("stats", stats_command))

    # Advanced commands
    app.add_handler(CommandHandler("snipe", snipe_command))
    app.add_handler(CommandHandler("orders", orders_command))
    app.add_handler(CommandHandler("copytrade", copytrade_command))
    app.add_handler(CommandHandler("snipestatus", snipestatus_command))

    # Other commands
    app.add_handler(CommandHandler("ref", referral_command))
    app.add_handler(CommandHandler("testapi", testapi_command))
    app.add_handler(CommandHandler("debug", debug_command))

    # Callback and message handlers
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    # Background snipe checker
    async def check_snipes(context: CallbackContext) -> None:
        """Smart snipe checker - only runs when there are active tasks."""
        # Early exit if no active tasks across ALL users
        if not STORE.has_any_active_tasks():
            return

        # Clean up expired snipes every check (lightweight operation)
        expired_by_user = STORE.cleanup_expired_snipes()
        for user_id, expired_list in expired_by_user.items():
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text=f"⏰ *Snipes Expired (1 hour limit)*\n\n{', '.join(expired_list)} expired and were removed.",
                    parse_mode="Markdown",
                )
                # Save state after cleanup
                repo.save_user(user_id, STORE.get_settings(user_id))
            except Exception as e:
                logger.warning("Failed to notify user %s of expired snipes: %s", user_id, e)

        class DummyUser:
            def __init__(self, user_id: int):
                self.id = user_id

        class DummyMessage:
            def __init__(self, user_id: int):
                self.chat_id = user_id
                self.text = ""

            async def reply_text(self, *args, **kwargs):
                return await context.bot.send_message(chat_id=self.chat_id, *args, **kwargs)

        class DummyUpdate:
            def __init__(self, user_id: int):
                self.effective_user = DummyUser(user_id)
                self.message = DummyMessage(user_id)

        for user_id, settings in STORE._settings.items():  # type: ignore[attr-defined]
            # Skip users with no active snipes
            if not settings.snipes:
                continue

            for job in list(settings.snipes):
                tradeable = await is_tradeable(job.ca)
                if tradeable:
                    STORE.pop_snipe(user_id, job.ca)
                    await context.bot.send_message(
                        chat_id=user_id,
                        text=f"🚀 Sniping {job.ca} now...",
                    )
                    dummy_update = DummyUpdate(user_id)
                    await execute_buy(dummy_update, context, ca=job.ca, amount=job.amount_sol)

            # TODO: wallet/ticker snipes need real feed integration; placeholders only.
            # Placeholder: no-op (requires on-chain event feed to map wallet/ticker -> CA).

        # Limit orders: check price and execute sells
        for user_id, settings in STORE._settings.items():  # type: ignore[attr-defined]
            if not ENV.helius_rpc_url or not settings.limit_orders:
                continue
            for order in list(settings.limit_orders):
                price = await token_price_in_sol(ENV.helius_rpc_url, order.ca)
                if price is None:
                    continue
                if price >= order.target_price_sol:
                    STORE.get_settings(user_id).limit_orders.remove(order)
                    await context.bot.send_message(
                        chat_id=user_id,
                        text=f"*Take Profit Triggered*\n\n`{order.ca[:8]}...` at `{price:.6f}` SOL\nSelling {order.percent}%",
                        parse_mode="Markdown",
                    )
                    await execute_sell(user_id, user_id, context, order.ca, order.percent)

            # Stop loss orders
            for order in list(settings.stop_loss_orders):
                price = await token_price_in_sol(ENV.helius_rpc_url, order.ca)
                if price is None:
                    continue
                if price <= order.trigger_price_sol:
                    settings.stop_loss_orders.remove(order)
                    repo.save_user(user_id, settings)
                    await context.bot.send_message(
                        chat_id=user_id,
                        text=f"*Stop Loss Triggered*\n\n`{order.ca[:8]}...` dropped to `{price:.6f}` SOL\nSelling {order.percent}%",
                        parse_mode="Markdown",
                    )
                    await execute_sell(user_id, user_id, context, order.ca, order.percent)

            # Trailing stop orders
            for order in list(settings.trailing_stops):
                price = await token_price_in_sol(ENV.helius_rpc_url, order.ca)
                if price is None:
                    continue
                # Update peak if price went higher
                if price > order.peak_price_sol:
                    order.peak_price_sol = price
                # Check if price dropped enough from peak
                drop_percent = ((order.peak_price_sol - price) / order.peak_price_sol) * 100 if order.peak_price_sol > 0 else 0
                if drop_percent >= order.trail_percent:
                    settings.trailing_stops.remove(order)
                    repo.save_user(user_id, settings)
                    await context.bot.send_message(
                        chat_id=user_id,
                        text=f"*Trailing Stop Triggered*\n\n`{order.ca[:8]}...`\nPeak: `{order.peak_price_sol:.6f}` SOL\nCurrent: `{price:.6f}` SOL\nDrop: `{drop_percent:.1f}%`\nSelling {order.percent}%",
                        parse_mode="Markdown",
                    )
                    await execute_sell(user_id, user_id, context, order.ca, order.percent)

            # DCA orders
            current_time = time.time()
            for order in list(settings.dca_orders):
                if current_time >= order.next_buy_time and order.orders_executed < order.num_orders:
                    # Execute next DCA buy
                    await context.bot.send_message(
                        chat_id=user_id,
                        text=f"*DCA Buy #{order.orders_executed + 1}/{order.num_orders}*\n\n`{order.ca[:8]}...`\nBuying `{order.amount_per_order:.4f}` SOL",
                        parse_mode="Markdown",
                    )
                    # Create dummy update for execute_buy
                    dummy_update = DummyUpdate(user_id)
                    await execute_buy(dummy_update, context, ca=order.ca, amount=order.amount_per_order)
                    order.orders_executed += 1
                    order.next_buy_time = current_time + order.interval_seconds
                    repo.save_user(user_id, settings)
                    # Remove if complete
                    if order.orders_executed >= order.num_orders:
                        settings.dca_orders.remove(order)
                        repo.save_user(user_id, settings)
                        await context.bot.send_message(
                            chat_id=user_id,
                            text=f"*DCA Complete*\n\n`{order.ca[:8]}...`\nAll {order.num_orders} buys executed.",
                            parse_mode="Markdown",
                        )

            # Migration snipes: check if token migrated to Raydium
            for snipe in list(settings.migration_snipes):
                if not snipe.is_active:
                    continue
                # Check if token has a Jupiter route (means it's on Raydium)
                try:
                    async with httpx.AsyncClient(timeout=3) as client:  # Reduced from 10s to 3s
                        quote_resp = await client.get(
                            "https://quote-api.jup.ag/v6/quote",
                            params={
                                "inputMint": "So11111111111111111111111111111111111111112",
                                "outputMint": snipe.ca,
                                "amount": "100000000",  # 0.1 SOL
                                "slippageBps": "5000",
                            },
                        )
                        if quote_resp.status_code == 200:
                            # Token is tradeable on Jupiter = migrated to Raydium
                            settings.migration_snipes.remove(snipe)
                            repo.save_user(user_id, settings)
                            await context.bot.send_message(
                                chat_id=user_id,
                                text=f"*Migration Detected!*\n\n`{snipe.ca[:12]}...`\nToken migrated to Raydium!\n\nExecuting buy for `{snipe.amount_sol}` SOL...",
                                parse_mode="Markdown",
                            )
                            # Execute buy
                            dummy_update = DummyUpdate(user_id)
                            await execute_buy(dummy_update, context, ca=snipe.ca, amount=snipe.amount_sol)
                except Exception:
                    pass

    app.job_queue.run_repeating(check_snipes, interval=2, first=2)

    # Monitor callback: execute buy when wallet/ticker monitor finds new token
    async def on_monitor_token_found(token_mint: str, user_id: int, amount_sol: float) -> None:
        """Called by monitors when a new token is detected."""
        logger.info("Monitor triggered buy: token=%s user=%s amount=%s", token_mint, user_id, amount_sol)
        try:
            await app.bot.send_message(
                chat_id=user_id,
                text=f"🎯 *Monitor Alert!*\nNew token detected: `{token_mint}`\nExecuting buy for {amount_sol} SOL...",
                parse_mode="Markdown",
            )

            settings = STORE.get_settings(user_id)
            if not settings.wallets:
                await app.bot.send_message(chat_id=user_id, text="❌ No wallet configured.")
                return

            wallet = settings.wallets[settings.active_wallet_idx]
            secret = wallet.reveal_secret()  # Properly decrypt the wallet secret

            balance = await get_sol_balance(ENV.helius_rpc_url, wallet.public_key)
            if balance < amount_sol + 0.01:
                await app.bot.send_message(
                    chat_id=user_id,
                    text=f"❌ Insufficient balance. Have {balance:.4f} SOL, need {amount_sol + 0.01:.4f} SOL",
                )
                return

            sig, out_amt = await buy_token(
                rpc_url=ENV.helius_rpc_url,
                rebate_wallet=get_treasury_wallet(user_id),  # Jupiter rebates go to treasury
                trader_secret=secret,
                token_mint=token_mint,
                amount_sol=amount_sol,
                slippage_bps=int(settings.slippage * 100),
                priority_lamports=settings.priority_fee_lamports,
                jito_micro_lamports=ENV.jito_micro_lamports if settings.mev_protection else None,
            )

            if sig:
                await app.bot.send_message(
                    chat_id=user_id,
                    text=f"✅ Monitor buy executed!\nSignature: `{sig}`",
                    parse_mode="Markdown",
                )

                # Confirm transaction
                confirmed = await confirm_transaction(ENV.helius_rpc_url, sig)
                if confirmed:
                    # Collect fee
                    treasury = get_treasury_wallet(user_id)
                    if treasury:
                        fee_sol = amount_sol * FEE_BPS / 10000
                        await transfer_sol(ENV.helius_rpc_url, secret, treasury, fee_sol)
                    await app.bot.send_message(chat_id=user_id, text="✅ Transaction confirmed on-chain!")
                else:
                    await app.bot.send_message(chat_id=user_id, text="⚠️ Transaction not confirmed yet. Check explorer.")
            else:
                await app.bot.send_message(chat_id=user_id, text="❌ Monitor buy failed.")

        except Exception as e:
            logger.error("Monitor buy execution error: %s", e)
            try:
                await app.bot.send_message(chat_id=user_id, text=f"❌ Monitor error: {e}")
            except Exception:
                pass

    # Start monitor polling tasks
    import asyncio

    async def start_monitors():
        """Start wallet and ticker monitors as background tasks."""
        if not ENV.helius_rpc_url:
            logger.warning("Monitors disabled: HELIUS_RPC_URL not configured")
            return

        # Start wallet monitor
        asyncio.create_task(WALLET_MONITOR.poll_wallets(on_monitor_token_found, interval_seconds=5))

        # Start ticker monitor
        asyncio.create_task(TICKER_MONITOR.poll_tickers(on_monitor_token_found, interval_seconds=10))

        # Start referral payout task (runs every 24 hours)
        asyncio.create_task(referral_payout_loop(STORE))

    # Schedule monitor startup
    app.job_queue.run_once(lambda ctx: asyncio.create_task(start_monitors()), when=3)

    logger.info("=" * 50)
    logger.info("✅ %s is ready!", ENV.bot_name)
    logger.info("Background monitors active: Snipes, Orders, Wallet/Ticker monitors, Referral payouts")
    logger.info("Press Ctrl+C to stop")
    logger.info("=" * 50)

    try:
        app.run_polling()
    except KeyboardInterrupt:
        logger.info("Shutdown signal received")
    finally:
        # Stop monitors gracefully
        WALLET_MONITOR.stop()
        TICKER_MONITOR.stop()
        logger.info("Bot stopped. Goodbye!")


if __name__ == "__main__":
    main()
