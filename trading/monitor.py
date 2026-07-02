"""
WebSocket monitoring for wallet snipes.
Monitors specified wallets for new token launches/interactions.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Dict, List, Optional, Set

import httpx

from config import ENV

logger = logging.getLogger(__name__)


class WalletMonitor:
    """
    Monitors wallets for new token interactions using Helius Enhanced API.
    When a monitored wallet creates or interacts with a new token, triggers callback.
    """

    def __init__(self):
        self.monitored_wallets: Dict[str, List[Dict[str, Any]]] = {}
        # {wallet_address: [{user_id, amount_sol}, ...]}
        self.seen_tokens: Set[str] = set()  # Track already seen tokens
        self.running = False
        self._poll_task: Optional[asyncio.Task] = None

    def add_wallet_snipe(self, wallet_address: str, user_id: int, amount_sol: float) -> None:
        """Add a wallet to monitor for a specific user."""
        if wallet_address not in self.monitored_wallets:
            self.monitored_wallets[wallet_address] = []
        self.monitored_wallets[wallet_address].append({
            "user_id": user_id,
            "amount_sol": amount_sol,
        })
        logger.debug("Added wallet snipe: %s for user %s @ %s SOL", wallet_address, user_id, amount_sol)

    def remove_wallet_snipe(self, wallet_address: str, user_id: int) -> bool:
        """Remove a wallet snipe for a user."""
        if wallet_address in self.monitored_wallets:
            original_len = len(self.monitored_wallets[wallet_address])
            self.monitored_wallets[wallet_address] = [
                s for s in self.monitored_wallets[wallet_address] if s["user_id"] != user_id
            ]
            if not self.monitored_wallets[wallet_address]:
                del self.monitored_wallets[wallet_address]
            return len(self.monitored_wallets.get(wallet_address, [])) < original_len
        return False

    async def get_recent_transactions(self, wallet_address: str) -> List[Dict[str, Any]]:
        """Fetch recent transactions for a wallet using Helius Enhanced API."""
        if not ENV.helius_rpc_url:
            return []

        # Extract API key from RPC URL
        api_key = ""
        if "api-key=" in ENV.helius_rpc_url:
            api_key = ENV.helius_rpc_url.split("api-key=")[-1].split("&")[0]

        if not api_key:
            logger.warning("No Helius API key found in RPC URL")
            return []

        url = f"https://api.helius.xyz/v0/addresses/{wallet_address}/transactions?api-key={api_key}"

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, timeout=10)
                resp.raise_for_status()
                return resp.json()
        except Exception as e:
            logger.error("Failed to fetch transactions for %s: %s", wallet_address, e)
            return []

    def extract_token_mints(self, transactions: List[Dict[str, Any]]) -> List[str]:
        """Extract token mint addresses from transactions."""
        mints = []
        for tx in transactions:
            # Look for token transfers, swaps, or creations
            if "tokenTransfers" in tx:
                for transfer in tx["tokenTransfers"]:
                    mint = transfer.get("mint")
                    if mint and mint not in self.seen_tokens:
                        mints.append(mint)

            # Also check for account data changes (token account creation)
            if "accountData" in tx:
                for account in tx["accountData"]:
                    if account.get("tokenBalanceChanges"):
                        for change in account["tokenBalanceChanges"]:
                            mint = change.get("mint")
                            if mint and mint not in self.seen_tokens:
                                mints.append(mint)

        return list(set(mints))  # Remove duplicates

    async def poll_wallets(
        self,
        on_token_found: Callable[[str, int, float], Any],
        interval_seconds: int = 5,
    ) -> None:
        """
        Poll monitored wallets for new token interactions.
        Calls on_token_found(token_mint, user_id, amount_sol) when new token detected.
        """
        self.running = True
        logger.debug("Starting wallet monitor polling (interval: %ds)", interval_seconds)

        while self.running:
            try:
                for wallet_address, snipes in list(self.monitored_wallets.items()):
                    if not snipes:
                        continue

                    transactions = await self.get_recent_transactions(wallet_address)
                    if not transactions:
                        continue

                    # Check only the most recent transaction (avoid duplicates)
                    recent_tx = transactions[0] if transactions else None
                    if recent_tx:
                        new_mints = self.extract_token_mints([recent_tx])
                        for mint in new_mints:
                            if mint not in self.seen_tokens:
                                self.seen_tokens.add(mint)
                                logger.info(
                                    "New token detected from wallet %s: %s",
                                    wallet_address,
                                    mint,
                                )
                                # Notify all users watching this wallet
                                for snipe in snipes:
                                    try:
                                        await on_token_found(
                                            mint,
                                            snipe["user_id"],
                                            snipe["amount_sol"],
                                        )
                                    except Exception as e:
                                        logger.error(
                                            "Error in on_token_found callback: %s", e
                                        )

                    # Small delay between wallet checks
                    await asyncio.sleep(0.5)

            except Exception as e:
                logger.error("Error in wallet monitor loop: %s", e)

            await asyncio.sleep(interval_seconds)

    def stop(self) -> None:
        """Stop the monitor."""
        self.running = False
        if self._poll_task:
            self._poll_task.cancel()
        logger.info("Wallet monitor stopped")


class TickerMonitor:
    """
    Monitors for new tokens by ticker symbol using DexScreener API.
    """

    def __init__(self):
        self.watched_tickers: Dict[str, List[Dict[str, Any]]] = {}
        # {ticker: [{user_id, amount_sol}, ...]}
        self.seen_pairs: Set[str] = set()
        self.running = False

    def add_ticker_snipe(self, ticker: str, user_id: int, amount_sol: float) -> None:
        """Add a ticker to monitor."""
        ticker = ticker.upper()
        if ticker not in self.watched_tickers:
            self.watched_tickers[ticker] = []
        self.watched_tickers[ticker].append({
            "user_id": user_id,
            "amount_sol": amount_sol,
        })
        logger.debug("Added ticker snipe: %s for user %s @ %s SOL", ticker, user_id, amount_sol)

    async def search_ticker(self, ticker: str) -> Optional[str]:
        """Search for a token by ticker on DexScreener with optimized timeout and caching."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:  # Reduced from 10s to 5s
                # Search DexScreener for the ticker
                resp = await client.get(
                    f"https://api.dexscreener.com/latest/dex/search?q={ticker}",
                )
                resp.raise_for_status()
                data = resp.json()

                # Find Solana pairs (early exit on first match)
                for pair in data.get("pairs", []):
                    if pair.get("chainId") != "solana":
                        continue

                    base_token = pair.get("baseToken", {})
                    if base_token.get("symbol", "").upper() == ticker:
                        mint = base_token.get("address")
                        pair_created = pair.get("pairCreatedAt", 0)
                        # Check if it's a new pair (created within last hour)
                        import time
                        if time.time() * 1000 - pair_created < 3600000:  # 1 hour
                            logger.info("Found new ticker match for %s: %s", ticker, mint)
                            return mint
                return None
        except httpx.TimeoutException:
            logger.warning("DexScreener search timeout for %s (>5s)", ticker)
            return None
        except Exception as e:
            # Only log error once per ticker to avoid spam
            logger.debug("DexScreener search failed for %s: %s", ticker, e)
            return None

    async def poll_tickers(
        self,
        on_token_found: Callable[[str, int, float], Any],
        interval_seconds: int = 10,
    ) -> None:
        """Poll for new tokens matching watched tickers."""
        self.running = True
        logger.debug("Starting ticker monitor polling (interval: %ds)", interval_seconds)

        while self.running:
            try:
                for ticker, snipes in list(self.watched_tickers.items()):
                    if not snipes:
                        continue

                    mint = await self.search_ticker(ticker)
                    if mint and mint not in self.seen_pairs:
                        self.seen_pairs.add(mint)
                        logger.info("New token found for ticker %s: %s", ticker, mint)
                        for snipe in snipes:
                            try:
                                await on_token_found(
                                    mint,
                                    snipe["user_id"],
                                    snipe["amount_sol"],
                                )
                            except Exception as e:
                                logger.error("Error in on_token_found callback: %s", e)

                    await asyncio.sleep(1)  # Rate limit

            except Exception as e:
                logger.error("Error in ticker monitor loop: %s", e)

            await asyncio.sleep(interval_seconds)

    def stop(self) -> None:
        """Stop the monitor."""
        self.running = False


# Global instances
WALLET_MONITOR = WalletMonitor()
TICKER_MONITOR = TickerMonitor()
