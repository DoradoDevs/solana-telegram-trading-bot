"""
Sync positions with on-chain transaction history.
Detects external sells and calculates actual PnL.
"""
from __future__ import annotations

import logging
from typing import List, Dict, Optional
import httpx

logger = logging.getLogger(__name__)


async def get_sell_transactions(wallet_address: str, token_mint: str, api_key: str) -> List[Dict]:
    """
    Get all SWAP transactions where wallet sold the specified token.
    Returns list of sell transactions with SOL received amounts.
    """
    try:
        url = f"https://api-mainnet.helius-rpc.com/v0/addresses/{wallet_address}/transactions"
        params = {
            "api-key": api_key,
            "type": "SWAP"
        }

        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()

        sells = []
        for tx in data:
            # Check if this transaction involves selling the token
            token_transfers = tx.get("tokenTransfers", [])

            # Look for transfers FROM user's wallet OF the target token
            sold_token = False
            for transfer in token_transfers:
                if (transfer.get("fromUserAccount") == wallet_address and
                    transfer.get("mint") == token_mint):
                    sold_token = True
                    break

            if sold_token:
                # Get SOL balance change for the user
                account_data = tx.get("accountData", [])
                for acc in account_data:
                    if acc.get("account") == wallet_address:
                        sol_change = acc.get("nativeBalanceChange", 0)
                        if sol_change > 0:  # Positive = received SOL
                            sells.append({
                                "timestamp": tx.get("timestamp"),
                                "signature": tx.get("signature"),
                                "sol_received": sol_change / 1_000_000_000,  # Convert lamports to SOL
                                "fee": tx.get("fee", 0) / 1_000_000_000
                            })
                        break

        return sells
    except Exception as e:
        logger.error(f"Error fetching sell transactions: {e}")
        return []


async def sync_position_with_chain(
    wallet_address: str,
    token_mint: str,
    entry_sol: float,
    api_key: str
) -> Optional[Dict]:
    """
    Check if tokens were sold externally and calculate actual PnL.
    Returns dict with exit_sol and pnl_sol if sold, None if still holding.
    """
    try:
        # Get all sell transactions for this token
        sells = await get_sell_transactions(wallet_address, token_mint, api_key)

        if not sells:
            return None

        # Calculate total SOL received from all sells
        total_received = sum(sell["sol_received"] for sell in sells)
        total_fees = sum(sell["fee"] for sell in sells)

        # Net SOL after fees
        exit_sol = total_received - total_fees
        pnl_sol = exit_sol - entry_sol

        logger.info(
            f"Position sync for {token_mint[:8]}: "
            f"Entry={entry_sol:.4f}, Exit={exit_sol:.4f}, PnL={pnl_sol:.4f} SOL "
            f"({len(sells)} sell transactions)"
        )

        return {
            "exit_sol": exit_sol,
            "pnl_sol": pnl_sol,
            "sell_count": len(sells),
            "last_sell_timestamp": sells[0]["timestamp"] if sells else None
        }
    except Exception as e:
        logger.error(f"Error syncing position: {e}")
        return None
