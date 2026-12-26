import asyncio
import os

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.main import app
from bench.clear_redis import clear_redis

DB_URL = make_url(os.environ["DATABASE_URL"])
# Runs on import, before any fixture can touch a database. The one below drops it.
if not (DB_URL.database or "").endswith("_test"):
    pytest.exit(
        f"Refusing to run: database name {DB_URL.database!r} does not end in _test", returncode=2
    )


async def recreate_database() -> None:
    engine = create_async_engine(DB_URL.set(database="postgres"), isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{DB_URL.database}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{DB_URL.database}"'))
    await engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def database():
    asyncio.run(recreate_database())
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture(autouse=True)
def empty_redis():
    clear_redis(os.environ["REDIS_URL"])


@pytest.fixture
def client(monkeypatch):
    # Test the defaults, not a local .env.
    monkeypatch.delenv("BOOKING_STRATEGY", raising=False)
    monkeypatch.delenv("SEAT_CACHE", raising=False)
    with TestClient(app) as client:
        yield client
