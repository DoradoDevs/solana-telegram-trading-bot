from __future__ import annotations

import os
from functools import lru_cache
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError


class Settings(BaseModel):
    """Application configuration loaded from environment variables."""

    bot_token: str = Field(..., alias="BOT_TOKEN")
    bot_name: str = Field(default="SolTrade Bot", alias="BOT_NAME")
    custom_fee_routing: Optional[str] = Field(default=None, alias="CUSTOM_FEE_ROUTING")
    helius_rpc_url: Optional[str] = Field(default=None, alias="HELIUS_RPC_URL")
    helius_api_key: Optional[str] = Field(default=None, alias="HELIUS_API_KEY")
    treasury_wallet: Optional[str] = Field(default=None, alias="TREASURY_WALLET")
    referral_wallet: Optional[str] = Field(default=None, alias="REFERRAL_WALLET")
    referral_wallet_secret: Optional[str] = Field(default=None, alias="REFERRAL_WALLET_SECRET")
    rebate_wallet: Optional[str] = Field(default=None, alias="REBATE_WALLET")
    trader_private_key: Optional[str] = Field(default=None, alias="TRADER_PRIVATE_KEY")
    encryption_key: Optional[str] = Field(default=None, alias="ENCRYPTION_KEY")
    environment: str = Field(default="development", alias="ENVIRONMENT")
    postgres_dsn: Optional[str] = Field(default=None, alias="POSTGRES_DSN")
    redis_url: Optional[str] = Field(default=None, alias="REDIS_URL")
    jito_micro_lamports: Optional[int] = Field(default=None, alias="JITO_MICRO_LAMPORTS")
    jupiter_api_key: Optional[str] = Field(default=None, alias="JUPITER_API_KEY")

    model_config = {"populate_by_name": True}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load and cache settings from .env or environment."""
    load_dotenv(override=True)  # Override system env vars with .env values
    try:
        # Pydantic v2 doesn't auto-read env vars, so we construct from os.environ
        # Extract Helius API key from URL if not provided separately
        helius_rpc_url = os.environ.get("HELIUS_RPC_URL")
        helius_api_key = os.environ.get("HELIUS_API_KEY")

        # If API key not set but URL contains it, extract it
        if not helius_api_key and helius_rpc_url and "api-key=" in helius_rpc_url:
            helius_api_key = helius_rpc_url.split("api-key=")[1].split("&")[0]

        return Settings(
            BOT_TOKEN=os.environ.get("BOT_TOKEN", ""),
            BOT_NAME=os.environ.get("BOT_NAME", "SolTrade Bot"),
            CUSTOM_FEE_ROUTING=os.environ.get("CUSTOM_FEE_ROUTING"),
            HELIUS_RPC_URL=helius_rpc_url,
            HELIUS_API_KEY=helius_api_key,
            TREASURY_WALLET=os.environ.get("TREASURY_WALLET"),
            REFERRAL_WALLET=os.environ.get("REFERRAL_WALLET"),
            REFERRAL_WALLET_SECRET=os.environ.get("REFERRAL_WALLET_SECRET"),
            REBATE_WALLET=os.environ.get("REBATE_WALLET"),
            TRADER_PRIVATE_KEY=os.environ.get("TRADER_PRIVATE_KEY"),
            ENCRYPTION_KEY=os.environ.get("ENCRYPTION_KEY"),
            ENVIRONMENT=os.environ.get("ENVIRONMENT", "development"),
            POSTGRES_DSN=os.environ.get("POSTGRES_DSN"),
            REDIS_URL=os.environ.get("REDIS_URL"),
            JITO_MICRO_LAMPORTS=int(os.environ.get("JITO_MICRO_LAMPORTS", "0")) or None,
            JUPITER_API_KEY=os.environ.get("JUPITER_API_KEY"),
        )
    except ValidationError as exc:
        missing = [err["loc"][0] for err in exc.errors()]
        raise SystemExit(
            f"Missing required environment variables: {', '.join(map(str, missing))}"
        ) from exc


ENV = get_settings()


def running_in_prod() -> bool:
    """Convenience helper to check current environment."""
    return ENV.environment.lower() == "production"
