# ===============================================================
# db.py — Central async SQLAlchemy setup (Supabase Transaction Pooler-safe)
#
# Fixes:
#   1) SSL required by Supabase pooler (encrypt traffic)
#   2) PgBouncer transaction pooler prepared-statement errors
#      (disable asyncpg statement cache)
#
# Notes:
#   - We REMOVE sslmode/pgbouncer params from URL because asyncpg
#     doesn't accept them
#   - We REQUIRE TLS but SKIP cert-chain verification
#     (equivalent to libpq sslmode=require)
# ===============================================================

import os
import logging
import ssl
from uuid import uuid4
from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse

from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy import select

from base import Base
from models import (
    User,
    Play,
    Payment,
    Proof,
    TransactionLog,
    GlobalCounter,
    GameState,
)

logger = logging.getLogger(__name__)


# -------------------------------------------------
# Database URL setup
# -------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError(
        "❌ DATABASE_URL not set in environment variables"
    )


# Ensure asyncpg driver is used
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace(
        "postgres://",
        "postgresql+asyncpg://",
        1,
    )

elif (
    DATABASE_URL.startswith("postgresql://")
    and "+asyncpg" not in DATABASE_URL
):
    DATABASE_URL = DATABASE_URL.replace(
        "postgresql://",
        "postgresql+asyncpg://",
        1,
    )


def _sanitize_asyncpg_url(url: str) -> str:
    """
    asyncpg does NOT accept libpq-style query parameters such as
    sslmode=require.

    Supabase pooler URLs may include parameters such as:
      - sslmode=require
      - pgbouncer=true
      - pool_mode=...
      - ssl=...

    We remove those parameters from the URL and handle SSL through
    connect_args instead.
    """
    parsed = urlparse(url)
    pairs = parse_qsl(
        parsed.query,
        keep_blank_values=True,
    )

    remove_keys = {
        "sslmode",
        "pgbouncer",
        "pool_mode",
        "ssl",
    }

    kept = [
        (key, value)
        for key, value in pairs
        if key.lower() not in remove_keys
    ]

    new_query = urlencode(kept) if kept else ""

    return urlunparse(
        parsed._replace(query=new_query)
    )


DATABASE_URL = _sanitize_asyncpg_url(DATABASE_URL)


# -------------------------------------------------
# SSL context (Transaction Pooler-safe)
# -------------------------------------------------
# Require TLS encryption but do NOT verify certificate chain.
# This is equivalent to libpq sslmode=require behavior.

ssl_context = ssl.SSLContext(
    ssl.PROTOCOL_TLS_CLIENT
)

ssl_context.check_hostname = False
ssl_context.verify_mode = ssl.CERT_NONE


# -------------------------------------------------
# Engine & Async Session Factory
# -------------------------------------------------
# IMPORTANT:
# Supabase Transaction Pooler / PgBouncer requires
# asyncpg prepared-statement caching to be disabled.
#
# Use unique prepared-statement names to avoid PgBouncer collisions.
# -------------------------------------------------
engine = create_async_engine(
    DATABASE_URL,
    echo=os.getenv(
        "SQL_ECHO",
        "false",
    ).lower() == "true",
    poolclass=NullPool,
    future=True,
    connect_args={
        "ssl": ssl_context,
        "statement_cache_size": 0,
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
    },
)


async_sessionmaker = sessionmaker(
    bind=engine,
    expire_on_commit=False,
    class_=AsyncSession,
)

AsyncSessionLocal = async_sessionmaker


# -------------------------------------------------
# FastAPI Dependencies
# -------------------------------------------------
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_sessionmaker() as session:
        yield session


@asynccontextmanager
async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_sessionmaker() as session:
        yield session


# -------------------------------------------------
# Database Initialization (development only)
# -------------------------------------------------
async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all
        )

    logger.info(
        "✅ Database initialized (development use only)"
    )


# -------------------------------------------------
# Game State Initialization Helpers
# -------------------------------------------------
async def init_game_state():
    async with async_sessionmaker() as session:

        result = await session.execute(
            select(GlobalCounter)
        )

        gc = result.scalars().first()

        if not gc:
            session.add(
                GlobalCounter(
                    paid_tries_total=0
                )
            )

        result = await session.execute(
            select(GameState)
        )

        gs = result.scalars().first()

        if not gs:
            session.add(
                GameState(
                    current_cycle=1,
                    paid_tries_this_cycle=0,
                )
            )

        await session.commit()

        logger.info(
            "🎯 init_game_state: ensured baseline game data"
        )


# -------------------------------------------------
# Health Check Utility
# -------------------------------------------------
async def test_connection():
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda _: None
            )

        logger.info(
            "🔌 Database connection OK"
        )

    except Exception as e:
        logger.error(
            f"❌ Database connection failed: {e}"
        )
        raise
