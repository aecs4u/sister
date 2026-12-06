"""Retarget the ISTAT municipality foreign table to its published compatibility view.

The ISTAT database moved its SISTER consumer relation from
``istat_ref_v1.elenco_comuni_r1_compat`` to
``stats_export.elenco_comuni_r1_compat``. Keep the local foreign-table shape
and server mapping; change only the remote schema option when it still points
at the retired schema.
"""

import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261213_retarget_istat_municipalities"
down_revision: Union[str, None] = "20261212_ft_municipalities_view"
branch_labels: Union[str, Sequence[str], None] = None
depends_on = None


def _istat_schema() -> str:
    options = op.get_context().opts
    return options.get("istat_schema") or os.getenv(
        "DATABASE_ISTAT_SCHEMA", os.getenv("DATABASE_SCHEMA", "sister")
    )


def _foreign_table(bind, schema: str) -> tuple[str | None, dict[str, str]]:
    row = bind.execute(
        sa.text(
            "SELECT c.relkind, f.ftoptions FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_foreign_table f ON f.ftrelid = c.oid "
            "WHERE n.nspname = :schema AND c.relname = 'ft_municipalities'"
        ),
        {"schema": schema},
    ).one_or_none()
    if row is None:
        return None, {}
    relkind, raw_options = row
    options = dict(option.split("=", 1) for option in raw_options or () if "=" in option)
    return relkind, options


def upgrade() -> None:
    bind = op.get_bind()
    schema = _istat_schema()
    relkind, options = _foreign_table(bind, schema)

    # Regular tables and views use a local municipality source, not postgres_fdw.
    if relkind != "f":
        return

    remote_relation = (options.get("schema_name"), options.get("table_name"))
    if remote_relation == ("stats_export", "elenco_comuni_r1_compat"):
        return
    if remote_relation != ("istat_ref_v1", "elenco_comuni_r1_compat"):
        raise RuntimeError(
            "Unexpected ft_municipalities foreign-table target "
            f"{remote_relation!r}; expected the retired ISTAT compatibility relation or its stats_export replacement."
        )

    quoted_schema = bind.dialect.identifier_preparer.quote_schema(schema)
    bind.exec_driver_sql(
        f"ALTER FOREIGN TABLE {quoted_schema}.ft_municipalities "
        "OPTIONS (SET schema_name 'stats_export')"
    )


def downgrade() -> None:
    bind = op.get_bind()
    relkind, options = _foreign_table(bind, _istat_schema())
    if relkind != "f" or (options.get("schema_name"), options.get("table_name")) == (
        "istat_ref_v1",
        "elenco_comuni_r1_compat",
    ):
        return
    raise RuntimeError(
        "ISTAT retired istat_ref_v1.elenco_comuni_r1_compat; restore that remote relation before downgrading."
    )
