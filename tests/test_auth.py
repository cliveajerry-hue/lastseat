import asyncio
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi import Depends
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app import auth, make_admin
from app.main import app

PASSWORD = "correct horse battery"


@app.get("/test-only/admin", dependencies=[Depends(auth.require_admin)])
async def admin_only() -> str:
    return "ok"


@pytest.fixture
def user(client):
    r = client.post(
        "/auth/register", json={"email": f"{uuid.uuid4()}@example.com", "password": PASSWORD}
    )
    assert r.status_code == 201
    return r.json()


def login(client, email):
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200
    return r.json()


def refresh(client, token):
    return client.post("/auth/refresh", json={"refresh_token": token})


def get_admin(client, access_token):
    return client.get("/test-only/admin", headers={"Authorization": f"Bearer {access_token}"})


def run_sql(client, sql, **params):
    async def run():
        async with app.state.engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.all() if result.returns_rows else None

    return client.portal.call(run)


def race(client, blocking_sql, params, requests):
    """Hold a lock until every request waits on it, then let them all go at once."""

    async def run():
        engine = app.state.engine
        transport = ASGITransport(app=app)
        async with (
            AsyncClient(transport=transport, base_url="http://test") as http,
            engine.connect() as blocker,
        ):
            await blocker.execute(text(blocking_sql), params)
            tasks = [asyncio.create_task(http.post(url, json=body)) for url, body in requests]
            async with asyncio.timeout(10):
                waiting = 0
                while waiting < len(requests):
                    await asyncio.sleep(0.02)
                    async with engine.connect() as conn:
                        waiting = await conn.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity WHERE"
                                " datname = current_database() AND wait_event_type = 'Lock'"
                            )
                        )
            await blocker.rollback()
            return await asyncio.gather(*tasks)

    return client.portal.call(run)


LOCK_FAMILIES = (
    "SELECT id FROM token_families WHERE user_id = :user_id FOR UPDATE"  # one family per user here
)


def test_happy_path(client, user):
    assert user["role"] == "user"
    first = login(client, user["email"].upper())
    r = refresh(client, first["refresh_token"])
    assert r.status_code == 200
    second = r.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert refresh(client, second["refresh_token"]).status_code == 200


def test_secrets_are_stored_hashed(client, user):
    token = login(client, user["email"])["refresh_token"]
    [row] = run_sql(client, "SELECT password_hash FROM users WHERE id = :id", id=user["id"])
    assert row.password_hash.startswith("$argon2id$")
    stored = {r.token_hash for r in run_sql(client, "SELECT token_hash FROM refresh_tokens")}
    assert token not in stored
    assert auth.hash_token(token) in stored


def test_register_cannot_set_role(client):
    body = {"email": f"{uuid.uuid4()}@example.com", "password": PASSWORD, "role": "admin"}
    assert client.post("/auth/register", json=body).status_code == 422


def test_duplicate_email_returns_409(client, user):
    body = {"email": user["email"].upper(), "password": PASSWORD}
    assert client.post("/auth/register", json=body).status_code == 409


def test_simultaneous_duplicate_registers_return_201_and_409(client):
    body = {"email": f"{uuid.uuid4()}@example.com", "password": PASSWORD}
    responses = race(
        client,
        "INSERT INTO users (email, password_hash) VALUES (:email, 'x')",
        {"email": body["email"]},
        [("/auth/register", body)] * 2,
    )
    assert sorted(r.status_code for r in responses) == [201, 409]


