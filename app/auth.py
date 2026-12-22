import asyncio
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncConnection

ACCESS_TTL = timedelta(minutes=15)
REFRESH_TTL = timedelta(days=7)

router = APIRouter(prefix="/auth", tags=["auth"])
bearer = HTTPBearer(auto_error=False)
hasher = PasswordHasher()
# Checked when the email is unknown, so login takes the same time either way.
DUMMY_HASH = hasher.hash(secrets.token_urlsafe())

Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_lower=True,
        max_length=254,
        pattern=r"^[^@\s\x00]+@[^@\s\x00]+\.[^@\s\x00]+$",
    ),
]


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a role field is rejected, never ignored

    email: Email
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: Email
    password: str = Field(max_length=128)


class RefreshIn(BaseModel):
    refresh_token: str


class UserOut(BaseModel):
    id: int
    email: str
    role: str


class TokensOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def hash_token(token: str) -> str:
    # The token is 256 random bits, so a fast hash is enough. Argon2 is for guessable passwords.
    return hashlib.sha256(token.encode()).hexdigest()


def make_access_token(user_id: int, secret: str) -> str:
    claims = {"sub": str(user_id), "exp": datetime.now(UTC) + ACCESS_TTL}
    return jwt.encode(claims, secret, algorithm="HS256")


async def issue_tokens(
    conn: AsyncConnection, user_id: int, family_id: int, secret: str
) -> TokensOut:
    refresh_token = secrets.token_urlsafe(32)
    await conn.execute(
        text(
            "INSERT INTO refresh_tokens (family_id, token_hash, expires_at)"
            " VALUES (:family_id, :token_hash, :expires_at)"
        ),
        {
            "family_id": family_id,
            "token_hash": hash_token(refresh_token),
            "expires_at": datetime.now(UTC) + REFRESH_TTL,
        },
    )
    return TokensOut(access_token=make_access_token(user_id, secret), refresh_token=refresh_token)


@router.post("/register", status_code=201)
async def register(body: RegisterIn, request: Request) -> UserOut:
    password_hash = await asyncio.to_thread(hasher.hash, body.password)
    async with request.app.state.engine.begin() as conn:
        # The unique index decides, so two simultaneous requests cannot both insert.
        result = await conn.execute(
            text(
                "INSERT INTO users (email, password_hash) VALUES (:email, :password_hash)"
                " ON CONFLICT (email) DO NOTHING RETURNING id, email, role"
            ),
            {"email": body.email, "password_hash": password_hash},
        )
        user = result.one_or_none()
    if user is None:
        raise HTTPException(409, "Email already registered")
    return UserOut(id=user.id, email=user.email, role=user.role)


@router.post("/login")
async def login(body: LoginIn, request: Request) -> TokensOut:
    engine = request.app.state.engine
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT id, password_hash FROM users WHERE email = :email"), {"email": body.email}
        )
        user = result.one_or_none()
    # No database connection is held during the slow hash check.
    password_hash = user.password_hash if user else DUMMY_HASH
    password_ok = await asyncio.to_thread(verify_password, password_hash, body.password)
    if user is None or not password_ok:
        raise HTTPException(401, "Invalid email or password")
    async with engine.begin() as conn:
        family_id = await conn.scalar(
            text("INSERT INTO token_families (user_id) VALUES (:user_id) RETURNING id"),
            {"user_id": user.id},
        )
        return await issue_tokens(conn, user.id, family_id, request.app.state.jwt_secret)


@router.post("/refresh")
async def refresh(body: RefreshIn, request: Request) -> TokensOut:
    token_hash = hash_token(body.refresh_token)
    tokens = None
    # The 401 is raised after this block, because raising inside it would roll back the revoke.
    async with request.app.state.engine.begin() as conn:
        # family_id never changes, so it is safe to read before locking.
        family_id = await conn.scalar(
            text("SELECT family_id FROM refresh_tokens WHERE token_hash = :token_hash"),
            {"token_hash": token_hash},
        )
        if family_id is not None:
            # Lock order is always family, then token. Each is its own statement, so the token
            # is read after the family lock is held and shows what the previous holder committed.
            result = await conn.execute(
                text("SELECT user_id, revoked_at FROM token_families WHERE id = :id FOR UPDATE"),
                {"id": family_id},
            )
            family = result.one()
            # clock_timestamp() because now() is frozen at the start of the transaction.
            result = await conn.execute(
                text(
                    "SELECT id, used_at, expires_at <= clock_timestamp() AS expired"
                    " FROM refresh_tokens WHERE token_hash = :token_hash FOR UPDATE"
                ),
                {"token_hash": token_hash},
            )
            token = result.one()
            if token.used_at is not None:
                await conn.execute(
                    text(
                        "UPDATE token_families SET revoked_at = now()"
                        " WHERE id = :id AND revoked_at IS NULL"
                    ),
                    {"id": family_id},
                )
            elif family.revoked_at is None and not token.expired:
                await conn.execute(
                    text("UPDATE refresh_tokens SET used_at = now() WHERE id = :id"),
                    {"id": token.id},
                )
                tokens = await issue_tokens(
                    conn, family.user_id, family_id, request.app.state.jwt_secret
                )
    if tokens is None:
        raise HTTPException(401, "Invalid refresh token")
    return tokens


@router.post("/logout", status_code=204)
async def logout(body: RefreshIn, request: Request) -> None:
    async with request.app.state.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE token_families SET revoked_at = now() WHERE revoked_at IS NULL AND id ="
                " (SELECT family_id FROM refresh_tokens WHERE token_hash = :token_hash)"
            ),
            {"token_hash": hash_token(body.refresh_token)},
        )


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Row:
    unauthorized = HTTPException(
        401, "Invalid or expired access token", {"WWW-Authenticate": "Bearer"}
    )
    if credentials is None:
        raise unauthorized
    try:
        claims = jwt.decode(
            credentials.credentials,
            request.app.state.jwt_secret,
            algorithms=["HS256"],
            options={"require": ["exp", "sub"]},
        )
    except jwt.InvalidTokenError as exc:
        raise unauthorized from exc
    async with request.app.state.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT id, email, role FROM users WHERE id = :id"), {"id": int(claims["sub"])}
        )
        user = result.one_or_none()
    if user is None:
        raise unauthorized
    return user


async def require_admin(user: Annotated[Row, Depends(get_current_user)]) -> Row:
    if user.role != "admin":
        raise HTTPException(403, "Admin only")
    return user
