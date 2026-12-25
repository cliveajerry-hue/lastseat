"""seat holds and idempotency keys

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-25
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("seats", sa.Column("held_by", sa.BigInteger, sa.ForeignKey("users.id")))
    op.add_column("seats", sa.Column("held_until", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "seats_hold_check", "seats", "(held_by IS NULL) = (held_until IS NULL)"
    )
    # Only successful confirms are stored, so every key points at the booking it created.
    op.create_table(
        "idempotency_keys",
        sa.Column("user_id", sa.BigInteger, sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("seat_id", sa.BigInteger, sa.ForeignKey("seats.id"), nullable=False),
        sa.Column("booking_id", sa.BigInteger, sa.ForeignKey("bookings.id"), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("idempotency_keys")
    op.drop_constraint("seats_hold_check", "seats")
    op.drop_column("seats", "held_until")
    op.drop_column("seats", "held_by")
