import asyncio
import os
import uuid
from contextlib import suppress
from datetime import timedelta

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


def at_the_same_moment(client, monkeypatch, step, *calls):
    """Send two requests, and hold each one after `step` until both have passed it.

    With the lock only one request can get there, so it goes on alone after a second.
    """
    both_passed = asyncio.Event()
    passed = []
    real_step = getattr(bookings, step)

    async def step_then_wait(*args):
        result = await real_step(*args)
        passed.append(step)
        if len(passed) == 2:
            both_passed.set()
        with suppress(TimeoutError):
            await asyncio.wait_for(both_passed.wait(), 10 if step == "read_seat" else 1)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(bookings, step, step_then_wait)
        return send_all(client, *calls)


def send_all(client, *calls):
    """Each call is (method, path, options). They all run at once on the app's event loop."""

    async def run():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            return await asyncio.gather(*(http.request(m, path, **kw) for m, path, kw in calls))

    return client.portal.call(run)


def codes(responses):
    return sorted(r.status_code for r in responses)


def book_call(seat_id, user):
    return "POST", "/bookings", {"json": {"seat_id": seat_id}, "headers": user}


def hold_call(seat_id, user):
    return "POST", f"/seats/{seat_id}/hold", {"headers": user}


def confirm_call(seat_id, user, key):
    return "POST", f"/seats/{seat_id}/confirm", {"headers": {**user, "Idempotency-Key": key}}


def cancel_call(booking_id, user):
    return "DELETE", f"/bookings/{booking_id}", {"headers": user}


def send(client, call):
    method, path, options = call
    return client.request(method, path, **options)


def held_seats(client, count, user):
    seat_ids = [seat["id"] for seat in new_seats(client, count)]
    for seat_id in seat_ids:
        assert send(client, hold_call(seat_id, user)).status_code == 201
    return seat_ids


def expire_hold(client, seat_id):
    sql = "UPDATE seats SET held_until = clock_timestamp() - interval '1 second' WHERE id = :id"
    run_sql(client, sql, id=seat_id)


def seat_row(client, seat_id):
    [row] = run_sql(client, "SELECT * FROM seats WHERE id = :id", id=seat_id)
    return row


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
    run_sql(client, "TRUNCATE bookings CASCADE")
    run_sql(client, index.indexdef)


@pytest.fixture
def naive(client, monkeypatch):
    monkeypatch.setattr(app.state, "book", bookings.book_naive)


def book_together(client, monkeypatch, seat_id, step):
    calls = [book_call(seat_id, new_user(client)) for _ in range(2)]
    return codes(at_the_same_moment(client, monkeypatch, step, *calls))


def test_naive_double_books_every_time_without_the_index(client, monkeypatch, naive, without_index):
    for seat in new_seats(client, 10):
        assert book_together(client, monkeypatch, seat["id"], "read_seat") == [201, 201]
        assert len(set(active_bookings(client, seat["id"]))) == 2


def test_index_stops_the_same_race(client, monkeypatch, naive):
    for seat in new_seats(client, 10):
        assert book_together(client, monkeypatch, seat["id"], "read_seat") == [201, 409]
        assert len(active_bookings(client, seat["id"])) == 1


def test_lock_stops_the_same_race_without_the_index(client, monkeypatch, without_index):
    for seat in new_seats(client, 3):
        assert book_together(client, monkeypatch, seat["id"], "lock_seat") == [201, 409]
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
    assert send(client, hold_call(unknown, user)).status_code == 404
    assert send(client, confirm_call(unknown, user, "k")).status_code == 404
    assert send(client, cancel_call(unknown, user)).status_code == 404


def test_who_can_do_what(client):
    event = {"name": "Show", "seats": 1}
    assert client.post("/events", json=event).status_code == 401
    assert client.post("/events", json=event, headers=new_user(client)).status_code == 403
    assert client.get("/events/1/seats").status_code == 401
    assert client.post("/bookings", json={"seat_id": 1}).status_code == 401
    assert send(client, hold_call(1, {})).status_code == 401
    assert send(client, confirm_call(1, {}, "k")).status_code == 401
    assert send(client, cancel_call(1, {})).status_code == 401


