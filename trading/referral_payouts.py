"""
Batched referral payout system.
Pays out accumulated referral balances every 24 hours.
"""
import logging
import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from utils.store import InMemoryStore

from config import ENV
from trading.jupiter import transfer_sol
from database import repo

logger = logging.getLogger(__name__)

MIN_PAYOUT_THRESHOLD = 0.02  # Minimum 0.02 SOL to trigger payout


async def payout_referrals(store: "InMemoryStore") -> None:
    """
    Process all pending referral payouts.
    Called every 24 hours by background task.
    """
    logger.info("Starting referral payout batch...")

    payout_count = 0
    total_paid = 0.0
    errors = []

    # Check all users for pending balances
    for user_id in list(store._settings.keys()):
        try:
            settings = store.get_settings(user_id)

            # Skip if no pending balance or below threshold
            if settings.pending_referral_balance_sol < MIN_PAYOUT_THRESHOLD:
                continue

            # Skip if no payout wallet set
            if not settings.referral_payout_wallet:
                logger.warning(f"User {user_id} has {settings.pending_referral_balance_sol:.6f} SOL pending but no payout wallet set")
                continue

            # Get referral wallet to send from
            if not ENV.referral_wallet_secret:
                logger.error("No referral wallet secret configured, cannot send payouts")
                break

            # Send payout (keep 2% reserve for gas fees)
            amount = settings.pending_referral_balance_sol * 0.98
            try:
                sig = await transfer_sol(
                    rpc_url=ENV.helius_rpc_url,
                    from_secret=ENV.referral_wallet_secret,
                    to_pubkey=settings.referral_payout_wallet,
                    amount_sol=amount,
                )

                if sig:
                    # Reset pending balance
                    settings.pending_referral_balance_sol = 0.0
                    repo.save_user(user_id, settings)

                    payout_count += 1
                    total_paid += amount
                    logger.info(f"Paid {amount:.6f} SOL to user {user_id} (wallet: {settings.referral_payout_wallet[:8]}...{settings.referral_payout_wallet[-4:]}), sig: {sig}")
                else:
                    errors.append(f"User {user_id}: Transaction failed")

            except Exception as e:
                errors.append(f"User {user_id}: {str(e)}")
                logger.error(f"Payout failed for user {user_id}: {e}", exc_info=True)

        except Exception as e:
            logger.error(f"Error processing user {user_id}: {e}", exc_info=True)

    # Summary
    logger.info(f"Referral payout batch complete: {payout_count} payouts, {total_paid:.6f} SOL total")
    if errors:
        logger.warning(f"Payout errors ({len(errors)}): {errors}")


async def referral_payout_loop(store: "InMemoryStore") -> None:
    """
    Background task that runs every 24 hours to payout referrals.
    """
    logger.info("Referral payout task started (runs every 24 hours)")

    while True:
        try:
            await asyncio.sleep(86400)  # 24 hours
            await payout_referrals(store)
        except asyncio.CancelledError:
            logger.info("Referral payout task cancelled")
            break
        except Exception as e:
            logger.error(f"Error in referral payout loop: {e}", exc_info=True)
            # Continue running even if one iteration fails
