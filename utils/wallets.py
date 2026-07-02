from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import base58
from solders.keypair import Keypair

from config import ENV
from utils import crypto


@dataclass
class WalletRecord:
    public_key: str
    secret_enc: str  # encrypted (or plain if no encryption key)

    def reveal_secret(self) -> str:
        return crypto.decrypt(self.secret_enc, ENV.encryption_key)


def _encrypt(secret: str) -> str:
    return crypto.encrypt(secret, ENV.encryption_key)


def generate_wallet() -> WalletRecord:
    kp = Keypair()
    # Convert keypair to base58 string (solders 0.21.0 API)
    secret_b58 = base58.b58encode(bytes(kp)).decode("utf-8")
    return WalletRecord(public_key=str(kp.pubkey()), secret_enc=_encrypt(secret_b58))


def import_wallet_from_base58(secret_b58: str) -> WalletRecord:
    kp = Keypair.from_base58_string(secret_b58.strip())
    return WalletRecord(public_key=str(kp.pubkey()), secret_enc=_encrypt(secret_b58.strip()))
