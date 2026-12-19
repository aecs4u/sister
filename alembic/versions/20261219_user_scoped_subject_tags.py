"""Scope subject tags to their author to prevent cross-account label disclosure."""

import os
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20261219_user_scoped_subject_tags"
down_revision: Union[str, None] = "20261218_user_google_drive_oauth"
branch_labels: Union[str, Sequence[str], None] = None
depends_on = None


def _schema() -> str:
    return op.get_context().opts.get("sister_schema") or os.getenv("DATABASE_SCHEMA", "sister")


def upgrade() -> None:
    schema = _schema()
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("subject_tag", schema=schema):
        return
    columns = {column["name"] for column in inspector.get_columns("subject_tag", schema=schema)}
    if "owner_user_id" not in columns:
        op.add_column("subject_tag", sa.Column("owner_user_id", sa.String(), nullable=True), schema=schema)
        op.execute(
            sa.text(f"UPDATE {schema}.subject_tag SET owner_user_id = COALESCE(NULLIF(created_by, ''), '__legacy__')")
        )
        op.alter_column("subject_tag", "owner_user_id", nullable=False, schema=schema)
    pk = inspector.get_pk_constraint("subject_tag", schema=schema)
    if pk.get("constrained_columns") != ["subject_type", "subject_code", "owner_user_id", "tag_key"]:
        op.drop_constraint(pk.get("name") or "pk_subject_tag", "subject_tag", type_="primary", schema=schema)
        op.create_primary_key(
            "pk_subject_tag",
            "subject_tag",
            ["subject_type", "subject_code", "owner_user_id", "tag_key"],
            schema=schema,
        )
    indexes = {index["name"] for index in inspector.get_indexes("subject_tag", schema=schema)}
    if "ix_subject_tag_owner" not in indexes:
        op.create_index(
            "ix_subject_tag_owner", "subject_tag", ["owner_user_id", "subject_type", "tag_key"], schema=schema
        )


def downgrade() -> None:
    schema = _schema()
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("subject_tag", schema=schema):
        return
    indexes = {index["name"] for index in inspector.get_indexes("subject_tag", schema=schema)}
    if "ix_subject_tag_owner" in indexes:
        op.drop_index("ix_subject_tag_owner", table_name="subject_tag", schema=schema)
    # The earlier global-tag key cannot represent the same label from two owners. Keep one spelling per old key.
    op.execute(
        sa.text(
            f"DELETE FROM {schema}.subject_tag a USING {schema}.subject_tag b "
            "WHERE a.subject_type = b.subject_type AND a.subject_code = b.subject_code "
            "AND a.tag_key = b.tag_key AND a.ctid > b.ctid"
        )
    )
    pk = sa.inspect(op.get_bind()).get_pk_constraint("subject_tag", schema=schema)
    op.drop_constraint(pk.get("name") or "pk_subject_tag", "subject_tag", type_="primary", schema=schema)
    op.create_primary_key("pk_subject_tag", "subject_tag", ["subject_type", "subject_code", "tag_key"], schema=schema)
    op.drop_column("subject_tag", "owner_user_id", schema=schema)
