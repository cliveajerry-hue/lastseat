import asyncio
import os
import socket
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app import bookings, seat_cache
from app.main import app
from bench.clear_redis import clear_redis
from tests.test_auth import run_sql
from tests.test_bookings import (
    active_bookings,
    book_call,
    cancel_call,
    codes,
    confirm_call,
    expire_hold,
    hold_call,
    new_seats,
    new_user,
    seat_row,
    send,
    send_all,
    without_index,  # noqa: F401, a fixture
)


@pytest.fixture
def long_ttl(monkeypatch):
    """So a slow test machine cannot turn an expected hit into a miss."""
    monkeypatch.setattr(seat_cache, "SEAT_CACHE_TTL", timedelta(seconds=60))


class Event:
    """One event with one seat, and a user who reads its list."""

    def __init__(self, client):
        self.client = client
        self.reader = new_user(client)
        [seat] = new_seats(client, 1)
        self.seat_id = seat["id"]
        self.path = f"/events/{seat_row(client, self.seat_id).event_id}/seats"
        clear_redis(os.environ["REDIS_URL"])  # new_seats has read the list already

    def read(self):
        """Returns the X-Cache header, and whether the list shows the seat as taken and as held."""
        r = self.client.get(self.path, headers=self.reader)
        assert r.status_code == 200
        [seat] = r.json()
        return r.headers["X-Cache"], seat["taken"], seat["held"]


def test_second_read_is_a_hit_with_the_same_answer(client, long_ttl):
    event = Event(client)
    first = client.get(event.path, headers=event.reader)
    second = client.get(event.path, headers=event.reader)
    assert (first.headers["X-Cache"], second.headers["X-Cache"]) == ("miss", "hit")
    assert first.headers["Content-Type"] == second.headers["Content-Type"] == "application/json"
    assert first.json() == second.json()
    assert first.json() == [{"id": event.seat_id, "number": 1, "taken": False, "held": False}]


def test_a_cached_list_still_needs_a_login(client, long_ttl):
    event = Event(client)
    event.read()
    assert event.read()[0] == "hit"
    assert client.get(event.path).status_code == 401


def test_a_list_lives_for_the_normal_ttl(client):
    event = Event(client)
    assert event.read()[0] == "miss"
    time.sleep(seat_cache.SEAT_CACHE_TTL.total_seconds())
    assert event.read()[0] == "miss"


@pytest.mark.parametrize("write", ["book", "hold", "confirm", "cancel"])
def test_every_write_clears_the_list_after_its_commit(client, monkeypatch, long_ttl, write):
    event = Event(client)
    user, seat_id = new_user(client), event.seat_id
    if write == "confirm":
        assert send(client, hold_call(seat_id, user)).status_code == 201
    if write == "cancel":
        booking_id = send(client, book_call(seat_id, user)).json()["id"]
    call, after = {
        "book": lambda: (book_call(seat_id, user), (True, False)),
        "hold": lambda: (hold_call(seat_id, user), (False, True)),
        "confirm": lambda: (confirm_call(seat_id, user, "k"), (True, False)),
        "cancel": lambda: (cancel_call(booking_id, user), (False, False)),
    }[write]()
    event.read()
    status, *before = event.read()
    assert status == "hit" and tuple(before) != after

    seen_by_others = []
    real_clear = app.state.seat_cache.clear

    async def clear(event_id):
        # Another connection only sees the change if it was committed before this clear.
        async with app.state.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT taken, held_by FROM seats WHERE id = :id"),
                    {"id": seat_id},
                )
            ).one()
        seen_by_others.append((row.taken, row.held_by is not None))
        return await real_clear(event_id)

    monkeypatch.setattr(app.state.seat_cache, "clear", clear)
    r = send(client, call)
    assert r.status_code in (201, 204) and r.headers["X-Cache"] == "cleared"
    assert seen_by_others == [after]
    assert event.read() == ("miss", *after)


def test_failed_writes_do_not_clear_the_list(client, monkeypatch, long_ttl):
    event = Event(client)
    owner, other = new_user(client), new_user(client)
    booking_id = send(client, book_call(event.seat_id, owner)).json()["id"]
    event.read()

    def assert_fails_without_clearing(call, status):
        r = send(client, call)
        assert r.status_code == status and "X-Cache" not in r.headers
        assert event.read()[0] == "hit"

    assert_fails_without_clearing(book_call(event.seat_id, other), 409)
    assert_fails_without_clearing(hold_call(event.seat_id, other), 409)
    assert_fails_without_clearing(confirm_call(event.seat_id, other, "k"), 409)
    assert_fails_without_clearing(cancel_call(booking_id, other), 404)

    # The booking code succeeds here, and then the unique index undoes the whole transaction.
    async def book_without_checks(conn, seat_id, user_id):
        return await bookings.insert_booking(conn, seat_id, user_id)

    monkeypatch.setattr(app.state, "book", book_without_checks)
    assert_fails_without_clearing(book_call(event.seat_id, other), 409)


def test_naive_booking_clears_the_list_too(client, monkeypatch, long_ttl):
    monkeypatch.setattr(app.state, "book", bookings.book_naive)
    event = Event(client)
    event.read()
    r = send(client, book_call(event.seat_id, new_user(client)))
    assert (r.status_code, r.headers["X-Cache"]) == (201, "cleared")
    assert event.read() == ("miss", True, False)


def test_the_cache_never_shows_an_expired_hold_as_held(client, monkeypatch, long_ttl):
    monkeypatch.setattr(app.state, "hold_seconds", 0.7)
    event = Event(client)
    assert send(client, hold_call(event.seat_id, new_user(client))).status_code == 201
    assert event.read() == ("miss", False, True)
    assert event.read() == ("hit", False, True)
    sql = "SELECT held_until <= clock_timestamp() AS expired FROM seats WHERE id = :id"
    for _ in range(1000):
        # Asked before the read, so an expired hold here was expired for the read as well.
        [row] = run_sql(client, sql, id=event.seat_id)
        _, _, held = event.read()
        if row.expired:
            assert not held
            return
    pytest.fail("the hold never expired")


