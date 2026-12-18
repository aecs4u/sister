"""Store each SISTER user's encrypted Google Drive OAuth grant."""

import os

import sqlalchemy as sa
from alembic import op

revision = "20261218_user_google_drive_oauth"
down_revision = "20261216_mortgage_summary"
branch_labels = None
depends_on = None


def _schema() -> str:
    return op.get_context().opts.get("sister_schema") or os.getenv("DATABASE_SCHEMA", "sister")


def upgrade() -> None:
    op.create_table(
        "user_google_drive_token",
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("scopes", sa.String(length=1024), nullable=True),
        sa.Column("encrypted_refresh_token", sa.String(length=1024), nullable=False),
        sa.Column("access_token", sa.String(length=2048), nullable=True),
        sa.Column("access_token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("granted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name="pk_user_google_drive_token"),
        schema=_schema(),
    )


def downgrade() -> None:
    op.drop_table("user_google_drive_token", schema=_schema())
