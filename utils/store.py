from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional

from utils.wallets import WalletRecord
from utils.positions import Position


@dataclass
class SnipeJob:
    ca: str
    amount_sol: float
    created_at: float = 0  # Timestamp when snipe was created
    expires_at: float = 0  # Timestamp when snipe expires (1 hour after creation)

    def __post_init__(self):
        """Set timestamps if not provided."""
        import time
        if self.created_at == 0:
            self.created_at = time.time()
        if self.expires_at == 0:
            self.expires_at = self.created_at + 3600  # 1 hour expiry

    def is_expired(self) -> bool:
        """Check if this snipe has expired."""
        import time
        return time.time() > self.expires_at


@dataclass
class TickerSnipe:
    ticker: str
    amount_sol: float
    created_at: float = 0
    expires_at: float = 0

    def __post_init__(self):
        import time
        if self.created_at == 0:
            self.created_at = time.time()
        if self.expires_at == 0:
            self.expires_at = self.created_at + 3600  # 1 hour expiry

    def is_expired(self) -> bool:
        import time
        return time.time() > self.expires_at


@dataclass
class WalletSnipe:
    wallet: str
    amount_sol: float
    created_at: float = 0
    expires_at: float = 0

    def __post_init__(self):
        import time
        if self.created_at == 0:
            self.created_at = time.time()
        if self.expires_at == 0:
            self.expires_at = self.created_at + 3600  # 1 hour expiry

    def is_expired(self) -> bool:
        import time
        return time.time() > self.expires_at


@dataclass
class LimitOrder:
    ca: str
    target_price_sol: float
    percent: float  # percent of holdings to sell


@dataclass
class StopLossOrder:
    ca: str
    trigger_price_sol: float  # sell when price drops to this
    percent: float  # percent to sell


@dataclass
class TrailingStopOrder:
    ca: str
    trail_percent: float  # e.g., 20 means sell if price drops 20% from peak
    peak_price_sol: float  # highest price seen since order created
    percent: float  # percent to sell


@dataclass
class DCAOrder:
    ca: str
    total_sol: float  # total SOL to invest
    num_orders: int  # number of buys to spread across
    interval_seconds: int  # time between buys
    amount_per_order: float  # SOL per order (calculated)
    orders_executed: int = 0  # how many buys completed
    next_buy_time: float = 0  # timestamp for next buy


@dataclass
class MigrationSnipe:
    """Auto-buy when token migrates from Pump.fun to Raydium."""
    ca: str  # Token CA to watch
    amount_sol: float  # Amount to buy on migration
    is_active: bool = True


@dataclass
class DevWalletSnipe:
    """Auto-buy when a dev wallet deploys a new token."""
    dev_wallet: str  # Dev wallet to monitor
    amount_sol: float  # Amount to buy on new token launch
    is_active: bool = True  # Whether to monitor


