from __future__ import annotations

import math
from typing import Optional

import httpx

from trading.jupiter import SOL_MINT, _get_mint_decimals


async def token_price_in_sol(rpc_url: str, token_mint: str) -> Optional[float]:
    """
    Returns approximate price in SOL per token using Jupiter quote for 1 token.
    """
    try:
        decimals = await _get_mint_decimals(rpc_url, token_mint)
        amount_smallest = 10**decimals
        params = {
            "inputMint": token_mint,
            "outputMint": SOL_MINT,
            "amount": amount_smallest,
            "slippageBps": 1000,
            "onlyDirectRoutes": False,
            "asLegacyTransaction": False,
        }
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get("https://quote-api.jup.ag/v6/quote", params=params)
            resp.raise_for_status()
            data = resp.json()
            out_amt = int(data.get("outAmount", 0))
            return out_amt / 1_000_000_000
    except Exception:
        return None


async def get_token_market_cap(token_mint: str) -> Optional[float]:
    """
    Fetch market cap in USD from DexScreener API.
    Returns market cap as float or None if not found.
    """
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"https://api.dexscreener.com/latest/dex/tokens/{token_mint}")
            resp.raise_for_status()
            data = resp.json()

            # Look for Solana pairs
            pairs = data.get("pairs", [])
            for pair in pairs:
                if pair.get("chainId") == "solana":
                    mcap = pair.get("marketCap")
                    if mcap:
                        return float(mcap)
            return None
    except Exception:
        return None
