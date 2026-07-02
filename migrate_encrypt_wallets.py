"""
Wallet Encryption Migration Script
Re-encrypts all plain-text wallets in the database with proper encryption.

Usage:
    python migrate_encrypt_wallets.py

This script:
1. Reads all users from the database
2. Decrypts all wallet secrets (plain-text keys will pass through)
3. Re-encrypts them with the fixed encryption key
4. Saves back to database
"""
import sys
import sqlite3
import json
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))

from config import ENV
from utils.crypto import encrypt, decrypt


def migrate_database(db_path: str = "state.db"):
    """Migrate all wallets from plain-text to encrypted."""

    if not ENV.encryption_key:
        print("❌ ERROR: No ENCRYPTION_KEY set in .env!")
        return False

    print(f"\n🔄 Starting wallet encryption migration...")
    print(f"📁 Database: {db_path}")
    print(f"🔐 Encryption key: {ENV.encryption_key[:10]}...")
    print("=" * 60)

    # Backup database first
    backup_path = f"{db_path}.pre-migration-backup"
    import shutil
    shutil.copy2(db_path, backup_path)
    print(f"✅ Database backed up to: {backup_path}\n")

    # Connect to database
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    # Get all users
    cursor.execute("SELECT user_id, data FROM user_state")
    rows = cursor.fetchall()

    total_users = len(rows)
    total_wallets = 0
    encrypted_count = 0

    print(f"👥 Found {total_users} users\n")

    for user_id, data_str in rows:
        data = json.loads(data_str)
        wallets = data.get("wallets", [])

        if not wallets:
            continue

        print(f"User {user_id}: {len(wallets)} wallet(s)")

        # Re-encrypt each wallet
        for i, wallet in enumerate(wallets):
            secret_enc = wallet.get("secret_enc", "")
            if not secret_enc:
                continue

            # Decrypt (plain-text will pass through)
            try:
                plain_secret = decrypt(secret_enc, ENV.encryption_key)

                # Re-encrypt with fixed key
                new_encrypted = encrypt(plain_secret, ENV.encryption_key)

                # Check if it actually encrypted (won't be same as input)
                if new_encrypted != plain_secret:
                    wallet["secret_enc"] = new_encrypted
                    encrypted_count += 1
                    print(f"  ✅ Wallet #{i+1} ({wallet['public_key'][:8]}...): encrypted")
                else:
                    print(f"  ⚠️  Wallet #{i+1} ({wallet['public_key'][:8]}...): already encrypted or encryption failed")

                total_wallets += 1

            except Exception as e:
                print(f"  ❌ Wallet #{i+1}: Error - {e}")
                continue

        # Save updated user data
        updated_data = json.dumps(data)
        cursor.execute("UPDATE user_state SET data = ? WHERE user_id = ?", (updated_data, user_id))

    # Commit changes
    conn.commit()
    conn.close()

    print("\n" + "=" * 60)
    print("✅ Migration complete!")
    print(f"📊 Summary:")
    print(f"   - Total users: {total_users}")
    print(f"   - Total wallets: {total_wallets}")
    print(f"   - Encrypted: {encrypted_count}")
    print(f"   - Backup: {backup_path}")
    print("=" * 60)

    return True


if __name__ == "__main__":
    print("\n" + "=" * 60)
    print("🔐 Wallet Encryption Migration Tool")
    print("=" * 60)

    # Confirm
    response = input("\n⚠️  This will re-encrypt all wallets. Continue? (yes/no): ").strip().lower()
    if response != "yes":
        print("❌ Migration cancelled.")
        sys.exit(0)

    success = migrate_database()
    sys.exit(0 if success else 1)
