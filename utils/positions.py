from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import List, Optional


@dataclass
class Position:
    ca: str
    entry_sol: float
    amount_tokens: int = 0  # Default to 0 for backward compatibility with old positions
    entry_ts: float = field(default_factory=lambda: time.time())
    closed: bool = False
    exit_sol: Optional[float] = None
    pnl_sol: Optional[float] = None
    wallet_address: Optional[str] = None  # Wallet isolation - track which wallet owns this position
    entry_estimated: bool = False  # True if entry was auto-estimated (external token)

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Position":
        # Handle backward compatibility - filter out unknown fields
        known_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered_data = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered_data)