@dataclass
class UserSettings:
    auto_buy_enabled: bool = False
    auto_buy_amount: float = 0.1  # SOL
    slippage: float = 10.0
    priority_fee_lamports: int = 1000000  # 0.001 SOL default
    mev_protection: bool = True
    # Buy/Sell specific settings
    buy_slippage: float = 10.0  # Buy-specific slippage
    sell_slippage: float = 10.0  # Sell-specific slippage
    buy_presets: List[float] = field(default_factory=lambda: [0.1, 0.5, 1.0])  # SOL amounts
    sell_presets: List[float] = field(default_factory=lambda: [25.0, 50.0, 100.0])  # Percentages
    confirm_trades: bool = True  # Require confirmation before trade
    language: str = "en"  # User language
    # Wallet and trading data
    wallets: List[WalletRecord] = field(default_factory=list)
    active_wallet_idx: int = 0
    snipes: List[SnipeJob] = field(default_factory=list)
    ticker_snipes: List[TickerSnipe] = field(default_factory=list)
    wallet_snipes: List[WalletSnipe] = field(default_factory=list)
    limit_orders: List[LimitOrder] = field(default_factory=list)
    stop_loss_orders: List[StopLossOrder] = field(default_factory=list)
    trailing_stops: List[TrailingStopOrder] = field(default_factory=list)
    dca_orders: List[DCAOrder] = field(default_factory=list)
    migration_snipes: List[MigrationSnipe] = field(default_factory=list)
    dev_wallet_snipes: List[DevWalletSnipe] = field(default_factory=list)
    positions: List[Position] = field(default_factory=list)
    # Referral system
    referred_by: Optional[int] = None  # User ID of referrer
    referrals: List[int] = field(default_factory=list)  # List of referred user IDs
    referral_earnings_sol: float = 0.0  # Total SOL earned from referrals (all-time)
    pending_referral_balance_sol: float = 0.0  # Pending balance awaiting payout
    referral_payout_wallet: Optional[str] = None  # Wallet address for referral payouts
    total_fees_paid_sol: float = 0.0  # Total fees user has paid

    def to_dict(self) -> Dict:
        return {
            "auto_buy_enabled": self.auto_buy_enabled,
            "auto_buy_amount": self.auto_buy_amount,
            "slippage": self.slippage,
            "priority_fee_lamports": self.priority_fee_lamports,
            "mev_protection": self.mev_protection,
            "buy_slippage": self.buy_slippage,
            "sell_slippage": self.sell_slippage,
            "buy_presets": self.buy_presets,
            "sell_presets": self.sell_presets,
            "confirm_trades": self.confirm_trades,
            "language": self.language,
            "wallets": [asdict(w) for w in self.wallets],
            "active_wallet_idx": self.active_wallet_idx,
            "snipes": [asdict(s) for s in self.snipes],
            "ticker_snipes": [asdict(s) for s in self.ticker_snipes],
            "wallet_snipes": [asdict(s) for s in self.wallet_snipes],
            "limit_orders": [asdict(o) for o in self.limit_orders],
            "stop_loss_orders": [asdict(o) for o in self.stop_loss_orders],
            "trailing_stops": [asdict(o) for o in self.trailing_stops],
            "dca_orders": [asdict(o) for o in self.dca_orders],
            "migration_snipes": [asdict(s) for s in self.migration_snipes],
            "dev_wallet_snipes": [asdict(s) for s in self.dev_wallet_snipes],
            "positions": [p.to_dict() for p in self.positions],
            "referred_by": self.referred_by,
            "referrals": self.referrals,
            "referral_earnings_sol": self.referral_earnings_sol,
            "pending_referral_balance_sol": self.pending_referral_balance_sol,
            "referral_payout_wallet": self.referral_payout_wallet,
            "total_fees_paid_sol": self.total_fees_paid_sol,
        }

    @classmethod
    def from_dict(cls, data: Dict) -> "UserSettings":
        us = cls()
        us.auto_buy_enabled = data.get("auto_buy_enabled", False)
        us.auto_buy_amount = data.get("auto_buy_amount", 0.1)
        us.slippage = data.get("slippage", 10.0)
        us.priority_fee_lamports = data.get("priority_fee_lamports", 1000000)
        us.mev_protection = data.get("mev_protection", True)
        us.buy_slippage = data.get("buy_slippage", 10.0)
        us.sell_slippage = data.get("sell_slippage", 10.0)
        us.buy_presets = data.get("buy_presets", [0.1, 0.5, 1.0])
        us.sell_presets = data.get("sell_presets", [25.0, 50.0, 100.0])
        us.confirm_trades = data.get("confirm_trades", True)
        us.language = data.get("language", "en")
        us.active_wallet_idx = data.get("active_wallet_idx", 0)
        us.wallets = [WalletRecord(**w) for w in data.get("wallets", [])]
        us.snipes = [SnipeJob(**s) for s in data.get("snipes", [])]
        us.ticker_snipes = [TickerSnipe(**s) for s in data.get("ticker_snipes", [])]
        us.wallet_snipes = [WalletSnipe(**s) for s in data.get("wallet_snipes", [])]
        us.limit_orders = [LimitOrder(**o) for o in data.get("limit_orders", [])]
        us.stop_loss_orders = [StopLossOrder(**o) for o in data.get("stop_loss_orders", [])]
        us.trailing_stops = [TrailingStopOrder(**o) for o in data.get("trailing_stops", [])]
        us.dca_orders = [DCAOrder(**o) for o in data.get("dca_orders", [])]
        us.migration_snipes = [MigrationSnipe(**s) for s in data.get("migration_snipes", [])]
        us.dev_wallet_snipes = [DevWalletSnipe(**s) for s in data.get("dev_wallet_snipes", [])]
        us.positions = [Position.from_dict(p) for p in data.get("positions", [])]
        us.referred_by = data.get("referred_by")
        us.referrals = data.get("referrals", [])
        us.referral_earnings_sol = data.get("referral_earnings_sol", 0.0)
        us.pending_referral_balance_sol = data.get("pending_referral_balance_sol", 0.0)
        us.referral_payout_wallet = data.get("referral_payout_wallet")
        us.total_fees_paid_sol = data.get("total_fees_paid_sol", 0.0)
        return us


