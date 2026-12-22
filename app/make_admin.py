"""Promote a registered user to admin.

docker compose exec app python -m app.make_admin you@example.com
"""

import argparse
import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def make_admin(email: str) -> bool:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with engine.begin() as conn:
        result = await conn.execute(
            text("UPDATE users SET role = 'admin' WHERE email = :email"),
            {"email": email.strip().lower()},
        )
    await engine.dispose()
    return result.rowcount == 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Promote a registered user to admin.")
    parser.add_argument("email")
    email = parser.parse_args(argv).email
    if not asyncio.run(make_admin(email)):
        raise SystemExit(f"No user with email {email}. Register first.")
    print(f"{email} is now an admin.")


if __name__ == "__main__":
    main()
