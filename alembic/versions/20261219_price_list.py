"""Add the price list: the database becomes the single source of truth for prices.

Seeds the AdE pass-through fees, the paid-query prices (OpenAPI equivalent + 22 %) and, when the old environment
settings are still present while the migration runs, the document and subject prices.
"""

import os
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20261219_price_list"
down_revision: Union[str, None] = "20261219_user_scoped_subject_tags"
branch_labels: Union[str, Sequence[str], None] = None
depends_on = None

_Q = Decimal("0.0001")


def _schema() -> str:
    return op.get_context().opts.get("sister_schema") or os.getenv("DATABASE_SCHEMA", "sister")


def _query_rows() -> list[dict]:
    soggetto, immobile = Decimal("1.90"), Decimal("0.99")
    items = [
        ("/visura/soggetto", "Ricerca soggetto (persona fisica)", soggetto, "catasto: visura soggetto"),
        ("/visura/soggetto-immobili", "Immobili di un soggetto", soggetto, "catasto: visura soggetto"),
        ("/visura/persona-giuridica", "Ricerca persona giuridica", soggetto, "catasto: visura soggetto"),
        ("/visura/soggetto-documento", "Visura per soggetto (documento)", soggetto, "catasto: visura soggetto"),
        ("/visura", "Ricerca immobili per particella", immobile, "catasto: visura immobile"),
        ("/visura/intestati", "Intestatari di una particella", immobile, "catasto: visura immobile"),
    ]
    rows = []
    for path, label, base, equivalent in items:
        amount = (base * Decimal("1.22")).quantize(_Q, ROUND_HALF_UP)
        rows.append(
            {
                "code": f"query:{path}",
                "category": "query",
                "label": label,
                "base_eur": base,
                "uplift_pct": Decimal("22"),
                "amount_eur": amount,
                "credits": (amount * 100).quantize(Decimal("1"), ROUND_HALF_UP),
                "source": f"OpenAPI equivalent ({equivalent}) + 22 % (VAT)",
            }
        )
    return rows


def _ade_rows() -> list[dict]:
    items = [
        (
            "ade:inspection_office",
            "Ispezione ipotecaria (ufficio provinciale)",
            "6.40",
            date(2026, 11, 11),
            "accepted office cost pages T 91777 and T 79390; 11/11 receipt",
        ),
        (
            "ade:inspection_national",
            "Ispezione ipotecaria (nazionale)",
            "19.20",
            date(2026, 11, 12),
            "T 79048 national cost page; not accepted",
        ),
        (
            "ade:note",
            "Nota di trascrizione/iscrizione",
            "4.00",
            date(2026, 11, 11),
            "11/11 receipt and 06/11 and 13/11 account-statement rows",
        ),
        ("ade:title", "Titolo", "8.00", date(2026, 11, 11), "11/11 receipt and fee notice"),
    ]
    return [
        {
            "code": code,
            "category": "ade_fee",
            "label": label,
            "amount_eur": Decimal(amount),
            "measured_on": measured,
            "source": source,
        }
        for code, label, amount, measured, source in items
    ]


def _legacy_env_rows() -> list[dict]:
    """Document and subject prices a deployment still has in its environment: carried over once, then never read."""
    rows = []
    for code, env, label in (
        ("document", "DOCUMENT", "Documento archiviato"),
        ("subject:person", "PERSON", "Profilo persona fisica"),
        ("subject:company", "COMPANY", "Profilo società"),
    ):
        cents = os.getenv(f"SISTER_{env}_PRICE_CENTS", "").strip()
        credits = os.getenv(f"SISTER_{env}_CREDITS", "").strip()
        price_id = os.getenv(f"SISTER_{env}_PRICE_ID", "").strip()
        if not (cents.isdigit() or credits or price_id):
            continue
        try:
            credit_value = Decimal(credits) if credits else None
        except Exception:  # noqa: BLE001 - a malformed legacy value is dropped, not carried over
            credit_value = None
        rows.append(
            {
                "code": code,
                "category": "document" if code == "document" else "subject",
                "label": label,
                "amount_eur": (Decimal(int(cents)) / 100) if cents.isdigit() else None,
                "credits": credit_value,
                "stripe_price_id": price_id or None,
                "source": "carried over from the SISTER_*_PRICE_* environment settings",
            }
        )
    return rows


def upgrade() -> None:
    schema = _schema()
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("price", schema=schema):
        op.create_table(
            "price",
            sa.Column("code", sa.String(length=160), nullable=False),
            sa.Column("category", sa.String(length=16), nullable=False),
            sa.Column("label", sa.String(length=200), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("base_eur", sa.Numeric(12, 4), nullable=True),
            sa.Column("uplift_pct", sa.Numeric(6, 2), nullable=True),
            sa.Column("amount_eur", sa.Numeric(12, 4), nullable=True),
            sa.Column("credits", sa.Numeric(12, 2), nullable=True),
            sa.Column("stripe_price_id", sa.String(length=120), nullable=True),
            sa.Column("currency", sa.String(length=3), server_default="EUR", nullable=False),
            sa.Column("measured_on", sa.Date(), nullable=True),
            sa.Column("source", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_by", sa.String(), nullable=True),
            sa.PrimaryKeyConstraint("code", name="pk_price"),
            sa.CheckConstraint("category IN ('document', 'subject', 'query', 'ade_fee')", name="ck_price_category"),
            sa.CheckConstraint("amount_eur IS NULL OR amount_eur >= 0", name="ck_price_amount"),
            sa.CheckConstraint("credits IS NULL OR credits >= 0", name="ck_price_credits"),
            schema=schema,
        )
        op.create_index("ix_price_category", "price", ["category"], schema=schema)
    price = sa.table(
        "price",
        sa.column("code"),
        sa.column("category"),
        sa.column("label"),
        sa.column("base_eur"),
        sa.column("uplift_pct"),
        sa.column("amount_eur"),
        sa.column("credits"),
        sa.column("stripe_price_id"),
        sa.column("measured_on"),
        sa.column("source"),
        sa.column("updated_by"),
        schema=schema,
    )
    columns = ("base_eur", "uplift_pct", "amount_eur", "credits", "stripe_price_id", "measured_on", "source")
    for row in _legacy_env_rows() + _ade_rows() + _query_rows():
        exists = bind.execute(
            sa.text(f"SELECT 1 FROM {schema}.price WHERE code = :code"), {"code": row["code"]}
        ).first()
        if exists:
            continue  # a price an operator already set is never overwritten
        values = {name: row.get(name) for name in columns}
        values.update(code=row["code"], category=row["category"], label=row["label"], updated_by="migration")
        op.execute(price.insert().values(**values))


def downgrade() -> None:
    op.drop_index("ix_price_category", table_name="price", schema=_schema())
    op.drop_table("price", schema=_schema())
