"""
Admin Tool: Wallet Recovery
Recover a user's wallet from the database when they've lost access.

Usage:
    python admin_recover_wallet.py <user_id>

Example:
    python admin_recover_wallet.py 123456789

This will decrypt and display the user's wallet private key.
"""
import sys
import json
from pathlib import Path

from config import ENV
from utils.crypto import decrypt


def recover_wallet(user_id: int):
    """Recover wallet for a specific user ID from database."""

    if not ENV.encryption_key:
        print("❌ ERROR: No ENCRYPTION_KEY found in .env file!")
        print("Cannot decrypt wallets without the encryption key.")
        return

    print(f"\n🔍 Searching for user {user_id} wallet...")
    print("=" * 60)

    # Try loading from database backends in order
    wallet_data = None
    source = None

    # 1. Try Redis first
    if ENV.redis_url:
        try:
            import redis
            client = redis.Redis.from_url(ENV.redis_url, decode_responses=False)
            key = f"volt:user:{user_id}"
            raw = client.get(key)
            if raw:
                wallet_data = json.loads(raw)
                source = "Redis"
        except Exception as e:
            print(f"⚠️  Redis lookup failed: {e}")

    # 2. Try Postgres
    if not wallet_data and ENV.postgres_dsn:
        try:
            import psycopg
            conn = psycopg.connect(ENV.postgres_dsn)
            cursor = conn.execute(
                "SELECT data FROM user_state WHERE user_id = %s",
                (user_id,)
            )
            row = cursor.fetchone()
            if row:
                data = row[0]
                wallet_data = data if isinstance(data, dict) else json.loads(data)
                source = "Postgres"
        except Exception as e:
            print(f"⚠️  Postgres lookup failed: {e}")

    # 3. Fallback to SQLite
    if not wallet_data:
        try:
            import sqlite3
            db_path = Path("state.db")
            if db_path.exists():
                conn = sqlite3.connect(db_path)
                cursor = conn.execute(
                    "SELECT data FROM user_state WHERE user_id = ?",
                    (user_id,)
                )
                row = cursor.fetchone()
                if row:
                    wallet_data = json.loads(row[0])
                    source = "SQLite"
        except Exception as e:
            print(f"⚠️  SQLite lookup failed: {e}")

    if not wallet_data:
        print(f"\n❌ User {user_id} not found in any database!")
        print("\nPossible reasons:")
        print("  - User never started the bot")
        print("  - User ID is incorrect")
        print("  - Database was reset/corrupted")
        return

    print(f"\n✅ User found in {source}!")
    print("=" * 60)

    # Extract wallet information
    wallets = wallet_data.get("wallets", [])
    active_idx = wallet_data.get("active_wallet_idx", 0)

    if not wallets:
        print("\n❌ User has no wallets saved!")
        print("\nThis user never created or imported a wallet.")
        return

    print(f"\n📊 User has {len(wallets)} wallet(s)")
    print(f"🎯 Active wallet: #{active_idx + 1}")
    print("\n" + "=" * 60)

    # Decrypt and display all wallets
    for idx, wallet in enumerate(wallets):
        is_active = (idx == active_idx)
        status = "🟢 ACTIVE" if is_active else "⚪ Inactive"

        public_key = wallet.get("public_key", "Unknown")
        encrypted_secret = wallet.get("secret_enc", "")

        print(f"\nWallet #{idx + 1} {status}")
        print(f"Public Key: {public_key}")

        if not encrypted_secret:
            print("❌ No encrypted secret found for this wallet!")
            continue

        try:
            # Decrypt the wallet secret
            private_key = decrypt(encrypted_secret, ENV.encryption_key)
            print(f"Private Key (base58): {private_key}")
            print("\n⚠️  WARNING: This is the user's PRIVATE KEY!")
            print("   Anyone with this key has FULL ACCESS to the wallet.")
            print("   Only share this with the legitimate wallet owner.")
        except Exception as e:
            print(f"❌ Failed to decrypt wallet: {e}")
            print("\nPossible reasons:")
            print("  - Wrong ENCRYPTION_KEY in .env")
            print("  - Wallet was encrypted with a different key")
            print("  - Database corruption")

    print("\n" + "=" * 60)
    print("\n✅ Recovery complete!")
    print("\n💡 Next steps:")
    print("   1. Send the private key to the user via secure channel")
    print("   2. User can import it into Phantom/Solflare/any Solana wallet")
    print("   3. User can re-import it into the bot via 'Import Wallet'")


def main():
    if len(sys.argv) != 2:
        print("❌ Usage: python admin_recover_wallet.py <user_id>")
        print("\nExample: python admin_recover_wallet.py 123456789")
        sys.exit(1)

    try:
        user_id = int(sys.argv[1])
    except ValueError:
        print("❌ Invalid user ID. Must be a number.")
        sys.exit(1)

    print("\n" + "=" * 60)
    print("🔐 Admin Wallet Recovery Tool")
    print("=" * 60)
    print(f"\n🎯 Target User ID: {user_id}")

    # Confirm action
    print("\n⚠️  WARNING: You are about to decrypt a user's private key!")
    print("   This is sensitive information that controls their funds.")
    response = input("\n   Continue? (yes/no): ").strip().lower()

    if response != "yes":
        print("\n❌ Recovery cancelled.")
        sys.exit(0)

    recover_wallet(user_id)


if __name__ == "__main__":
    main()
