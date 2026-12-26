"""Redis cache for the seat list. The list is only for display, so no booking decision reads it.

Every cached list dies at most SEAT_CACHE_TTL after its reader's transaction began. A write that
the reader missed commits later than that, so an old list outlives the write by less than the TTL.
That holds even if a clear is lost, or if a reader saves an old list just after the clear.
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

SEAT_CACHE_TTL = timedelta(seconds=1)
CALL_TIMEOUT = 0.1  # seconds for a whole call, with connecting and DNS
PAUSE = 1.0  # seconds without Redis calls after a failure, so requests do not queue up on it

logger = logging.getLogger("uvicorn.error")


class SeatCache:
    def __init__(self, url: str):
        self.redis = Redis.from_url(url, retry=Retry(NoBackoff(), 0))
        self.paused_until = 0.0

    async def _call(self, *command) -> tuple[bool, bytes | None]:
        """Returns whether Redis answered, and its reply. Never raises when Redis is down."""
        if time.monotonic() < self.paused_until:
            return False, None
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                return True, await self.redis.execute_command(*command)
        except (RedisError, OSError) as exc:  # OSError includes TimeoutError
            self.paused_until = time.monotonic() + PAUSE
            logger.warning("Seat cache paused for %s s: %s", PAUSE, type(exc).__name__)
            return False, None

    async def get(self, event_id: int) -> tuple[str, bytes | None]:
        ok, body = await self._call("GET", f"seats:{event_id}")
        return ("hit" if body else "miss") if ok else "error", body

    async def save(self, event_id: int, body: bytes, expires_at: datetime) -> None:
        # Redis still serves a key during its last millisecond, so stop one earlier.
        expires_ms = int(expires_at.timestamp() * 1000) - 1
        # shortcut: needs the Postgres and Redis clocks to agree, revisit if they run on two hosts
        await self._call("SET", f"seats:{event_id}", body, "PXAT", expires_ms)

    async def clear(self, event_id: int) -> str:
        ok, _ = await self._call("DEL", f"seats:{event_id}")
        return "cleared" if ok else "error"
