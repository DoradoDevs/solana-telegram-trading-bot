from __future__ import annotations

import asyncio
import base64
import math
import time
import socket
from typing import Any, Dict, List, Optional, Tuple

import httpx
from solana.rpc.api import Client
from solana.rpc.types import TxOpts
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

LAMPORTS_PER_SOL = 1_000_000_000
SOL_MINT = "So11111111111111111111111111111111111111112"
JUP_BASE = "https://api.jup.ag/swap/v1"  # New Jupiter API with API key support

# Alternative Jupiter API endpoints (fallbacks)
JUP_ENDPOINTS = [
    "https://api.jup.ag/swap/v1",        # Primary - new API with API key
    "https://quote-api.jup.ag/v6",       # Fallback - public v6 API
]


def _get_jupiter_headers() -> dict:
    """Get headers for Jupiter API requests, including API key if available."""
    from config import ENV
    headers = {"Content-Type": "application/json"}
    if ENV.jupiter_api_key:
        headers["x-api-key"] = ENV.jupiter_api_key
    return headers

# Decimal caching to reduce RPC calls
_DECIMALS_CACHE: Dict[str, Tuple[int, float]] = {}  # mint -> (decimals, timestamp)
_DECIMALS_CACHE_TTL = 3600  # 1 hour cache

# Track working endpoint
_WORKING_ENDPOINT = JUP_BASE


class JupiterError(Exception):
    pass


class RateLimitError(JupiterError):
    """Raised when rate limit is hit"""
    pass


class UnrecoverableError(JupiterError):
    """Raised for errors that should not be retried"""
    pass


async def _test_dns(hostname: str) -> bool:
    """Test if DNS resolution works for a hostname."""
    try:
        loop = asyncio.get_event_loop()
        # Try DNS resolution
        await loop.getaddrinfo(hostname, 443, family=socket.AF_INET)
        return True
    except (socket.gaierror, OSError):
        return False


async def _find_working_endpoint() -> str:
    """Find a working Jupiter API endpoint."""
    global _WORKING_ENDPOINT

    headers = _get_jupiter_headers()

    # Test current working endpoint first
    for endpoint in JUP_ENDPOINTS:
        try:
            # Extract hostname from URL
            from urllib.parse import urlparse
            parsed = urlparse(endpoint)
            hostname = parsed.hostname

            # Test DNS resolution
            if not await _test_dns(hostname):
                continue

            # Test actual API connectivity with headers
            async with httpx.AsyncClient(timeout=5.0) as client:
                # Try health endpoint first, fallback to a test quote
                try:
                    resp = await client.get(f"{endpoint}/health", headers=headers, timeout=5)
                    if resp.status_code == 200:
                        _WORKING_ENDPOINT = endpoint
                        return endpoint
                except Exception:
                    # Health endpoint might not exist, try quote endpoint
                    resp = await client.get(
                        f"{endpoint}/quote",
                        params={"inputMint": SOL_MINT, "outputMint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "amount": "1000000", "slippageBps": "50"},
                        headers=headers,
                        timeout=5
                    )
                    if resp.status_code == 200:
                        _WORKING_ENDPOINT = endpoint
                        return endpoint
        except Exception:
            continue

    # If all fail, return default and let it fail with a proper error
    return JUP_BASE


async def test_jupiter_connectivity() -> dict:
    """
    Test connectivity to Jupiter API.
    Returns dict with status and error details if any.
    """
    import time
    start = time.time()

    # First test: Python DNS resolution (using working endpoint)
    try:
        import socket
        socket.getaddrinfo('public.jupiterapi.com', 443)
    except socket.gaierror as e:
        return {
            "connected": False,
            "error": f"DNS Resolution Failed: {e}",
            "dns_test": "FAILED - Python cannot resolve DNS. Try running as Administrator or check firewall.",
        }
    except Exception as e:
        return {
            "connected": False,
            "error": f"DNS Test Error: {e}",
            "dns_test": "ERROR",
        }

    # DNS works, now test HTTP connection
    headers = _get_jupiter_headers()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{JUP_BASE}/quote",
                params={
                    "inputMint": SOL_MINT,
                    "outputMint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
                    "amount": "1000000",
                    "slippageBps": "50",
                },
                headers=headers,
            )
            elapsed = (time.time() - start) * 1000
            if resp.status_code == 200:
                return {
                    "connected": True,
                    "endpoint": JUP_BASE,
                    "response_time_ms": elapsed,
                    "dns_test": "OK",
                    "api_key_configured": bool(headers.get("x-api-key")),
                }
            else:
                return {
                    "connected": False,
                    "error": f"HTTP {resp.status_code}: {resp.text[:100]}",
                    "dns_test": "OK",
                }
    except Exception as e:
        return {
            "connected": False,
            "error": str(e),
            "dns_test": "OK (but HTTP failed)",
        }


