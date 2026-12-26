"""Empty the Redis database of the tests or the benchmark.

Event ids restart when Postgres is recreated, so an old key could match a new event.
"""

from redis import Redis


def clear_redis(url: str) -> None:
    with Redis.from_url(url) as redis:
        if redis.connection_pool.connection_kwargs.get("db", 0) == 0:
            raise RuntimeError("Refusing to clear Redis database 0, because the app uses it")
        redis.flushdb()
