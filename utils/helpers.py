import re
from typing import Optional


BASE58_CHARS = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def is_solana_address(candidate: str) -> bool:
    """Basic Solana address validator (length + base58 charset)."""
    if not candidate:
        return False
    text = candidate.strip()
    return 32 <= len(text) <= 44 and all(ch in BASE58_CHARS for ch in text)


def parse_amount(text: str) -> Optional[float]:
    """Extract a float amount from user input. Supports formats like: 0.5, .5, 5, 5.0"""
    # Allow leading decimal (e.g., ".5") or standard format (e.g., "0.5", "5")
    match = re.search(r"([0-9]*\.?[0-9]+)", text)
    return float(match.group(1)) if match else None


def format_token_amount(amount: float, decimals: int = 2) -> str:
    """
    Format token amount with M/K/B suffix for large numbers.

    Args:
        amount: The token amount to format
        decimals: Number of decimal places (default: 2)

    Returns:
        Formatted string like "1.50M", "500.00K", or "50.00"
    """
    if amount >= 1_000_000_000:
        return f"{amount/1_000_000_000:.{decimals}f}B"
    elif amount >= 1_000_000:
        return f"{amount/1_000_000:.{decimals}f}M"
    elif amount >= 1_000:
        return f"{amount/1_000:.{decimals}f}K"
    else:
        return f"{amount:.{decimals}f}"


def format_sol_amount(amount: float) -> str:
    """
    Format SOL amount with 4 decimal places.

    Args:
        amount: The SOL amount to format

    Returns:
        Formatted string like "0.0500"
    """
    return f"{amount:.4f}"


def format_usd_amount(amount: float, decimals: int = 2) -> str:
    """
    Format USD amount with M/K/B suffix for large numbers.

    Args:
        amount: The USD amount to format
        decimals: Number of decimal places (default: 2)

    Returns:
        Formatted string like "$1.50M", "$500.00K", or "$50.00"
    """
    if amount >= 1_000_000_000:
        return f"${amount/1_000_000_000:.{decimals}f}B"
    elif amount >= 1_000_000:
        return f"${amount/1_000_000:.{decimals}f}M"
    elif amount >= 1_000:
        return f"${amount/1_000:.{decimals}f}K"
    else:
        return f"${amount:.{decimals}f}"


def format_percentage(percentage: float, decimals: int = 1) -> str:
    """
    Format percentage with 1-2 decimal places.

    Args:
        percentage: The percentage to format (e.g., 25.5 for 25.5%)
        decimals: Number of decimal places (default: 1)

    Returns:
        Formatted string like "25.5%" or "100.00%"
    """
    return f"{percentage:.{decimals}f}%"


def format_price(price: float, in_usd: bool = False) -> str:
    """
    Format token price, handling very small prices (meme coins) with subscript notation.

    Args:
        price: The price value
        in_usd: If True, prefix with $

    Returns:
        Formatted string like "$0.00001234" or "0₅1234" for very small prices
    """
    if price == 0:
        return "$0" if in_usd else "0"

    prefix = "$" if in_usd else ""

    # For very small prices, use subscript notation (e.g., 0.00000123 -> 0₆123)
    if price < 0.0001:
        # Count zeros after decimal
        price_str = f"{price:.15f}".rstrip('0')
        if '.' in price_str:
            after_decimal = price_str.split('.')[1]
            leading_zeros = len(after_decimal) - len(after_decimal.lstrip('0'))
            significant = after_decimal.lstrip('0')[:4]  # Keep 4 significant digits
            if leading_zeros >= 4:
                # Use subscript notation
                subscript_map = {'0': '₀', '1': '₁', '2': '₂', '3': '₃', '4': '₄',
                               '5': '₅', '6': '₆', '7': '₇', '8': '₈', '9': '₉'}
                subscript = ''.join(subscript_map.get(c, c) for c in str(leading_zeros))
                return f"{prefix}0.0{subscript}{significant}"

    # Standard formatting for normal prices
    if price >= 1:
        return f"{prefix}{price:.2f}"
    elif price >= 0.0001:
        return f"{prefix}{price:.6f}"
    else:
        return f"{prefix}{price:.10f}"


def format_pnl(pnl_sol: float, pnl_percent: Optional[float] = None) -> str:
    """
    Format PnL with sign, emoji, and optional percentage.

    Args:
        pnl_sol: PnL in SOL
        pnl_percent: Optional percentage

    Returns:
        Formatted string like "🟢 +0.1234 SOL (+25.5%)" or "🔴 -0.0500 SOL (-10.2%)"
    """
    if pnl_sol is None:
        return "⏳ Calculating..."

    emoji = "🟢" if pnl_sol >= 0 else "🔴"
    sign = "+" if pnl_sol >= 0 else ""

    result = f"{emoji} {sign}{format_sol_amount(abs(pnl_sol))} SOL"

    if pnl_percent is not None:
        pct_sign = "+" if pnl_percent >= 0 else ""
        result += f" ({pct_sign}{pnl_percent:.1f}%)"

    return result


def format_ca(ca: str, length: int = 6) -> str:
    """
    Format contract address as truncated string.

    Args:
        ca: Full contract address
        length: Number of chars to show at start and end

    Returns:
        Formatted string like "ABC123...XYZ789"
    """
    if not ca or len(ca) <= length * 2 + 3:
        return ca
    return f"{ca[:length]}...{ca[-length:]}"


def format_market_cap(mcap: float) -> str:
    """
    Format market cap in USD with K/M/B suffix.

    Args:
        mcap: Market cap in USD

    Returns:
        Formatted string like "$1.2M" or "$500K"
    """
    if mcap >= 1_000_000_000:
        return f"${mcap/1_000_000_000:.2f}B"
    elif mcap >= 1_000_000:
        return f"${mcap/1_000_000:.2f}M"
    elif mcap >= 1_000:
        return f"${mcap/1_000:.1f}K"
    else:
        return f"${mcap:.0f}"
