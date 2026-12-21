"""Normalize Ocular ``elenco_sintetico`` mortgage inspection payloads."""

import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261216_mortgage_summary"
down_revision: Union[str, None] = "20261215_valuation_case_workflow"
branch_labels: Union[str, Sequence[str], None] = None
depends_on = None


def _schema() -> str:
    return op.get_context().opts.get("sister_schema") or os.getenv("DATABASE_SCHEMA", "sister")


def upgrade() -> None:
    schema = _schema()
    op.create_table(
        "mortgage_inspection_summary",
        sa.Column("extraction_id", sa.BigInteger(), nullable=False),
        sa.Column("office_code", sa.String(), nullable=True),
        sa.Column("office_description", sa.String(), nullable=True),
        sa.Column("requested_at", sa.Date(), nullable=True),
        sa.Column("executed_at", sa.Date(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("list_identifier", sa.String(), nullable=True),
        sa.Column("repertory_volume_info", sa.String(), nullable=True),
        sa.Column("motivation", sa.String(), nullable=True),
        sa.Column("request_subject_id", sa.BigInteger(), nullable=True),
        sa.Column("request_subject_fiscal_code", sa.String(), nullable=True),
        sa.Column("request_subject_surname", sa.String(), nullable=True),
        sa.Column("request_subject_name", sa.String(), nullable=True),
        sa.Column("request_subject_birth_date", sa.Date(), nullable=True),
        sa.Column("request_subject_comune", sa.String(), nullable=True),
        sa.Column("request_subject_province", sa.String(), nullable=True),
        sa.Column("request_subject_sex", sa.String(), nullable=True),
        sa.Column("request_subject_omocodici", sa.String(), nullable=True),
        sa.Column("restriction_date_from", sa.Date(), nullable=True),
        sa.Column("restriction_date_to", sa.Date(), nullable=True),
        sa.Column("restriction_transcriptions", sa.String(), nullable=True),
        sa.Column("restriction_registrations", sa.String(), nullable=True),
        sa.Column("restriction_annotations", sa.String(), nullable=True),
        sa.Column("exclude_cancelled_mortgages", sa.String(), nullable=True),
        sa.Column("exclude_unrenewed_transcriptions", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["extraction_id"],
            [f"{schema}.document_extraction.id"],
            name="fk_mortgage_inspection_summary_extraction",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["request_subject_id"],
            [f"{schema}.subject.id"],
            name="fk_mortgage_inspection_summary_request_subject",
        ),
        sa.PrimaryKeyConstraint("extraction_id", name="pk_mortgage_inspection_summary"),
        schema=schema,
    )

    op.create_table(
        "mortgage_inspection_summary_subject",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("extraction_id", sa.BigInteger(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("subject_id", sa.BigInteger(), nullable=True),
        sa.Column("fiscal_code", sa.String(), nullable=True),
        sa.Column("surname", sa.String(), nullable=True),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("birth_date", sa.Date(), nullable=True),
        sa.Column("comune", sa.String(), nullable=True),
        sa.Column("province", sa.String(), nullable=True),
        sa.Column("sex", sa.String(), nullable=True),
        sa.Column("national_comune_code", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["extraction_id"],
            [f"{schema}.mortgage_inspection_summary.extraction_id"],
            name="fk_mortgage_inspection_summary_subject_extraction",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["subject_id"],
            [f"{schema}.subject.id"],
            name="fk_mortgage_inspection_summary_subject_subject",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_mortgage_inspection_summary_subject"),
        sa.UniqueConstraint("extraction_id", "ordinal", name="uq_mortgage_inspection_summary_subject_ordinal"),
        schema=schema,
    )
    op.create_index(
        "ix_mortgage_inspection_summary_subject_subject",
        "mortgage_inspection_summary_subject",
        ["subject_id"],
        schema=schema,
    )

    op.create_table(
        "mortgage_inspection_summary_update_period",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("extraction_id", sa.BigInteger(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=True),
        sa.Column("date_to", sa.Date(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("additional_information", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["extraction_id"],
            [f"{schema}.mortgage_inspection_summary.extraction_id"],
            name="fk_mortgage_inspection_summary_period_extraction",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_mortgage_inspection_summary_update_period"),
        sa.UniqueConstraint("extraction_id", "ordinal", name="uq_mortgage_inspection_summary_period_ordinal"),
        schema=schema,
    )

    op.create_table(
        "mortgage_inspection_summary_formality",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("extraction_id", sa.BigInteger(), nullable=False),
        sa.Column("category_ordinal", sa.Integer(), nullable=False),
        sa.Column("category_description", sa.String(), nullable=True),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("formality_date", sa.Date(), nullable=True),
        sa.Column("title_date", sa.Date(), nullable=True),
        sa.Column("act_code", sa.String(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("public_official", sa.String(), nullable=True),
        sa.Column("public_official_type", sa.String(), nullable=True),
        sa.Column("public_official_qualification", sa.String(), nullable=True),
        sa.Column("qualification", sa.String(), nullable=True),
        sa.Column("repertory", sa.String(), nullable=True),
        sa.Column("cancellation_flag", sa.String(), nullable=True),
        sa.Column("related_documents_flag", sa.String(), nullable=True),
        sa.Column("registro_generale", sa.String(), nullable=True),
        sa.Column("registro_particolare", sa.String(), nullable=True),
        sa.Column("registro_particolare_bis", sa.String(), nullable=True),
        sa.Column("provenance", sa.String(), nullable=True),
        sa.Column("act_species", sa.String(), nullable=True),
        sa.Column("note_type", sa.String(), nullable=True),
        sa.Column("reference_year", sa.String(), nullable=True),
        sa.Column("reference_registro_particolare", sa.String(), nullable=True),
        sa.Column("reference_note_type", sa.String(), nullable=True),
        sa.Column("property_comune_code", sa.String(), nullable=True),
        sa.Column("property_location", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["extraction_id"],
            [f"{schema}.mortgage_inspection_summary.extraction_id"],
            name="fk_mortgage_inspection_summary_formality_extraction",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_mortgage_inspection_summary_formality"),
        sa.UniqueConstraint(
            "extraction_id",
            "category_ordinal",
            "ordinal",
            name="uq_mortgage_inspection_summary_formality_ordinal",
        ),
        schema=schema,
    )
    op.create_index(
        "ix_mortgage_inspection_summary_formality_register",
        "mortgage_inspection_summary_formality",
        ["registro_particolare", "registro_generale"],
        schema=schema,
    )

    op.create_table(
        "mortgage_inspection_summary_successive_formality",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("formality_id", sa.BigInteger(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("year", sa.String(), nullable=True),
        sa.Column("act_code", sa.String(), nullable=True),
        sa.Column("formality_date", sa.Date(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("additional_information", sa.String(), nullable=True),
        sa.Column("registro_particolare", sa.String(), nullable=True),
        sa.Column("registro_particolare_bis", sa.String(), nullable=True),
        sa.Column("note_type", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["formality_id"],
            [f"{schema}.mortgage_inspection_summary_formality.id"],
            name="fk_mortgage_inspection_summary_successive_formality",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_mortgage_inspection_summary_successive_formality"),
        sa.UniqueConstraint("formality_id", "ordinal", name="uq_mortgage_inspection_summary_successive_ordinal"),
        schema=schema,
    )


def downgrade() -> None:
    schema = _schema()
    op.drop_table("mortgage_inspection_summary_successive_formality", schema=schema)
    op.drop_index(
        "ix_mortgage_inspection_summary_formality_register",
        table_name="mortgage_inspection_summary_formality",
        schema=schema,
    )
    op.drop_table("mortgage_inspection_summary_formality", schema=schema)
    op.drop_table("mortgage_inspection_summary_update_period", schema=schema)
    op.drop_index(
        "ix_mortgage_inspection_summary_subject_subject",
        table_name="mortgage_inspection_summary_subject",
        schema=schema,
    )
    op.drop_table("mortgage_inspection_summary_subject", schema=schema)
    op.drop_table("mortgage_inspection_summary", schema=schema)
