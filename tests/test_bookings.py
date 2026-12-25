import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app import bookings
from app.auth import make_access_token
from app.main import app
from tests.test_auth import run_sql


def new_user(client, role="user"):
    """Returns the auth headers of a new user."""
    [row] = run_sql(
        client,
        "INSERT INTO users (email, password_hash, role) VALUES (:email, '!', :role) RETURNING id",
        email=f"{uuid.uuid4()}@example.com",
        role=role,
    )
    return {"Authorization": f"Bearer {make_access_token(row.id, os.environ['JWT_SECRET'])}"}


def new_seats(client, count):
    admin = new_user(client, role="admin")
    r = client.post("/events", json={"name": "Show", "seats": count}, headers=admin)
    assert r.status_code == 201
    r = client.get(f"/events/{r.json()['id']}/seats", headers=admin)
    assert r.status_code == 200
    return r.json()


def active_bookings(client, seat_id):
    sql = "SELECT user_id FROM bookings WHERE seat_id = :id AND status = 'active'"
    return [r.user_id for r in run_sql(client, sql, id=seat_id)]


def book_at_the_same_moment(client, monkeypatch, seat_id):
    """Two users book one seat, and neither may write until both have read it as free."""
    barrier = asyncio.Barrier(2)
    real_read_seat = bookings.read_seat

    async def read_seat_then_wait(conn, seat_id):
        seat = await real_read_seat(conn, seat_id)
        async with asyncio.timeout(10):
            await barrier.wait()
        return seat

    users = [new_user(client), new_user(client)]

    async def run():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            return await asyncio.gather(
                *(http.post("/bookings", json={"seat_id": seat_id}, headers=u) for u in users)
            )

    with monkeypatch.context() as patch:
        patch.setattr(bookings, "read_seat", read_seat_then_wait)
        responses = client.portal.call(run)
    return sorted(r.status_code for r in responses)


@pytest.fixture
def without_index(client):
    [index] = run_sql(
        client,
        "SELECT indexdef FROM pg_indexes WHERE indexname = :name",
        name=bookings.ONE_ACTIVE_INDEX,
    )
    run_sql(client, f"DROP INDEX {bookings.ONE_ACTIVE_INDEX}")
    yield
    # Runs even when the test fails. The double bookings must go first or the index cannot build.
    run_sql(client, "TRUNCATE bookings")
    run_sql(client, index.indexdef)


def test_naive_double_books_every_time_without_the_index(client, monkeypatch, without_index):
    for seat in new_seats(client, 10):
        assert book_at_the_same_moment(client, monkeypatch, seat["id"]) == [201, 201]
        assert len(set(active_bookings(client, seat["id"]))) == 2


def test_index_stops_the_same_race(client, monkeypatch):
    for seat in new_seats(client, 10):
        assert book_at_the_same_moment(client, monkeypatch, seat["id"]) == [201, 409]
        assert len(active_bookings(client, seat["id"])) == 1


def test_book_a_seat_then_it_is_taken(client):
    first, second = new_seats(client, 2)
    assert [first["number"], second["number"]] == [1, 2]
    assert not first["taken"] and not second["taken"]
    user = new_user(client)
    r = client.post("/bookings", json={"seat_id": first["id"]}, headers=user)
    assert r.status_code == 201
    assert active_bookings(client, first["id"]) == [r.json()["user_id"]]
    r = client.post("/bookings", json={"seat_id": first["id"]}, headers=new_user(client))
    assert r.status_code == 409
    [row] = run_sql(client, "SELECT event_id FROM seats WHERE id = :id", id=first["id"])
    seats = client.get(f"/events/{row.event_id}/seats", headers=user).json()
    assert [s["taken"] for s in seats] == [True, False]


def test_unknown_seat_and_event_return_404(client):
    user = new_user(client)
    unknown = 2**63 - 1
    r = client.post("/bookings", json={"seat_id": unknown}, headers=user)
    assert r.status_code == 404
    assert client.get(f"/events/{unknown}/seats", headers=user).status_code == 404


def test_who_can_do_what(client):
    event = {"name": "Show", "seats": 1}
    assert client.post("/events", json=event).status_code == 401
    assert client.post("/events", json=event, headers=new_user(client)).status_code == 403
    assert client.get("/events/1/seats").status_code == 401
    assert client.post("/bookings", json={"seat_id": 1}).status_code == 401


def test_unknown_strategy_stops_the_app(monkeypatch):
    monkeypatch.setenv("BOOKING_STRATEGY", "typo")
    with pytest.raises(RuntimeError, match="BOOKING_STRATEGY"):
        with TestClient(app):
            pass
