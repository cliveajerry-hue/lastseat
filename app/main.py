import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth import router as auth_router
from app.bookings import STRATEGIES
from app.bookings import router as bookings_router
from app.seat_cache import SeatCache


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.jwt_secret = os.environ["JWT_SECRET"]
    if len(app.state.jwt_secret) < 32:
        raise RuntimeError("JWT_SECRET must be at least 32 characters")
    strategy = os.environ.get("BOOKING_STRATEGY", "locked")
    if strategy not in STRATEGIES:
        raise RuntimeError(f"BOOKING_STRATEGY must be one of {sorted(STRATEGIES)}")
    app.state.book = STRATEGIES[strategy]
    app.state.hold_seconds = int(os.environ.get("HOLD_SECONDS", "300"))
    if app.state.hold_seconds < 1:
        raise RuntimeError("HOLD_SECONDS must be at least 1")
    seat_cache = os.environ.get("SEAT_CACHE", "on")
    if seat_cache not in ("on", "off"):
        raise RuntimeError("SEAT_CACHE must be on or off")
    app.state.seat_cache = SeatCache(os.environ["REDIS_URL"]) if seat_cache == "on" else None
    pool_size = int(os.environ.get("DB_POOL_SIZE", "10"))
    app.state.engine = create_async_engine(
        os.environ["DATABASE_URL"],
        pool_size=pool_size,
        max_overflow=0,  # so DB_POOL_SIZE is the real limit for each worker
        pool_pre_ping=True,
        connect_args={"timeout": 2},
    )
    # Open the whole pool now, so the first burst of requests does not pay for connecting.
    connections = await asyncio.gather(*(app.state.engine.connect() for _ in range(pool_size)))
    for conn in connections:
        await conn.close()
    app.state.redis = Redis.from_url(
        os.environ["REDIS_URL"], socket_connect_timeout=2, socket_timeout=2
    )
    yield
    if app.state.seat_cache:
        await app.state.seat_cache.redis.aclose()
    await app.state.redis.aclose()
    await app.state.engine.dispose()


app = FastAPI(title="LastSeat", lifespan=lifespan)
app.include_router(auth_router)
app.include_router(bookings_router)


@app.get("/health")
async def health(request: Request) -> JSONResponse:
    checks = {}
    try:
        async with request.app.state.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {type(exc).__name__}"
    try:
        await request.app.state.redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {type(exc).__name__}"
    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ok" if healthy else "error", **checks},
        status_code=200 if healthy else 503,
    )