class InMemoryStore:
    """In-memory store with SQLite persistence."""

    def __init__(self) -> None:
        self._settings: Dict[int, UserSettings] = {}
        self._loaded = False

    def _ensure_loaded(self) -> None:
        """Lazy load all users from database on first access."""
        if not self._loaded:
            from database import repo
            self._settings = repo.load_all()
            self._loaded = True

    def _save(self, user_id: int) -> None:
        """Auto-save user settings to database."""
        from database import repo
        if user_id in self._settings:
            repo.save_user(user_id, self._settings[user_id])

    def get_settings(self, user_id: int) -> UserSettings:
        self._ensure_loaded()
        if user_id not in self._settings:
            self._settings[user_id] = UserSettings()
            self._save(user_id)
        return self._settings[user_id]

    def toggle_auto_buy(self, user_id: int) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.auto_buy_enabled = not settings.auto_buy_enabled
        self._save(user_id)
        return settings

    def set_auto_buy_amount(self, user_id: int, amount: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.auto_buy_amount = max(amount, 0.0)
        self._save(user_id)
        return settings

    def set_slippage(self, user_id: int, slippage: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.slippage = max(slippage, 0.0)
        self._save(user_id)
        return settings

    def add_wallet(self, user_id: int, wallet: WalletRecord) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.wallets.append(wallet)
        settings.active_wallet_idx = len(settings.wallets) - 1
        self._save(user_id)
        return settings

    def set_active_wallet(self, user_id: int, idx: int) -> Optional[WalletRecord]:
        settings = self.get_settings(user_id)
        if 0 <= idx < len(settings.wallets):
            settings.active_wallet_idx = idx
            self._save(user_id)
            return settings.wallets[idx]
        return None

    def delete_wallet(self, user_id: int, idx: int) -> bool:
        """Delete wallet at index. Returns True if successful."""
        settings = self.get_settings(user_id)
        if not (0 <= idx < len(settings.wallets)):
            return False

        # Remove the wallet
        settings.wallets.pop(idx)

        # Adjust active wallet index if needed
        if not settings.wallets:
            # No wallets left
            settings.active_wallet_idx = 0
        elif settings.active_wallet_idx >= len(settings.wallets):
            # Active index out of bounds, set to last wallet
            settings.active_wallet_idx = len(settings.wallets) - 1
        elif settings.active_wallet_idx > idx:
            # Active wallet was after deleted wallet, shift index down
            settings.active_wallet_idx -= 1

        self._save(user_id)
        return True

    def get_active_wallet(self, user_id: int) -> Optional[WalletRecord]:
        settings = self.get_settings(user_id)
        if not settings.wallets:
            return None
        return settings.wallets[min(settings.active_wallet_idx, len(settings.wallets) - 1)]

    def add_snipe(self, user_id: int, ca: str, amount_sol: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.snipes.append(SnipeJob(ca=ca, amount_sol=amount_sol))
        self._save(user_id)
        return settings

    def pop_snipe(self, user_id: int, ca: str) -> Optional[SnipeJob]:
        settings = self.get_settings(user_id)
        for idx, job in enumerate(settings.snipes):
            if job.ca == ca:
                result = settings.snipes.pop(idx)
                self._save(user_id)
                return result
        return None

    def add_ticker_snipe(self, user_id: int, ticker: str, amount_sol: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.ticker_snipes.append(TickerSnipe(ticker=ticker.lower(), amount_sol=amount_sol))
        self._save(user_id)
        return settings

    def add_wallet_snipe(self, user_id: int, wallet: str, amount_sol: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.wallet_snipes.append(WalletSnipe(wallet=wallet, amount_sol=amount_sol))
        self._save(user_id)
        return settings

    def add_limit_order(self, user_id: int, ca: str, target_price_sol: float, percent: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.limit_orders.append(
            LimitOrder(ca=ca, target_price_sol=target_price_sol, percent=percent)
        )
        self._save(user_id)
        return settings

    def add_position(self, user_id: int, pos: Position) -> UserSettings:
        settings = self.get_settings(user_id)

        # Get the active wallet address for wallet isolation
        active_wallet = self.get_active_wallet(user_id)
        wallet_address = active_wallet.public_key if active_wallet else None

        # Set wallet_address on the position if not already set
        if pos.wallet_address is None:
            pos.wallet_address = wallet_address

        # Check if there's already an open position for this CA AND wallet
        existing_pos = None
        for p in settings.positions:
            if p.ca == pos.ca and not p.closed and p.wallet_address == wallet_address:
                existing_pos = p
                break

        if existing_pos:
            # Merge into existing position: add entry SOL and token amounts
            existing_pos.entry_sol += pos.entry_sol
            existing_pos.amount_tokens += pos.amount_tokens
            # Keep the original entry timestamp (first buy)
        else:
            # No existing open position, create new one
            settings.positions.append(pos)

        self._save(user_id)
        return settings

    def close_position(self, user_id: int, ca: str, exit_sol: float, percent_sold: float = 100.0, wallet_address: Optional[str] = None) -> None:
        """
        Update position after a sell.
        - If percent_sold == 100: close the position completely
        - If percent_sold < 100: reduce entry_sol proportionally and keep open
        - If wallet_address is provided, only close positions for that wallet
        """
        settings = self.get_settings(user_id)

        # Get the active wallet address for wallet isolation if not provided
        if wallet_address is None:
            active_wallet = self.get_active_wallet(user_id)
            wallet_address = active_wallet.public_key if active_wallet else None

        for pos in settings.positions:
            # Match by CA and wallet address
            # For backward compatibility: positions with wallet_address=None can be closed by any wallet
            wallet_matches = (pos.wallet_address == wallet_address or pos.wallet_address is None)
            if not pos.closed and pos.ca == ca and wallet_matches:
                if percent_sold >= 100.0:
                    # Full sell - close position
                    pos.closed = True
                    pos.exit_sol = exit_sol
                    pos.pnl_sol = (exit_sol - pos.entry_sol)
                else:
                    # Partial sell - reduce entry proportionally
                    sold_fraction = percent_sold / 100.0
                    entry_sold = pos.entry_sol * sold_fraction
                    pos.entry_sol -= entry_sold  # Reduce remaining entry
                    pos.amount_tokens *= (1 - sold_fraction)  # Reduce remaining tokens
                    # Don't close, keep tracking remaining position
                self._save(user_id)
                break

    def add_stop_loss(self, user_id: int, ca: str, trigger_price: float, percent: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.stop_loss_orders.append(
            StopLossOrder(ca=ca, trigger_price_sol=trigger_price, percent=percent)
        )
        self._save(user_id)
        return settings

    def add_trailing_stop(self, user_id: int, ca: str, trail_percent: float, current_price: float, sell_percent: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.trailing_stops.append(
            TrailingStopOrder(ca=ca, trail_percent=trail_percent, peak_price_sol=current_price, percent=sell_percent)
        )
        self._save(user_id)
        return settings

    def add_dca_order(self, user_id: int, ca: str, total_sol: float, num_orders: int, interval_seconds: int) -> UserSettings:
        import time
        settings = self.get_settings(user_id)
        amount_per = total_sol / num_orders
        settings.dca_orders.append(
            DCAOrder(
                ca=ca,
                total_sol=total_sol,
                num_orders=num_orders,
                interval_seconds=interval_seconds,
                amount_per_order=amount_per,
                orders_executed=0,
                next_buy_time=time.time(),  # Start immediately
            )
        )
        self._save(user_id)
        return settings

    def add_migration_snipe(self, user_id: int, ca: str, amount_sol: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.migration_snipes.append(
            MigrationSnipe(ca=ca, amount_sol=amount_sol, is_active=True)
        )
        self._save(user_id)
        return settings

    def add_dev_wallet_snipe(self, user_id: int, dev_wallet: str, amount_sol: float) -> UserSettings:
        settings = self.get_settings(user_id)
        settings.dev_wallet_snipes.append(
            DevWalletSnipe(dev_wallet=dev_wallet, amount_sol=amount_sol, is_active=True)
        )
        self._save(user_id)
        return settings

    def has_any_active_tasks(self) -> bool:
        """Check if ANY user has active snipes or orders."""
        for settings in self._settings.values():
            if (settings.snipes or settings.ticker_snipes or settings.wallet_snipes or
                settings.limit_orders or settings.stop_loss_orders or settings.trailing_stops or
                settings.dca_orders or settings.migration_snipes):
                return True
        return False

    def cleanup_expired_snipes(self) -> Dict[int, List[str]]:
        """
        Remove expired snipes for all users.
        Returns dict of {user_id: [expired_snipe_descriptions]} for notification.
        """
        expired_by_user = {}

        for user_id, settings in self._settings.items():
            expired_list = []

            # Clean up CA snipes
            original_count = len(settings.snipes)
            settings.snipes = [s for s in settings.snipes if not s.is_expired()]
            if len(settings.snipes) < original_count:
                expired_count = original_count - len(settings.snipes)
                expired_list.append(f"{expired_count} CA snipe(s)")

            # Clean up ticker snipes
            original_count = len(settings.ticker_snipes)
            settings.ticker_snipes = [s for s in settings.ticker_snipes if not s.is_expired()]
            if len(settings.ticker_snipes) < original_count:
                expired_count = original_count - len(settings.ticker_snipes)
                expired_list.append(f"{expired_count} ticker snipe(s)")

            # Clean up wallet snipes
            original_count = len(settings.wallet_snipes)
            settings.wallet_snipes = [s for s in settings.wallet_snipes if not s.is_expired()]
            if len(settings.wallet_snipes) < original_count:
                expired_count = original_count - len(settings.wallet_snipes)
                expired_list.append(f"{expired_count} wallet snipe(s)")

            if expired_list:
                expired_by_user[user_id] = expired_list
                self._save(user_id)  # Save changes after cleanup

        return expired_by_user

    def count_active_tasks(self, user_id: int) -> Dict[str, int]:
        """Get count of active tasks for a user."""
        settings = self.get_settings(user_id)
        return {
            "snipes": len(settings.snipes),
            "ticker_snipes": len(settings.ticker_snipes),
            "wallet_snipes": len(settings.wallet_snipes),
            "limit_orders": len(settings.limit_orders),
            "stop_losses": len(settings.stop_loss_orders),
            "trailing_stops": len(settings.trailing_stops),
            "dca_orders": len(settings.dca_orders),
            "migration_snipes": len(settings.migration_snipes),
        }


STORE = InMemoryStore()
