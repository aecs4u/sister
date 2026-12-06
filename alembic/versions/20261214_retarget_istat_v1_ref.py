"""Retarget the SISTER ISTAT foreign table to the active compatibility view.

Some ISTAT databases still publish the SISTER projection in
``istat_v1_ref.elenco_comuni_r1_compat``. The prior revision targeted the
``stats_export`` schema used by newer deployments, which is absent from this
database. Keep the local foreign-table definition and server mapping; update
only the remote schema option for the known compatibility targets.
"""

import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261214_retarget_istat_v1_ref"
down_revision: Union[str, None] = "20261213_retarget_istat_municipalities"
branch_labels: Union[str, Sequence[str], None] = None
depends_on = None

_TABLE_NAME = "elenco_comuni_r1_compat"
_TARGET_SCHEMA = "istat_v1_ref"
_KNOWN_OLD_SCHEMAS = {"istat_ref_v1", "stats_export"}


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

    # Local tables and views use a local municipality source, not postgres_fdw.
    if relkind != "f":
        return

    remote_relation = (options.get("schema_name"), options.get("table_name"))
    if remote_relation == (_TARGET_SCHEMA, _TABLE_NAME):
        return
    if remote_relation[1] != _TABLE_NAME or remote_relation[0] not in _KNOWN_OLD_SCHEMAS:
        raise RuntimeError(
            "Unexpected ft_municipalities foreign-table target "
            f"{remote_relation!r}; expected a known ISTAT compatibility relation."
        )

    quoted_schema = bind.dialect.identifier_preparer.quote_schema(schema)
    bind.exec_driver_sql(
        f"ALTER FOREIGN TABLE {quoted_schema}.ft_municipalities "
        f"OPTIONS (SET schema_name '{_TARGET_SCHEMA}')"
    )


def downgrade() -> None:
    bind = op.get_bind()
    relkind, options = _foreign_table(bind, _istat_schema())
    if relkind != "f" or (
        options.get("schema_name"), options.get("table_name")
    ) in {
        (schema, _TABLE_NAME) for schema in _KNOWN_OLD_SCHEMAS
    }:
        return
    raise RuntimeError(
        "The prior ISTAT compatibility targets are not available in this database; "
        "restore a prior remote relation before downgrading."
    )
