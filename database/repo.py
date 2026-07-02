from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict, Optional
import logging

import psycopg
import redis

from config import ENV
from utils.store import UserSettings

logger = logging.getLogger(__name__)

DB_PATH = Path("state.db")

# Connection pools (reuse connections)
_redis_client: Optional[redis.Redis] = None
_pg_conn: Optional[psycopg.Connection] = None


def _get_redis() -> Optional[redis.Redis]:
    global _redis_client
    if not ENV.redis_url:
        return None
    if _redis_client is None:
        try:
            _redis_client = redis.Redis.from_url(ENV.redis_url, decode_responses=False)
            _redis_client.ping()
            logger.info("Connected to Redis")
        except Exception as e:
            logger.warning("Failed to connect to Redis: %s", e)
            _redis_client = None
    return _redis_client


def _get_pg() -> Optional[psycopg.Connection]:
    global _pg_conn
    if not ENV.postgres_dsn:
        return None
    if _pg_conn is None or _pg_conn.closed:
        try:
            _pg_conn = psycopg.connect(ENV.postgres_dsn)
            _pg_conn.execute(
                "CREATE TABLE IF NOT EXISTS user_state (user_id BIGINT PRIMARY KEY, data JSONB NOT NULL)"
            )
            _pg_conn.commit()
            logger.info("Connected to Postgres")
        except Exception as e:
            logger.warning("Failed to connect to Postgres: %s", e)
            _pg_conn = None
    return _pg_conn


def _connect_sqlite():
    DB_PATH.touch(exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_state (user_id INTEGER PRIMARY KEY, data TEXT NOT NULL)"
    )
    return conn


def save_user(user_id: int, settings: UserSettings) -> None:
    payload = json.dumps(settings.to_dict())

    # Save to Redis (fast cache)
    rds = _get_redis()
    if rds:
        try:
            rds.set(f"volt:user:{user_id}", payload)
        except Exception as e:
            logger.error("Redis save failed: %s", e)

    # Save to Postgres (persistent)
    pg = _get_pg()
    if pg:
        try:
            pg.execute(
                "INSERT INTO user_state (user_id, data) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data",
                (user_id, payload),
            )
            pg.commit()
        except Exception as e:
            logger.error("Postgres save failed: %s", e)
            try:
                pg.rollback()
            except Exception:
                pass
    else:
        # Fallback to SQLite
        try:
            with _connect_sqlite() as conn:
                conn.execute(
                    "INSERT INTO user_state (user_id, data) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
                    (user_id, payload),
                )
                conn.commit()
        except Exception as e:
            logger.error("SQLite save failed: %s", e)


def load_all() -> Dict[int, UserSettings]:
    """Load all user settings from storage (Redis -> Postgres -> SQLite fallback)."""
    # Try Redis first (fast cache)
    rds = _get_redis()
    if rds:
        try:
            keys = rds.keys("volt:user:*")
            result: Dict[int, UserSettings] = {}
            for key in keys:
                raw = rds.get(key)
                if not raw:
                    continue
                try:
                    payload = json.loads(raw)
                    user_id = int(key.decode().split(":")[-1])
                    result[user_id] = UserSettings.from_dict(payload)
                except Exception as e:
                    logger.warning("Failed to load user from Redis key %s: %s", key, e)
                    continue
            if result:
                logger.info("Loaded %d users from Redis", len(result))
                return result
        except Exception as e:
            logger.warning("Redis load_all failed: %s", e)

    # Try Postgres
    pg = _get_pg()
    if pg:
        try:
            rows = pg.execute("SELECT user_id, data FROM user_state").fetchall()
            result: Dict[int, UserSettings] = {}
            for user_id, data in rows:
                try:
                    payload = data if isinstance(data, dict) else json.loads(data)
                    result[int(user_id)] = UserSettings.from_dict(payload)
                except Exception as e:
                    logger.warning("Failed to load user %s from Postgres: %s", user_id, e)
                    continue
            if result:
                logger.info("Loaded %d users from Postgres", len(result))
                return result
        except Exception as e:
            logger.warning("Postgres load_all failed: %s", e)

    # Fallback to SQLite
    if not DB_PATH.exists():
        logger.info("No existing state found, starting fresh")
        return {}

    try:
        with _connect_sqlite() as conn:
            rows = conn.execute("SELECT user_id, data FROM user_state").fetchall()
        result: Dict[int, UserSettings] = {}
        for user_id, data in rows:
            try:
                payload = json.loads(data)
                result[int(user_id)] = UserSettings.from_dict(payload)
            except Exception as e:
                logger.warning("Failed to load user %s from SQLite: %s", user_id, e)
                continue
        logger.info("Loaded %d users from SQLite", len(result))
        return result
    except Exception as e:
        logger.error("SQLite load_all failed: %s", e)
        return {}
