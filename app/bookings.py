from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Row, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import get_current_user, require_admin

ONE_ACTIVE_INDEX = "bookings_one_active_per_seat"

router = APIRouter(tags=["bookings"])

Id = Annotated[int, Field(ge=1, le=2**63 - 1)]  # fits a Postgres bigint


class EventIn(BaseModel):
    name: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00]+$")
    seats: int = Field(ge=1, le=10_000)


class EventOut(BaseModel):
    id: int
    name: str
    seats: int


class SeatOut(BaseModel):
    id: int
    number: int
    taken: bool
    held: bool


class HoldOut(BaseModel):
    seat_id: int
    held_until: datetime


class BookingIn(BaseModel):
    seat_id: Id


class BookingOut(BaseModel):
    id: int
    seat_id: int
    user_id: int


async def insert_event(conn: AsyncConnection, name: str, seats: int) -> int:
    event_id = await conn.scalar(
        text("INSERT INTO events (name) VALUES (:name) RETURNING id"), {"name": name}
    )
    await conn.execute(
        text(
            "INSERT INTO seats (event_id, number)"
            " SELECT CAST(:event_id AS bigint), generate_series(1, CAST(:seats AS integer))"
        ),
        {"event_id": event_id, "seats": seats},
    )
    return event_id


async def read_seat(conn: AsyncConnection, seat_id: int) -> Row | None:
    result = await conn.execute(text("SELECT taken FROM seats WHERE id = :id"), {"id": seat_id})
    return result.one_or_none()


async def book_naive(conn: AsyncConnection, seat_id: int, user_id: int) -> int:
    """Broken on purpose: another request can book the seat between the check and the write."""
    seat = await read_seat(conn, seat_id)
    if seat is None:
        raise HTTPException(404, "Seat not found")
    if seat.taken:
        raise HTTPException(409, "Seat already taken")
    booking_id = await conn.scalar(
        text("INSERT INTO bookings (seat_id, user_id) VALUES (:seat_id, :user_id) RETURNING id"),
        {"seat_id": seat_id, "user_id": user_id},
    )
    await conn.execute(text("UPDATE seats SET taken = true WHERE id = :id"), {"id": seat_id})
    return booking_id


async def lock_seat(conn: AsyncConnection, seat_id: int) -> Row:
    """Lock the seat until the transaction ends, and return what the last holder committed.

    Lock order: every path that changes a seat calls this before it writes any other row.
    """
    result = await conn.execute(
        text("SELECT taken, held_by, held_until FROM seats WHERE id = :id FOR UPDATE"),
        {"id": seat_id},
    )
    seat = result.one_or_none()
    if seat is None:
        raise HTTPException(404, "Seat not found")
    return seat


async def read_clock(conn: AsyncConnection) -> datetime:
    # clock_timestamp() because now() is frozen at the start of the transaction.
    return await conn.scalar(text("SELECT clock_timestamp()"))


async def has_live_hold(conn: AsyncConnection, seat: Row) -> bool:
    """Needs the locked seat. A time read in the locking query could be from before the wait."""
    return seat.held_until is not None and await read_clock(conn) < seat.held_until


async def insert_booking(conn: AsyncConnection, seat_id: int, user_id: int) -> int:
    """Only safe while the seat is locked."""
    booking_id = await conn.scalar(
        text("INSERT INTO bookings (seat_id, user_id) VALUES (:seat_id, :user_id) RETURNING id"),
        {"seat_id": seat_id, "user_id": user_id},
    )
    await conn.execute(
        text("UPDATE seats SET taken = true, held_by = NULL, held_until = NULL WHERE id = :id"),
        {"id": seat_id},
    )
    return booking_id


async def book_locked(conn: AsyncConnection, seat_id: int, user_id: int) -> int:
    seat = await lock_seat(conn, seat_id)
    if seat.taken:
        raise HTTPException(409, "Seat already taken")
    if seat.held_by != user_id and await has_live_hold(conn, seat):
        raise HTTPException(409, "Seat is held by someone else")
    return await insert_booking(conn, seat_id, user_id)


# BOOKING_STRATEGY picks one of these. Each runs inside the transaction opened by create_booking.
STRATEGIES = {"naive": book_naive, "locked": book_locked}


@router.post("/events", status_code=201, dependencies=[Depends(require_admin)])
async def create_event(body: EventIn, request: Request) -> EventOut:
    async with request.app.state.engine.begin() as conn:
        event_id = await insert_event(conn, body.name, body.seats)
    return EventOut(id=event_id, name=body.name, seats=body.seats)


