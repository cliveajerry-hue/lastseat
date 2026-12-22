import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth import router as auth_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.jwt_secret = os.environ["JWT_SECRET"]
    if len(app.state.jwt_secret) < 32:
        raise RuntimeError("JWT_SECRET must be at least 32 characters")
    app.state.engine = create_async_engine(
        os.environ["DATABASE_URL"], pool_pre_ping=True, connect_args={"timeout": 2}
    )
    app.state.redis = Redis.from_url(
        os.environ["REDIS_URL"], socket_connect_timeout=2, socket_timeout=2
    )
    yield
    await app.state.redis.aclose()
    await app.state.engine.dispose()


app = FastAPI(title="LastSeat", lifespan=lifespan)
app.include_router(auth_router)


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
