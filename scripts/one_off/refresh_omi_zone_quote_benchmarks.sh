#!/usr/bin/env bash
set -euo pipefail

readonly omi_database="omi"
readonly minimum_free_bytes=$((20 * 1024 * 1024 * 1024))
readonly sql="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/omi_zone_quote_benchmarks.sql"
readonly pgpass_file="${PGPASSFILE:-$HOME/.pgpass}"

if [[ ! -r "$pgpass_file" ]]; then
    echo "Refusing to run: the PostgreSQL password file is not readable." >&2
    exit 1
fi

if ! pg_isready -q -h 127.0.0.1 -p 5432 -d "$omi_database"; then
    echo "Refusing to run: PostgreSQL is not accepting connections for database $omi_database." >&2
    exit 1
fi

if [[ "$(psql -X -q -w -h 127.0.0.1 -U postgres -d "$omi_database" -Atc 'SELECT current_database()')" != "$omi_database" ]]; then
    echo "Refusing to run: PostgreSQL did not connect to database $omi_database." >&2
    exit 1
fi

omi_data_dir="$(psql -X -q -w -h 127.0.0.1 -U postgres -d "$omi_database" -Atc 'SHOW data_directory')"
available_bytes="$(df -B1 --output=avail "$omi_data_dir" | tail -n 1 | tr -d '[:space:]')"
if (( available_bytes < minimum_free_bytes )); then
    printf 'Refusing to run: PostgreSQL data volume has %s bytes free; at least %s bytes are required.\n' \
        "$available_bytes" "$minimum_free_bytes" >&2
    exit 1
fi

exec psql -X -w -h 127.0.0.1 -U postgres -d "$omi_database" -f "$sql"
