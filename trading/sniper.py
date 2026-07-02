from __future__ import annotations

import math
from typing import Optional

import httpx

JUP_QUOTE = "https://quote-api.jup.ag/v6/quote"
SOL_MINT = "So11111111111111111111111111111111111111112"


async def is_tradeable(token_mint: str, min_sol: float = 0.05, slippage_bps: int = 1000) -> bool:
    """
    Heuristic: try to fetch a Jupiter quote SOL->token. If it returns a route, treat as tradeable.
    """
    amount = math.floor(min_sol * 1_000_000_000)
    params = {
        "inputMint": SOL_MINT,
        "outputMint": token_mint,
        "amount": amount,
        "slippageBps": slippage_bps,
        "onlyDirectRoutes": False,
        "asLegacyTransaction": False,
    }
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(JUP_QUOTE, params=params)
            resp.raise_for_status()
            data = resp.json()
            return "error" not in data and bool(data.get("routePlan"))
    except Exception:
        return False
