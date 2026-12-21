"""Add private valuation cases and immutable scenario snapshots."""

import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261215_valuation_case_workflow"
down_revision: Union[str, None] = "20261214_retarget_istat_v1_ref"
branch_labels: Union[str, Sequence[str], None] = None
depends_on = None


def _schema() -> str:
    return op.get_context().opts.get("sister_schema") or os.getenv("DATABASE_SCHEMA", "sister")


def _archive_schema() -> str:
    return os.getenv("DATABASE_ARCHIVE_SCHEMA", "sister_archive")


def upgrade() -> None:
    schema = _schema()
    archive = _archive_schema()

    op.create_table(
        "valuation_case",
        sa.Column("case_id", sa.String(32), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("purpose", sa.String(24), nullable=False),
        sa.Column("status", sa.String(16), server_default="open", nullable=False),
        sa.Column("source_document_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "purpose IN ('sale', 'purchase', 'portfolio', 'credit', 'tax', 'other')",
            name="ck_valuation_case_purpose",
        ),
        sa.CheckConstraint("status IN ('open', 'completed', 'archived')", name="ck_valuation_case_status"),
        sa.CheckConstraint("length(trim(title)) > 0", name="ck_valuation_case_title_nonempty"),
        sa.ForeignKeyConstraint(
            ["source_document_id"],
            [f"{schema}.document.id"],
            ondelete="SET NULL",
            name="fk_valuation_case_source_document",
        ),
        sa.PrimaryKeyConstraint("case_id", name="pk_valuation_case"),
        schema=schema,
    )
    op.create_index("ix_valuation_case_user_updated", "valuation_case", ["user_id", "updated_at"], schema=schema)

    op.create_table(
        "valuation_case_asset",
        sa.Column("case_id", sa.String(32), nullable=False),
        sa.Column("asset_key", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("cadastre_type", sa.String(1), nullable=False),
        sa.Column("municipality_code", sa.String(), nullable=True),
        sa.Column("municipality", sa.String(), nullable=True),
        sa.Column("province", sa.String(), nullable=True),
        sa.Column("section", sa.String(), nullable=True),
        sa.Column("sheet", sa.Text(), nullable=False),
        sa.Column("parcel", sa.Text(), nullable=False),
        sa.Column("subunit", sa.String(), nullable=True),
        sa.Column("category", sa.String(16), nullable=True),
        sa.Column("area_sqm", sa.Numeric(12, 2), nullable=True),
        sa.Column("area_source", sa.Text(), nullable=True),
        sa.Column("cadastral_value", sa.Numeric(14, 2), nullable=True),
        sa.Column("cadastral_value_note", sa.Text(), nullable=True),
        sa.CheckConstraint("position > 0", name="ck_valuation_case_asset_position"),
        sa.CheckConstraint("area_sqm IS NULL OR area_sqm > 0", name="ck_valuation_case_asset_area"),
        sa.CheckConstraint(
            "cadastral_value IS NULL OR cadastral_value >= 0", name="ck_valuation_case_asset_cadastral_value"
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            [f"{schema}.valuation_case.case_id"],
            ondelete="CASCADE",
            name="fk_valuation_case_asset_case",
        ),
        sa.ForeignKeyConstraint(
            ["asset_key"], [f"{schema}.property_asset.asset_key"], name="fk_valuation_case_asset_asset"
        ),
        sa.PrimaryKeyConstraint("case_id", "asset_key", name="pk_valuation_case_asset"),
        schema=schema,
    )
    op.create_index("ix_valuation_case_asset_asset", "valuation_case_asset", ["asset_key"], schema=schema)

    op.create_table(
        "valuation_case_asset_right",
        sa.Column("case_id", sa.String(32), nullable=False),
        sa.Column("asset_key", sa.String(64), nullable=False),
        sa.Column("right_index", sa.Integer(), nullable=False),
        sa.Column("right_type", sa.String(32), nullable=False),
        sa.Column("right_description", sa.Text(), nullable=False),
        sa.Column("share_numerator", sa.Integer(), nullable=True),
        sa.Column("share_denominator", sa.Integer(), nullable=True),
        sa.Column("share_display", sa.String(80), nullable=True),
        sa.CheckConstraint("right_index > 0", name="ck_valuation_case_asset_right_index"),
        sa.CheckConstraint(
            "(share_numerator IS NULL AND share_denominator IS NULL) OR "
            "(share_numerator > 0 AND share_denominator > 0 AND share_numerator <= share_denominator)",
            name="ck_valuation_case_asset_right_share",
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "asset_key"],
            [f"{schema}.valuation_case_asset.case_id", f"{schema}.valuation_case_asset.asset_key"],
            ondelete="CASCADE",
            name="fk_valuation_case_asset_right_asset",
        ),
        sa.PrimaryKeyConstraint("case_id", "asset_key", "right_index", name="pk_valuation_case_asset_right"),
        schema=schema,
    )

    op.create_table(
        "valuation_case_scenario",
        sa.Column("case_id", sa.String(32), nullable=False),
        sa.Column("scenario_no", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("reference_date", sa.Date(), nullable=False),
        sa.Column("source_document_id", sa.BigInteger(), nullable=True),
        sa.Column("assumptions", sa.Text(), nullable=True),
        sa.Column("conclusion_min", sa.Numeric(14, 2), nullable=True),
        sa.Column("conclusion_max", sa.Numeric(14, 2), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("scenario_no > 0", name="ck_valuation_case_scenario_number"),
        sa.CheckConstraint(
            "(conclusion_min IS NULL AND conclusion_max IS NULL) OR "
            "(conclusion_min > 0 AND conclusion_max >= conclusion_min)",
            name="ck_valuation_case_scenario_conclusion",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            [f"{schema}.valuation_case.case_id"],
            ondelete="CASCADE",
            name="fk_valuation_case_scenario_case",
        ),
        sa.ForeignKeyConstraint(
            ["source_document_id"],
            [f"{schema}.document.id"],
            ondelete="SET NULL",
            name="fk_valuation_case_scenario_source_document",
        ),
        sa.PrimaryKeyConstraint("case_id", "scenario_no", name="pk_valuation_case_scenario"),
        schema=schema,
    )
    op.create_index(
        "ix_valuation_case_scenario_created", "valuation_case_scenario", ["case_id", "created_at"], schema=schema
    )

    op.create_table(
        "valuation_case_scenario_payload",
        sa.Column("case_id", sa.String(32), nullable=False),
        sa.Column("scenario_no", sa.Integer(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id", "scenario_no"],
            [f"{schema}.valuation_case_scenario.case_id", f"{schema}.valuation_case_scenario.scenario_no"],
            ondelete="CASCADE",
            name="fk_valuation_case_scenario_payload_scenario",
        ),
        sa.PrimaryKeyConstraint("case_id", "scenario_no", name="pk_valuation_case_scenario_payload"),
        schema=archive,
    )


def downgrade() -> None:
    schema = _schema()
    archive = _archive_schema()
    op.drop_table("valuation_case_scenario_payload", schema=archive)
    op.drop_index("ix_valuation_case_scenario_created", table_name="valuation_case_scenario", schema=schema)
    op.drop_table("valuation_case_scenario", schema=schema)
    op.drop_table("valuation_case_asset_right", schema=schema)
    op.drop_index("ix_valuation_case_asset_asset", table_name="valuation_case_asset", schema=schema)
    op.drop_table("valuation_case_asset", schema=schema)
    op.drop_index("ix_valuation_case_user_updated", table_name="valuation_case", schema=schema)
    op.drop_table("valuation_case", schema=schema)