@router.get("/events/{event_id}/seats", dependencies=[Depends(get_current_user)])
async def list_seats(event_id: Id, request: Request) -> list[SeatOut]:
    async with request.app.state.engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT id, number, taken, coalesce(held_until > clock_timestamp(), false) AS held"
                " FROM seats WHERE event_id = :id ORDER BY number"
            ),
            {"id": event_id},
        )
        seats = [SeatOut(id=r.id, number=r.number, taken=r.taken, held=r.held) for r in result]
    if not seats:  # every event has at least one seat
        raise HTTPException(404, "Event not found")
    return seats


@router.post("/bookings", status_code=201)
async def create_booking(
    body: BookingIn, request: Request, user: Annotated[Row, Depends(get_current_user)]
) -> BookingOut:
    try:
        async with request.app.state.engine.begin() as conn:
            booking_id = await request.app.state.book(conn, body.seat_id, user.id)
    except IntegrityError as exc:
        if ONE_ACTIVE_INDEX not in str(exc.orig):
            raise
        raise HTTPException(409, "Seat already taken") from exc
    return BookingOut(id=booking_id, seat_id=body.seat_id, user_id=user.id)


@router.post("/seats/{seat_id}/hold", status_code=201)
async def hold_seat(
    seat_id: Id, request: Request, user: Annotated[Row, Depends(get_current_user)]
) -> HoldOut:
    async with request.app.state.engine.begin() as conn:
        seat = await lock_seat(conn, seat_id)
        if seat.taken:
            raise HTTPException(409, "Seat already taken")
        if await has_live_hold(conn, seat):
            if seat.held_by != user.id:
                raise HTTPException(409, "Seat is held by someone else")
            held_until = seat.held_until  # asking again never adds time
        else:
            held_until = await conn.scalar(
                text(
                    "UPDATE seats SET held_by = :user_id,"
                    " held_until = clock_timestamp() + make_interval(secs => :seconds)"
                    " WHERE id = :id RETURNING held_until"
                ),
                {"user_id": user.id, "seconds": request.app.state.hold_seconds, "id": seat_id},
            )
    return HoldOut(seat_id=seat_id, held_until=held_until)


@router.post("/seats/{seat_id}/confirm", status_code=201)
async def confirm_hold(
    seat_id: Id,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=255)],
    request: Request,
    user: Annotated[Row, Depends(get_current_user)],
) -> BookingOut:
    key_reused = HTTPException(422, "Idempotency-Key was already used for another seat")
    async with request.app.state.engine.begin() as conn:
        seat = await lock_seat(conn, seat_id)
        # Before the other checks, so a retry gets its booking back after the hold is gone.
        result = await conn.execute(
            text(
                "SELECT seat_id, booking_id FROM idempotency_keys"
                " WHERE user_id = :user_id AND key = :key"
            ),
            {"user_id": user.id, "key": idempotency_key},
        )
        used = result.one_or_none()
        if used is not None:
            if used.seat_id != seat_id:
                raise key_reused
            return BookingOut(id=used.booking_id, seat_id=seat_id, user_id=user.id)
        if seat.taken:
            raise HTTPException(409, "Seat already taken")
        if seat.held_by != user.id:
            raise HTTPException(409, "You do not hold this seat")
        if not await has_live_hold(conn, seat):
            raise HTTPException(409, "Your hold has expired")
        booking_id = await insert_booking(conn, seat_id, user.id)
        result = await conn.execute(
            text(
                "INSERT INTO idempotency_keys (user_id, key, seat_id, booking_id)"
                " VALUES (:user_id, :key, :seat_id, :booking_id) ON CONFLICT DO NOTHING"
            ),
            {
                "user_id": user.id,
                "key": idempotency_key,
                "seat_id": seat_id,
                "booking_id": booking_id,
            },
        )
        # The same key confirmed another seat after the check above. Raising undoes this booking.
        if result.rowcount == 0:
            raise key_reused
    return BookingOut(id=booking_id, seat_id=seat_id, user_id=user.id)


@router.delete("/bookings/{booking_id}", status_code=204)
async def cancel_booking(
    booking_id: Id, request: Request, user: Annotated[Row, Depends(get_current_user)]
) -> None:
    async with request.app.state.engine.begin() as conn:
        # seat_id never changes, so it is safe to read before locking.
        seat_id = await conn.scalar(
            text("SELECT seat_id FROM bookings WHERE id = :id AND user_id = :user_id"),
            {"id": booking_id, "user_id": user.id},
        )
        if seat_id is None:
            raise HTTPException(404, "Booking not found")
        await lock_seat(conn, seat_id)
        result = await conn.execute(
            text("UPDATE bookings SET status = 'cancelled' WHERE id = :id AND status = 'active'"),
            {"id": booking_id},
        )
        # A repeated cancel must not free a seat that someone else has booked since.
        if result.rowcount == 1:
            await conn.execute(
                text("UPDATE seats SET taken = false WHERE id = :id"), {"id": seat_id}
            )