def test_unknown_strategy_stops_the_app(monkeypatch):
    monkeypatch.setenv("BOOKING_STRATEGY", "typo")
    with pytest.raises(RuntimeError, match="BOOKING_STRATEGY"):
        with TestClient(app):
            pass


@pytest.mark.parametrize("seconds", ["0", "-1"])
def test_bad_hold_seconds_stops_the_app(monkeypatch, seconds):
    monkeypatch.setenv("HOLD_SECONDS", seconds)
    with pytest.raises(RuntimeError, match="HOLD_SECONDS"):
        with TestClient(app):
            pass


def test_booking_a_seat_without_a_hold_does_not_read_the_clock(client, monkeypatch):
    async def fail(conn):
        raise AssertionError("an extra query would make the lock look slower in the benchmark")

    monkeypatch.setattr(bookings, "read_clock", fail)
    [seat] = new_seats(client, 1)
    assert send(client, book_call(seat["id"], new_user(client))).status_code == 201


def test_hold_then_confirm(client, monkeypatch):
    monkeypatch.setattr(app.state, "hold_seconds", 60)
    owner, other = new_user(client), new_user(client)
    [seat_id] = held_seats(client, 1, owner)
    [row] = run_sql(
        client,
        "SELECT held_until - clock_timestamp() AS left FROM seats WHERE id = :id",
        id=seat_id,
    )
    assert timedelta(seconds=50) < row.left <= timedelta(seconds=60)
    assert send(client, hold_call(seat_id, other)).status_code == 409
    assert send(client, book_call(seat_id, other)).status_code == 409
    assert send(client, confirm_call(seat_id, other, "k")).status_code == 409
    r = send(client, confirm_call(seat_id, owner, "k"))
    assert r.status_code == 201
    assert active_bookings(client, seat_id) == [r.json()["user_id"]]
    seat = seat_row(client, seat_id)
    assert seat.taken and seat.held_by is None and seat.held_until is None
    assert send(client, hold_call(seat_id, other)).status_code == 409


def test_holding_again_adds_no_time(client):
    user = new_user(client)
    [seat_id] = held_seats(client, 1, user)
    before = seat_row(client, seat_id).held_until
    assert send(client, hold_call(seat_id, user)).status_code == 201
    assert seat_row(client, seat_id).held_until == before


def test_booking_directly_uses_up_your_own_hold(client):
    user = new_user(client)
    [seat_id] = held_seats(client, 1, user)
    assert send(client, book_call(seat_id, user)).status_code == 201
    assert seat_row(client, seat_id).held_by is None


def test_seat_list_shows_live_holds_only(client):
    user = new_user(client)
    live, expired = held_seats(client, 1, user) + held_seats(client, 1, user)
    expire_hold(client, expired)
    for seat_id, held in [(live, True), (expired, False)]:
        event_id = seat_row(client, seat_id).event_id
        [seat] = client.get(f"/events/{event_id}/seats", headers=user).json()
        assert seat == {"id": seat_id, "number": 1, "taken": False, "held": held}


@pytest.mark.parametrize(("offset", "status"), [(-1, 201), (0, 409), (1, 409)])
def test_a_hold_ends_exactly_at_held_until(client, monkeypatch, offset, status):
    user = new_user(client)
    [seat_id] = held_seats(client, 1, user)
    clock = seat_row(client, seat_id).held_until + timedelta(microseconds=offset)

    async def fixed_clock(conn):
        return clock

    monkeypatch.setattr(bookings, "read_clock", fixed_clock)
    assert send(client, confirm_call(seat_id, user, "k")).status_code == status
    assert len(active_bookings(client, seat_id)) == (status == 201)