def _rpc_with_rebate(rpc_url: str, rebate_wallet: Optional[str]) -> str:
    if not rebate_wallet:
        return rpc_url
    connector = "&" if "?" in rpc_url else "?"
    return f"{rpc_url}{connector}rebate-address={rebate_wallet}"


def _keypair_from_base58(secret: str) -> Keypair:
    try:
        return Keypair.from_base58_string(secret.strip())
    except Exception as exc:  # pylint: disable=broad-except
        raise JupiterError("Invalid TRADER_PRIVATE_KEY format.") from exc


def _is_rate_limit_error(error_msg: str) -> bool:
    """Check if error message indicates rate limiting."""
    error_lower = error_msg.lower()
    return any(
        phrase in error_lower
        for phrase in ["429", "too many requests", "rate limit", "ratelimit"]
    )


def _is_unrecoverable_error(error_msg: str) -> bool:
    """Check if error should not be retried."""
    error_lower = error_msg.lower()
    return any(
        phrase in error_lower
        for phrase in [
            "slippage tolerance exceeded",
            "insufficient funds",
            "insufficient lamports",
            "0x1",  # Solana error code for insufficient funds
            "custom program error: 0x1",
            "invalid mint",
            "account not found",
        ]
    )


async def _get_quote(
    input_mint: str,
    output_mint: str,
    amount_in_smallest: int,
    slippage_bps: int,
    client: httpx.AsyncClient,
) -> Dict[str, Any]:
    global _WORKING_ENDPOINT

    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": amount_in_smallest,
        "slippageBps": slippage_bps,
        "onlyDirectRoutes": False,
        "asLegacyTransaction": False,
    }

    headers = _get_jupiter_headers()

    # Try with current working endpoint
    try:
        resp = await client.get(f"{_WORKING_ENDPOINT}/quote", params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise JupiterError(data["error"])
        return data
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        # Try to find alternative endpoint
        new_endpoint = await _find_working_endpoint()
        if new_endpoint != _WORKING_ENDPOINT:
            _WORKING_ENDPOINT = new_endpoint
            # Retry with new endpoint
            resp = await client.get(f"{_WORKING_ENDPOINT}/quote", params=params, headers=headers, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            if "error" in data:
                raise JupiterError(data["error"])
            return data
        # If same endpoint or all failed, raise original error
        raise


async def _get_swap_txn(
    quote_resp: Dict[str, Any],
    user_pubkey: str,
    priority_lamports: int,
    jito_micro_lamports: Optional[int],
    client: httpx.AsyncClient,
) -> str:
    global _WORKING_ENDPOINT

    payload = {
        "quoteResponse": quote_resp,
        "userPublicKey": user_pubkey,
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": priority_lamports,
        "asLegacyTransaction": False,
        "useJito": bool(jito_micro_lamports and jito_micro_lamports > 0),
    }
    if jito_micro_lamports and jito_micro_lamports > 0:
        payload["computeUnitPriceMicroLamports"] = jito_micro_lamports

    headers = _get_jupiter_headers()

    # Try with current working endpoint
    try:
        resp = await client.post(f"{_WORKING_ENDPOINT}/swap", json=payload, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise JupiterError(data["error"])
        return data["swapTransaction"]
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        # Try to find alternative endpoint
        new_endpoint = await _find_working_endpoint()
        if new_endpoint != _WORKING_ENDPOINT:
            _WORKING_ENDPOINT = new_endpoint
            # Retry with new endpoint
            resp = await client.post(f"{_WORKING_ENDPOINT}/swap", json=payload, headers=headers, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            if "error" in data:
                raise JupiterError(data["error"])
            return data["swapTransaction"]
        # If same endpoint or all failed, raise original error
        raise


async def _get_mint_decimals(rpc_url: str, mint: str) -> int:
    """Get token decimals with caching to reduce RPC calls."""
    # SOL always has 9 decimals
    if mint == SOL_MINT:
        return 9

    # Check cache
    now = time.time()
    if mint in _DECIMALS_CACHE:
        decimals, timestamp = _DECIMALS_CACHE[mint]
        if now - timestamp < _DECIMALS_CACHE_TTL:
            return decimals

    # Fetch from RPC
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTokenSupply",
        "params": [mint],
    }
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as session:
        resp = await session.post(rpc_url, json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        decimals = data["result"]["value"]["decimals"]

        # Cache result
        _DECIMALS_CACHE[mint] = (decimals, now)
        return decimals


async def _get_token_balance(
    rpc_url: str, owner: str, mint: str
) -> Tuple[float, int]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTokenAccountsByOwner",
        "params": [
            owner,
            {"mint": mint},
            {"encoding": "jsonParsed"},
        ],
    }
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as session:
        resp = await session.post(rpc_url, json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        accounts: List[Dict[str, Any]] = data["result"]["value"]
        total = 0.0
        decimals = 0
        for acc in accounts:
            info = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            ui_amount = info.get("uiAmount")
            if ui_amount is not None:
                total += float(ui_amount)
            decimals = int(info["decimals"])
        return total, decimals


async def _verify_token_balance(
    rpc_url: str, owner: str, mint: str, expected_min: float = 0, max_retries: int = 5
) -> float:
    """
    Verify token balance with retries (balance may take time to update on-chain).
    Returns the actual balance found.
    """
    for attempt in range(max_retries):
        try:
            balance, _ = await _get_token_balance(rpc_url, owner, mint)
            if balance > expected_min:
                return balance
            # Balance not yet updated, wait and retry
            if attempt < max_retries - 1:
                await asyncio.sleep(1)
        except Exception:
            if attempt < max_retries - 1:
                await asyncio.sleep(1)
            else:
                raise
    # Return whatever balance we found on last attempt
    balance, _ = await _get_token_balance(rpc_url, owner, mint)
    return balance


async def get_sol_balance(rpc_url: str, owner: str) -> float:
    """Get SOL balance for a wallet address."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getBalance",
        "params": [owner],
    }
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as session:
        resp = await session.post(rpc_url, json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        lamports = data["result"]["value"]
        return lamports / LAMPORTS_PER_SOL


async def get_all_token_balances(rpc_url: str, owner: str) -> List[Dict[str, Any]]:
    """
    Get all SPL token balances for a wallet.
    Returns list of {mint, balance, decimals, uiAmount}.
    """
    import logging
    logger = logging.getLogger(__name__)

    # Check BOTH regular Token Program AND Token-2022 (Token Extensions)
    programs = [
        ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "SPL Token"),
        ("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb", "Token-2022")
    ]

    all_holdings = []

    for program_id, program_name in programs:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTokenAccountsByOwner",
            "params": [
                owner,
                {"programId": program_id},
                {"encoding": "jsonParsed"},
            ],
        }
        try:
            async with httpx.AsyncClient() as session:
                resp = await session.post(rpc_url, json=payload, timeout=15)
                resp.raise_for_status()
                data = resp.json()

                if "error" in data:
                    logger.error(f"RPC error getting {program_name} balances: {data['error']}")
                    continue

                accounts = data.get("result", {}).get("value", [])
                logger.info(f"{program_name}: {len(accounts)} token accounts for {owner[:8]}")

                for acc in accounts:
                    info = acc["account"]["data"]["parsed"]["info"]
                    token_amount = info["tokenAmount"]
                    ui_amount = float(token_amount.get("uiAmount") or 0)
                    mint = info["mint"]

                    if ui_amount > 0:
                        all_holdings.append({
                            "mint": mint,
                            "balance": int(token_amount["amount"]),
                            "decimals": int(token_amount["decimals"]),
                            "uiAmount": ui_amount,
                        })
                        logger.info(f"{program_name} token {mint[:8]}...{mint[-6:]}: {ui_amount:,.0f}")

        except Exception as e:
            logger.error(f"Error fetching {program_name} balances: {e}", exc_info=True)
            continue

    logger.info(f"Total tokens found: {len(all_holdings)} (across both programs)")
    return all_holdings


async def get_token_metadata(token_mint: str) -> Optional[Dict[str, str]]:
    """
    Fetch token metadata (name, symbol) from Jupiter's token list.
    Returns {name, symbol} or None if not found.
    """
    try:
        async with httpx.AsyncClient() as session:
            resp = await session.get(
                f"https://token.jup.ag/strict",
                timeout=10,
            )
            resp.raise_for_status()
            tokens = resp.json()

            for token in tokens:
                if token.get("address") == token_mint:
                    return {
                        "name": token.get("name", "Unknown"),
                        "symbol": token.get("symbol", "???"),
                        "decimals": token.get("decimals", 9),
                    }
        return None
    except Exception:
        return None


async def confirm_transaction(rpc_url: str, signature: str, max_attempts: int = 30) -> bool:
    """
    Wait for transaction confirmation on-chain.
    Returns True if confirmed, False if failed/timeout.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getSignatureStatuses",
        "params": [[signature], {"searchTransactionHistory": True}],
    }

    for attempt in range(max_attempts):
        try:
            async with httpx.AsyncClient() as session:
                resp = await session.post(rpc_url, json=payload, timeout=10)
                resp.raise_for_status()
                data = resp.json()
                statuses = data.get("result", {}).get("value", [])
                if statuses and statuses[0]:
                    status = statuses[0]
                    if status.get("err"):
                        return False  # Transaction failed
                    if status.get("confirmationStatus") in ["confirmed", "finalized"]:
                        return True
        except Exception:
            pass
        await asyncio.sleep(1)  # Wait 1 second between checks
    return False  # Timeout


async def transfer_sol(
    rpc_url: str,
    from_secret: str,
    to_address: str,
    amount_sol: float,
) -> Optional[str]:
    """
    Transfer SOL from one wallet to another (for fee collection).
    Returns transaction signature if successful, None otherwise.
    """
    if amount_sol <= 0:
        return None

    try:
        from solders.pubkey import Pubkey
        from solders.system_program import TransferParams, transfer
        from solders.message import Message
        from solders.transaction import Transaction
        from solana.rpc.commitment import Confirmed

        kp = _keypair_from_base58(from_secret)
        to_pubkey = Pubkey.from_string(to_address)
        lamports = math.floor(amount_sol * LAMPORTS_PER_SOL)

        # Get recent blockhash
        rpc = Client(rpc_url)
        blockhash_resp = await asyncio.to_thread(rpc.get_latest_blockhash, Confirmed)
        recent_blockhash = blockhash_resp.value.blockhash

        # Create transfer instruction
        transfer_ix = transfer(
            TransferParams(
                from_pubkey=kp.pubkey(),
                to_pubkey=to_pubkey,
                lamports=lamports,
            )
        )

        # Build and sign transaction
        msg = Message.new_with_blockhash([transfer_ix], kp.pubkey(), recent_blockhash)
        tx = Transaction([kp], msg, recent_blockhash)

        # Send transaction
        resp = await asyncio.to_thread(rpc.send_transaction, tx)
        return str(resp.value)

    except Exception:
        # Fee collection is non-critical, don't fail the trade
        return None


async def swap_tokens(
    rpc_url: str,
    rebate_wallet: Optional[str],
    trader_secret: str,
    input_mint: str,
    output_mint: str,
    amount_in: float,
    slippage_bps: int,
    priority_lamports: int = 0,
    jito_micro_lamports: Optional[int] = None,
    max_retries: int = 3,
) -> Tuple[str, str, int]:
    """
    Execute a swap via Jupiter with comprehensive retry logic and error handling.

    Returns: (tx_signature, human_readable_amount, out_amount_smallest)
    """
    if amount_in <= 0:
        raise UnrecoverableError("Amount must be greater than zero.")

    # Validate RPC URL
    if not rpc_url:
        raise UnrecoverableError("RPC URL is not configured. Please set HELIUS_RPC_URL in your .env file.")
    if not rpc_url.startswith(("http://", "https://")):
        raise UnrecoverableError(f"Invalid RPC URL format: {rpc_url}. URL must start with http:// or https://")

    kp = _keypair_from_base58(trader_secret)
    amount_smallest = math.floor(amount_in * LAMPORTS_PER_SOL)

    last_error: Optional[Exception] = None
    rate_limit_backoff = 2  # Start with 2 seconds

    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as session:
                # Get quote from Jupiter
                try:
                    quote = await _get_quote(input_mint, output_mint, amount_smallest, slippage_bps, session)
                except httpx.HTTPStatusError as e:
                    error_msg = str(e)
                    # Check for rate limiting
                    if _is_rate_limit_error(error_msg) or e.response.status_code == 429:
                        if attempt < max_retries - 1:
                            print(f"⚠️  Rate limited by Jupiter API, waiting {rate_limit_backoff}s before retry...")
                            await asyncio.sleep(rate_limit_backoff)
                            rate_limit_backoff = min(30, rate_limit_backoff * 2)  # Exponential backoff, max 30s
                            continue
                        raise RateLimitError("Jupiter API rate limit exceeded. Please try again later.")
                    raise JupiterError(f"Failed to get quote from Jupiter API: {error_msg}") from e
                except Exception as e:
                    error_msg = str(e)
                    if _is_unrecoverable_error(error_msg):
                        raise UnrecoverableError(f"Quote failed: {error_msg}") from e
                    raise JupiterError(f"Failed to get quote: {error_msg}") from e

                # Get swap transaction from Jupiter
                try:
                    swap_tx_b64 = await _get_swap_txn(
                        quote,
                        str(kp.pubkey()),
                        priority_lamports=priority_lamports,
                        jito_micro_lamports=jito_micro_lamports,
                        client=session,
                    )
                except httpx.HTTPStatusError as e:
                    error_msg = str(e)
                    if _is_rate_limit_error(error_msg) or e.response.status_code == 429:
                        if attempt < max_retries - 1:
                            print(f"⚠️  Rate limited by Jupiter API, waiting {rate_limit_backoff}s before retry...")
                            await asyncio.sleep(rate_limit_backoff)
                            rate_limit_backoff = min(30, rate_limit_backoff * 2)
                            continue
                        raise RateLimitError("Jupiter API rate limit exceeded. Please try again later.")
                    raise JupiterError(f"Failed to get swap transaction: {error_msg}") from e
                except Exception as e:
                    error_msg = str(e)
                    if _is_unrecoverable_error(error_msg):
                        raise UnrecoverableError(f"Swap transaction failed: {error_msg}") from e
                    raise JupiterError(f"Failed to get swap transaction: {error_msg}") from e

            # Deserialize and sign transaction
            try:
                raw_tx = base64.b64decode(swap_tx_b64)
                txn = VersionedTransaction.from_bytes(raw_tx)
                signed = VersionedTransaction(txn.message, [kp])
            except Exception as e:
                raise JupiterError(f"Failed to deserialize/sign transaction: {str(e)}") from e

            # Send transaction to Solana RPC
            try:
                rpc = Client(rpc_url)
                # Skip preflight to avoid blockhash validation issues (Jupiter already validates)
                opts = TxOpts(skip_preflight=True)
                resp = await asyncio.to_thread(rpc.send_raw_transaction, bytes(signed), opts)
                sig = str(resp.value)
                out_amt = int(quote.get("outAmount", 0))
                return sig, f"{amount_in} -> {output_mint[:8]}...", out_amt
            except Exception as e:
                error_msg = str(e)
                # Check for unrecoverable RPC errors
                if _is_unrecoverable_error(error_msg):
                    raise UnrecoverableError(f"Transaction rejected: {error_msg}") from e
                # Check for rate limiting from RPC
                if _is_rate_limit_error(error_msg):
                    if attempt < max_retries - 1:
                        print(f"⚠️  RPC rate limited, waiting {rate_limit_backoff}s before retry...")
                        await asyncio.sleep(rate_limit_backoff)
                        rate_limit_backoff = min(30, rate_limit_backoff * 2)
                        continue
                    raise RateLimitError("RPC rate limit exceeded. Consider using a custom RPC endpoint.")
                # Retryable RPC error
                raise JupiterError(f"Failed to send transaction (attempt {attempt + 1}/{max_retries}): {error_msg}") from e

        except (UnrecoverableError, RateLimitError):
            # Don't retry unrecoverable errors or rate limits that exceeded max retries
            raise
        except (httpx.RequestError, httpx.TimeoutException) as e:
            last_error = e
            if attempt < max_retries - 1:
                backoff = 0.5 * (2 ** attempt)  # Exponential backoff: 0.5s, 1s, 2s
                await asyncio.sleep(backoff)
                continue
            raise JupiterError(f"Network error after {max_retries} attempts: {str(e)}") from e
        except JupiterError:
            # Re-raise Jupiter errors without modification
            raise
        except Exception as e:
            last_error = e
            error_msg = str(e)
            if _is_unrecoverable_error(error_msg):
                raise UnrecoverableError(error_msg) from e
            if attempt < max_retries - 1:
                backoff = 0.5 * (2 ** attempt)
                await asyncio.sleep(backoff)
                continue

    # Should not reach here, but just in case
    raise JupiterError(f"Transaction failed after {max_retries} attempts: {last_error}")


async def buy_token(
    rpc_url: str,
    rebate_wallet: Optional[str],
    trader_secret: str,
    token_mint: str,
    amount_sol: float,
    slippage_bps: int,
    priority_lamports: int = 0,
    jito_micro_lamports: Optional[int] = None,
) -> Tuple[str, int]:
    sig, _, out_amt = await swap_tokens(
        rpc_url=rpc_url,
        rebate_wallet=rebate_wallet,
        trader_secret=trader_secret,
        input_mint=SOL_MINT,
        output_mint=token_mint,
        amount_in=amount_sol,
        slippage_bps=slippage_bps,
        priority_lamports=priority_lamports,
        jito_micro_lamports=jito_micro_lamports,
    )
    return sig, out_amt


async def sell_token(
    rpc_url: str,
    rebate_wallet: Optional[str],
    trader_secret: str,
    token_mint: str,
    percent: float,
    slippage_bps: int,
    priority_lamports: int = 0,
    jito_micro_lamports: Optional[int] = None,
    max_retries: int = 3,
) -> Tuple[str, float]:
    """
    Sell a percentage of token balance for SOL with retry logic.

    Returns: (tx_signature, sol_received_estimate)
    """
    if percent <= 0 or percent > 100:
        raise UnrecoverableError("Percent must be between 0 and 100.")

    # Validate RPC URL
    if not rpc_url:
        raise UnrecoverableError("RPC URL is not configured. Please set HELIUS_RPC_URL in your .env file.")
    if not rpc_url.startswith(("http://", "https://")):
        raise UnrecoverableError(f"Invalid RPC URL format: {rpc_url}. URL must start with http:// or https://")

    kp = _keypair_from_base58(trader_secret)
    owner = str(kp.pubkey())

    # Get current token balance
    balance, decimals = await _get_token_balance(rpc_url, owner, token_mint)
    if balance <= 0:
        raise UnrecoverableError("No token balance to sell.")

    # Calculate amount to sell
    amount_tokens = balance * (percent / 100)
    amount_smallest = math.floor(amount_tokens * (10 ** decimals))

    if amount_smallest <= 0:
        raise UnrecoverableError(f"Calculated sell amount too small: {amount_tokens}")

    # Manually execute swap with retry logic (similar to swap_tokens but with token->SOL specifics)
    last_error: Optional[Exception] = None
    rate_limit_backoff = 2

    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as session:
                # Get quote from Jupiter
                try:
                    quote = await _get_quote(token_mint, SOL_MINT, amount_smallest, slippage_bps, session)
                except httpx.HTTPStatusError as e:
                    error_msg = str(e)
                    if _is_rate_limit_error(error_msg) or e.response.status_code == 429:
                        if attempt < max_retries - 1:
                            await asyncio.sleep(rate_limit_backoff)
                            rate_limit_backoff = min(30, rate_limit_backoff * 2)
                            continue
                        raise RateLimitError("Jupiter API rate limit exceeded. Please try again later.")
                    raise JupiterError(f"Failed to get quote: {error_msg}") from e
                except Exception as e:
                    error_msg = str(e)
                    if _is_unrecoverable_error(error_msg):
                        raise UnrecoverableError(f"Quote failed: {error_msg}") from e
                    raise JupiterError(f"Failed to get quote: {error_msg}") from e

                # Get swap transaction
                try:
                    swap_tx_b64 = await _get_swap_txn(
                        quote,
                        owner,
                        priority_lamports=priority_lamports,
                        jito_micro_lamports=jito_micro_lamports,
                        client=session,
                    )
                except httpx.HTTPStatusError as e:
                    error_msg = str(e)
                    if _is_rate_limit_error(error_msg) or e.response.status_code == 429:
                        if attempt < max_retries - 1:
                            await asyncio.sleep(rate_limit_backoff)
                            rate_limit_backoff = min(30, rate_limit_backoff * 2)
                            continue
                        raise RateLimitError("Jupiter API rate limit exceeded. Please try again later.")
                    raise JupiterError(f"Failed to get swap transaction: {error_msg}") from e
                except Exception as e:
                    error_msg = str(e)
                    if _is_unrecoverable_error(error_msg):
                        raise UnrecoverableError(f"Swap transaction failed: {error_msg}") from e
                    raise JupiterError(f"Failed to get swap transaction: {error_msg}") from e

            # Deserialize and sign
            try:
                raw_tx = base64.b64decode(swap_tx_b64)
                txn = VersionedTransaction.from_bytes(raw_tx)
                signed = VersionedTransaction(txn.message, [kp])
            except Exception as e:
                raise JupiterError(f"Failed to deserialize/sign transaction: {str(e)}") from e

            # Send transaction
            try:
                rpc = Client(rpc_url)
                # Skip preflight to avoid blockhash validation issues (Jupiter already validates)
                opts = TxOpts(skip_preflight=True)
                resp = await asyncio.to_thread(rpc.send_raw_transaction, bytes(signed), opts)
                sig = str(resp.value)
                out_amt_lamports = int(quote.get("outAmount", 0))
                sol_received = out_amt_lamports / LAMPORTS_PER_SOL
                return sig, sol_received
            except Exception as e:
                error_msg = str(e)
                if _is_unrecoverable_error(error_msg):
                    raise UnrecoverableError(f"Transaction rejected: {error_msg}") from e
                if _is_rate_limit_error(error_msg):
                    if attempt < max_retries - 1:
                        await asyncio.sleep(rate_limit_backoff)
                        rate_limit_backoff = min(30, rate_limit_backoff * 2)
                        continue
                    raise RateLimitError("RPC rate limit exceeded. Consider using a custom RPC endpoint.")
                raise JupiterError(f"Failed to send transaction (attempt {attempt + 1}/{max_retries}): {error_msg}") from e

        except (UnrecoverableError, RateLimitError):
            raise
        except (httpx.RequestError, httpx.TimeoutException) as e:
            last_error = e
            if attempt < max_retries - 1:
                backoff = 0.5 * (2 ** attempt)
                await asyncio.sleep(backoff)
                continue
            raise JupiterError(f"Network error after {max_retries} attempts: {str(e)}") from e
        except JupiterError:
            raise
        except Exception as e:
            last_error = e
            error_msg = str(e)
            if _is_unrecoverable_error(error_msg):
                raise UnrecoverableError(error_msg) from e
            if attempt < max_retries - 1:
                backoff = 0.5 * (2 ** attempt)
                await asyncio.sleep(backoff)
                continue

    raise JupiterError(f"Sell failed after {max_retries} attempts: {last_error}")
