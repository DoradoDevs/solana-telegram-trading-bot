from __future__ import annotations

import base64
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken


def _load_fernet(key: Optional[str]) -> Optional[Fernet]:
    if not key:
        return None
    try:
        raw = key.encode()
        if len(raw) == 32:
            raw = base64.urlsafe_b64encode(raw)
        return Fernet(raw)
    except Exception:
        return None


def encrypt(secret: str, key: Optional[str]) -> str:
    f = _load_fernet(key)
    if not f:
        return secret
    return f.encrypt(secret.encode()).decode()


def decrypt(token: str, key: Optional[str]) -> str:
    f = _load_fernet(key)
    if not f:
        return token
    try:
        return f.decrypt(token.encode()).decode()
    except InvalidToken:
        # If decryption fails, the token might be plain text (migration case)
        # Return as-is if it looks like a valid base58 key (43-88 chars)
        if 43 <= len(token) <= 88:
            return token
        raise ValueError("Bad encryption key provided or corrupted wallet data.")