def test_an_expired_hold_cannot_be_confirmed_and_the_seat_is_free(client):
    old, new = new_user(client), new_user(client)
    to_hold, to_book = held_seats(client, 2, old)
    for seat_id in (to_hold, to_book):
        expire_hold(client, seat_id)
        assert send(client, confirm_call(seat_id, old, "k")).status_code == 409
    assert send(client, hold_call(to_hold, new)).status_code == 201
    assert send(client, book_call(to_book, new)).status_code == 201


def test_two_users_hold_the_same_seat(client, monkeypatch):
    [seat] = new_seats(client, 1)
    calls = [hold_call(seat["id"], new_user(client)) for _ in range(2)]
    assert codes(at_the_same_moment(client, monkeypatch, "lock_seat", *calls)) == [201, 409]


def test_confirm_races_a_hold_on_an_expired_seat(client, monkeypatch):
    old, new = new_user(client), new_user(client)
    [seat_id] = held_seats(client, 1, old)
    expire_hold(client, seat_id)
    confirm, hold = at_the_same_moment(
        client, monkeypatch, "lock_seat", confirm_call(seat_id, old, "k"), hold_call(seat_id, new)
    )
    assert (confirm.status_code, hold.status_code) == (409, 201)
    assert active_bookings(client, seat_id) == []


def test_hold_expires_while_confirm_is_running(client, monkeypatch):
    """Confirm reads the clock just before expiry, and the other user holds just after it."""
    old, new = new_user(client), new_user(client)
    [seat_id] = held_seats(client, 1, old)
    expire_hold(client, seat_id)
    just_before = seat_row(client, seat_id).held_until - timedelta(microseconds=1)
    real_read_clock = bookings.read_clock

    async def run():
        confirm_checking, hold_done = asyncio.Event(), asyncio.Event()

        async def read_clock(conn):
            if confirm_checking.is_set():
                return await real_read_clock(conn)
            confirm_checking.set()
            # Without the lock the hold finishes here. With it, the hold is stuck behind us.
            with suppress(TimeoutError):
                await asyncio.wait_for(hold_done.wait(), 1)
            return just_before

        async def hold_after_the_check(http):
            await confirm_checking.wait()
            method, path, options = hold_call(seat_id, new)
            response = await http.request(method, path, **options)
            hold_done.set()
            return response

        monkeypatch.setattr(bookings, "read_clock", read_clock)
        method, path, options = confirm_call(seat_id, old, "k")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            return await asyncio.gather(
                http.request(method, path, **options), hold_after_the_check(http)
            )

    confirm, hold = client.portal.call(run)
    assert (confirm.status_code, hold.status_code) == (201, 409)
    assert len(active_bookings(client, seat_id)) == 1


def test_retry_returns_the_original_booking_after_the_hold_is_gone(client):
    user = new_user(client)
    [seat_id] = held_seats(client, 1, user)
    original = send(client, confirm_call(seat_id, user, "k"))
    assert original.status_code == 201

    def assert_retry_is_the_same():
        retry = send(client, confirm_call(seat_id, user, "k"))
        assert (retry.status_code, retry.json()) == (201, original.json())

    assert_retry_is_the_same()  # the hold is used up and the seat is taken
    assert len(active_bookings(client, seat_id)) == 1
    assert send(client, confirm_call(seat_id, user, "other")).status_code == 409
    assert send(client, cancel_call(original.json()["id"], user)).status_code == 204
    assert send(client, hold_call(seat_id, user)).status_code == 201
    expire_hold(client, seat_id)
    assert_retry_is_the_same()  # the seat is free and its hold has expired
    assert active_bookings(client, seat_id) == []


def test_duplicate_confirms_at_the_same_moment_make_one_booking(client, monkeypatch):
    user = new_user(client)
    for seat_id in held_seats(client, 3, user):
        call = confirm_call(seat_id, user, f"k{seat_id}")
        first, second = at_the_same_moment(client, monkeypatch, "has_live_hold", call, call)
        assert (first.status_code, second.status_code) == (201, 201)
        assert first.json() == second.json()
        assert len(active_bookings(client, seat_id)) == 1


