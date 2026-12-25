from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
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


# BOOKING_STRATEGY picks one of these. Each runs inside the transaction opened by create_booking.
STRATEGIES = {"naive": book_naive}


@router.post("/events", status_code=201, dependencies=[Depends(require_admin)])
async def create_event(body: EventIn, request: Request) -> EventOut:
    async with request.app.state.engine.begin() as conn:
        event_id = await insert_event(conn, body.name, body.seats)
    return EventOut(id=event_id, name=body.name, seats=body.seats)


@router.get("/events/{event_id}/seats", dependencies=[Depends(get_current_user)])
async def list_seats(event_id: Id, request: Request) -> list[SeatOut]:
    async with request.app.state.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT id, number, taken FROM seats WHERE event_id = :id ORDER BY number"),
            {"id": event_id},
        )
        seats = [SeatOut(id=r.id, number=r.number, taken=r.taken) for r in result]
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