def test_wrong_password_and_unknown_email_look_the_same(client, user, monkeypatch):
    calls = []
    real = auth.verify_password

    def spy(password_hash, password):
        calls.append((password_hash, threading.get_ident()))
        return real(password_hash, password)

    monkeypatch.setattr(auth, "verify_password", spy)
    wrong = client.post("/auth/login", json={"email": user["email"], "password": "wrong"})
    unknown = client.post("/auth/login", json={"email": "nobody@example.com", "password": "wrong"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    # Both paths did one real argon2 check, and neither ran on the event loop thread.
    assert len(calls) == 2
    assert calls[1][0] == auth.DUMMY_HASH
    loop_thread = client.portal.call(threading.get_ident)
    assert all(thread != loop_thread for _, thread in calls)


def encode(user_id, expires_in=timedelta(minutes=5), key=None, algorithm="HS256"):
    claims = {"sub": str(user_id), "exp": datetime.now(UTC) + expires_in}
    return jwt.encode(claims, key or os.environ["JWT_SECRET"], algorithm=algorithm)


def test_bad_access_tokens_return_401(client, user):
    # A valid token gets past authentication to the role check, so the 401s below mean something.
    assert get_admin(client, encode(user["id"])).status_code == 403
    expired = encode(user["id"], expires_in=timedelta(seconds=-1))
    wrong_key = encode(user["id"], key="x" * 64)
    wrong_algorithm = encode(user["id"], algorithm="HS512", key=os.environ["JWT_SECRET"])
    unsigned = jwt.encode(
        {"sub": str(user["id"]), "exp": datetime.now(UTC) + timedelta(minutes=5)},
        None,
        algorithm="none",
    )
    for token in (expired, wrong_key, wrong_algorithm, unsigned, "garbage"):
        assert get_admin(client, token).status_code == 401
    assert client.get("/test-only/admin").status_code == 401


def test_access_token_lasts_15_minutes(client, user):
    claims = jwt.decode(
        login(client, user["email"])["access_token"], os.environ["JWT_SECRET"], ["HS256"]
    )
    left = claims["exp"] - datetime.now(UTC).timestamp()
    assert 14 * 60 < left <= 15 * 60


def test_reusing_a_rotated_token_revokes_only_its_family(client, user):
    first = login(client, user["email"])["refresh_token"]
    other_device = login(client, user["email"])["refresh_token"]
    second = refresh(client, first).json()["refresh_token"]
    assert refresh(client, first).status_code == 401
    assert refresh(client, second).status_code == 401
    assert refresh(client, other_device).status_code == 200


def test_concurrent_refresh_has_one_winner_then_family_is_revoked(client, user):
    token = login(client, user["email"])["refresh_token"]
    responses = race(
        client,
        LOCK_FAMILIES,
        {"user_id": user["id"]},
        [("/auth/refresh", {"refresh_token": token})] * 2,
    )
    assert sorted(r.status_code for r in responses) == [200, 401]
    [winner] = [r.json() for r in responses if r.status_code == 200]
    assert refresh(client, winner["refresh_token"]).status_code == 401


def test_reuse_racing_a_valid_refresh_leaves_no_live_token(client, user):
    old = login(client, user["email"])["refresh_token"]
    current = refresh(client, old).json()["refresh_token"]
    from_current, from_old = race(
        client,
        LOCK_FAMILIES,
        {"user_id": user["id"]},
        [("/auth/refresh", {"refresh_token": t}) for t in (current, old)],
    )
    assert from_old.status_code == 401
    # Either order is allowed, but a token issued just before the revoke must be dead.
    if from_current.status_code == 200:
        assert refresh(client, from_current.json()["refresh_token"]).status_code == 401
    else:
        assert from_current.status_code == 401


def test_expired_and_unknown_refresh_tokens_return_401(client, user):
    token = login(client, user["email"])["refresh_token"]
    run_sql(
        client,
        "UPDATE refresh_tokens SET expires_at = now() WHERE token_hash = :h",
        h=auth.hash_token(token),
    )
    assert refresh(client, token).status_code == 401
    assert refresh(client, "unknown").status_code == 401


def test_logout_revokes_the_refresh_token(client, user):
    token = login(client, user["email"])["refresh_token"]
    for _ in range(2):
        r = client.post("/auth/logout", json={"refresh_token": token})
        assert r.status_code == 204
    assert refresh(client, token).status_code == 401


def test_admin_route_403_for_user_then_ok_after_make_admin(client, user):
    access_token = login(client, user["email"])["access_token"]
    assert get_admin(client, access_token).status_code == 403
    make_admin.main([user["email"].upper()])
    assert get_admin(client, access_token).status_code == 200


def test_make_admin_fails_for_unknown_email(client):
    with pytest.raises(SystemExit, match="No user"):
        make_admin.main(["nobody@example.com"])