def test_an_expired_hold_does_not_shorten_the_ttl(client, long_ttl):
    event = Event(client)
    assert send(client, hold_call(event.seat_id, new_user(client))).status_code == 201
    expire_hold(client, event.seat_id)
    assert event.read() == ("miss", False, False)
    assert event.read() == ("hit", False, False)


def test_a_stale_list_cannot_cause_a_double_booking(client, monkeypatch, without_index):  # noqa: F811
    """A reader loads the list, a booking commits and clears, and only then the reader saves."""
    ttl = 2
    monkeypatch.setattr(seat_cache, "SEAT_CACHE_TTL", timedelta(seconds=ttl))
    event = Event(client)
    winner = new_user(client)
    losers = [new_user(client) for _ in range(5)]
    cache = app.state.seat_cache
    real_save = cache.save

    async def run():
        loaded, booked = asyncio.Event(), asyncio.Event()

        async def save_late(*args):
            loaded.set()
            await asyncio.wait_for(booked.wait(), 10)
            await real_save(*args)

        async def book_after_the_load(http):
            await asyncio.wait_for(loaded.wait(), 10)
            method, path, options = book_call(event.seat_id, winner)
            response = await http.request(method, path, **options)
            booked.set()
            return response

        monkeypatch.setattr(cache, "save", save_late)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            return await asyncio.gather(
                http.get(event.path, headers=event.reader), book_after_the_load(http)
            )

    _, booking = client.portal.call(run)
    committed_by = time.monotonic()
    monkeypatch.setattr(cache, "save", real_save)
    assert booking.status_code == 201 and booking.headers["X-Cache"] == "cleared"

    assert event.read() == ("hit", False, False)  # the stale list says the seat is free
    responses = send_all(client, *(book_call(event.seat_id, user) for user in losers))
    assert codes(responses) == [409] * 5
    assert send(client, hold_call(event.seat_id, losers[0])).status_code == 409
    assert active_bookings(client, event.seat_id) == [booking.json()["user_id"]]
    assert event.read() == ("hit", False, False)  # failed bookings did not clear it

    time.sleep(max(0, committed_by + ttl - time.monotonic()))
    assert event.read() == ("miss", True, False)


@pytest.fixture(params=["down", "slow"])
def broken_redis(request, monkeypatch):
    if request.param == "down":
        monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/1")  # nothing listens on port 1
        yield
        return
    with socket.create_server(("127.0.0.1", 0), backlog=100) as server:  # it never answers
        monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{server.getsockname()[1]}/1")
        yield


def test_everything_works_and_stays_fast_with_a_broken_redis(broken_redis, monkeypatch):
    # The one failing call may use the whole timeout. Every later call is skipped.
    monkeypatch.setattr(seat_cache, "PAUSE", 60)
    monkeypatch.delenv("SEAT_CACHE", raising=False)
    with TestClient(app) as client:
        user = new_user(client)
        admin = new_user(client, role="admin")
        event = client.post("/events", json={"name": "Show", "seats": 2}, headers=admin).json()
        path = f"/events/{event['id']}/seats"
        start = time.monotonic()
        r = client.get(path, headers=user)
        assert (r.status_code, r.headers["X-Cache"]) == (200, "error")
        assert time.monotonic() - start < 1  # a Redis client with a 2 second timeout fails this
        first, second = (seat["id"] for seat in r.json())

        async def fail(*args):
            raise AssertionError("Redis was called again during the pause")

        monkeypatch.setattr(app.state.seat_cache.redis, "execute_command", fail)
        booking = send(client, book_call(first, user))
        assert (booking.status_code, booking.headers["X-Cache"]) == (201, "error")
        assert send(client, hold_call(second, user)).status_code == 201
        assert send(client, confirm_call(second, user, "k")).status_code == 201
        assert send(client, cancel_call(booking.json()["id"], user)).status_code == 204
        seats = client.get(path, headers=user).json()
        assert [seat["taken"] for seat in seats] == [False, True]


def test_the_cache_comes_back_after_the_pause(client, monkeypatch, long_ttl):
    event = Event(client)
    monkeypatch.setattr(app.state.seat_cache, "paused_until", time.monotonic() + 60)
    assert event.read()[0] == "error"
    monkeypatch.setattr(app.state.seat_cache, "paused_until", time.monotonic())
    assert [event.read()[0], event.read()[0]] == ["miss", "hit"]


def test_cache_off(monkeypatch):
    monkeypatch.setenv("SEAT_CACHE", "off")
    with TestClient(app) as client:
        assert app.state.seat_cache is None
        event = Event(client)
        assert [event.read(), event.read()] == [("off", False, False)] * 2
        r = send(client, book_call(event.seat_id, new_user(client)))
        assert r.status_code == 201 and "X-Cache" not in r.headers
        assert event.read() == ("off", True, False)


def test_unknown_cache_setting_stops_the_app(monkeypatch):
    monkeypatch.setenv("SEAT_CACHE", "yes")
    with pytest.raises(RuntimeError, match="SEAT_CACHE"):
        with TestClient(app):
            pass


@pytest.mark.parametrize("url", ["redis://127.0.0.1:1", "redis://127.0.0.1:1/0"])
def test_refuses_to_clear_the_redis_database_of_the_app(url):
    # Port 1 has no Redis, so a broken guard cannot damage anything.
    with pytest.raises(RuntimeError, match="Refusing to clear Redis database 0"):
        clear_redis(url)