def test_same_key_for_another_seat_is_rejected(client):
    user, other = new_user(client), new_user(client)
    first, second = held_seats(client, 2, user)
    assert send(client, confirm_call(first, user, "k")).status_code == 201
    assert send(client, confirm_call(second, user, "k")).status_code == 422
    assert active_bookings(client, second) == []
    # Keys belong to one user, so someone else can use the same text.
    [seat_id] = held_seats(client, 1, other)
    assert send(client, confirm_call(seat_id, other, "k")).status_code == 201


def test_same_key_for_two_seats_at_the_same_moment(client, monkeypatch):
    for attempt in range(5):
        user = new_user(client)
        seat_ids = held_seats(client, 2, user)
        # Both requests are past the key check here, so only the primary key can stop one.
        responses = at_the_same_moment(
            client,
            monkeypatch,
            "has_live_hold",
            *(confirm_call(seat_id, user, f"k{attempt}") for seat_id in seat_ids),
        )
        assert codes(responses) == [201, 422]
        for seat_id, response in zip(seat_ids, responses, strict=True):
            won = response.status_code == 201
            assert len(active_bookings(client, seat_id)) == won
            seat = seat_row(client, seat_id)
            assert seat.taken == won and (seat.held_by is None) == won


def test_a_failed_confirm_does_not_use_up_the_key(client):
    user = new_user(client)
    [seat] = new_seats(client, 1)
    assert send(client, confirm_call(seat["id"], user, "k")).status_code == 409
    assert send(client, hold_call(seat["id"], user)).status_code == 201
    assert send(client, confirm_call(seat["id"], user, "k")).status_code == 201


def test_key_must_be_1_to_255_characters(client):
    user = new_user(client)
    [seat_id] = held_seats(client, 1, user)
    assert client.post(f"/seats/{seat_id}/confirm", headers=user).status_code == 422
    assert send(client, confirm_call(seat_id, user, "")).status_code == 422
    assert send(client, confirm_call(seat_id, user, "k" * 256)).status_code == 422
    assert send(client, confirm_call(seat_id, user, "k" * 255)).status_code == 201


def test_cancel_then_rebook(client):
    first, second = new_user(client), new_user(client)
    [seat] = new_seats(client, 1)
    booking_id = send(client, book_call(seat["id"], first)).json()["id"]
    assert send(client, cancel_call(booking_id, second)).status_code == 404
    assert len(active_bookings(client, seat["id"])) == 1
    assert send(client, cancel_call(booking_id, first)).status_code == 204
    assert active_bookings(client, seat["id"]) == []
    rebooked = send(client, book_call(seat["id"], second))
    assert rebooked.status_code == 201
    # Cancelling the old booking again must not free the seat under its new owner.
    assert send(client, cancel_call(booking_id, first)).status_code == 204
    assert active_bookings(client, seat["id"]) == [rebooked.json()["user_id"]]
    assert seat_row(client, seat["id"]).taken


def test_mixed_rush_has_no_errors_and_no_double_bookings(client, without_index):
    """Every endpoint at once on two seats. A deadlock would surface here as an exception."""
    users = [new_user(client) for _ in range(4)]
    seat_ids = [seat["id"] for seat in new_seats(client, 2)]
    for attempt in range(5):
        calls = []
        for user in users:
            for seat_id in seat_ids:
                calls += [
                    hold_call(seat_id, user),
                    confirm_call(seat_id, user, f"k{attempt}"),
                    book_call(seat_id, user),
                ]
        rows = run_sql(client, "SELECT id, user_id FROM bookings WHERE status = 'active'")
        for row in rows:
            token = make_access_token(row.user_id, os.environ["JWT_SECRET"])
            calls.append(cancel_call(row.id, {"Authorization": f"Bearer {token}"}))
        assert set(codes(send_all(client, *calls))) <= {201, 204, 409, 422}
        for seat_id in seat_ids:
            assert len(active_bookings(client, seat_id)) == seat_row(client, seat_id).taken
