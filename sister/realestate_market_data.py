"""Private, read-only market references for valuation and cadastral document pages.

OpenData keeps the provider answers in JSON landing tables and exposes the flattened, typed data in
``opendata.realestate_sqm_value`` and ``opendata.realestate_transaction*``. This module reads only those typed tables;
it never calls a provider, writes to OpenData, or adds evidence to a saved case or report.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import OrderedDict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger("sister")

_CACHE_SECONDS = 300.0
_RETRY_SECONDS = 30.0
_MAX_MUNICIPALITIES = 50
_QUOTES_PER_MUNICIPALITY = 10
_SALES_PER_MUNICIPALITY = 10
_COMPARABLES_PER_ASSET = 10  # sales listed per unit
_COMPARABLES_STATS_POOL = 100  # sales behind the median and the range: more than the ones listed
_MIN_ROBUST_SAMPLE = 3  # below this a quartile range is not shown
_MAX_COMPARABLE_ASSETS = 100
_COMUNE_WIDE = "tutto il comune"
_cache: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
_retry_at = 0.0
_BELFIORE_CODE = re.compile(r"^[A-Z][0-9]{3}$")


def _opendata_dsn() -> str | None:
    """Use the configured OpenData DSN; allow localhost fallback only in development."""
    from .environment import CURRENT_ENVIRONMENT

    dsn = os.getenv("OPENDATA_DATABASE_DSN", "").strip()
    if not dsn and CURRENT_ENVIRONMENT == "development":
        dsn = os.getenv("OPENDATA_DATABASE_DSN_LOCALHOST", "").strip()
    if not dsn:
        return None
    parts = urlsplit(dsn)
    if parts.scheme not in {"postgres", "postgresql", "postgresql+asyncpg", "postgresql+psycopg"}:
        return None
    # asyncpg accepts PostgreSQL URLs but not SQLAlchemy's ``+driver`` scheme suffix.
    return urlunsplit(("postgresql", parts.netloc, parts.path, parts.query, parts.fragment))


_QUOTES_SQL = """
WITH ranked AS (
    SELECT upper(btrim(m.cadastral_code)) AS cadastral_code,
           coalesce(nullif(btrim(m.italian_name), ''), m.official_name) AS municipality,
           z.name AS zone_name,
           z.code AS zone_code,
           pt.name AS property_type,
           sv.id AS source_id,
           sv.quote_min,
           sv.quote_med,
           sv.quote_max,
           sv.quote_year,
           sv.quote_semester,
           row_number() OVER (
               PARTITION BY upper(btrim(m.cadastral_code))
               ORDER BY sv.quote_year DESC NULLS LAST, sv.quote_semester DESC NULLS LAST, sv.id
           ) AS position
    FROM opendata.realestate_sqm_value AS sv
    JOIN opendata.realestate_omi_zone AS z ON z.id = sv.zone_id
    JOIN opendata._municipalities AS m ON m.id = z.municipality_id
    JOIN opendata.realestate_property_type AS pt ON pt.id = sv.property_type_id
    WHERE upper(btrim(m.cadastral_code)) = ANY($1::text[])
      AND sv.contract_code = 'sale'
)
SELECT cadastral_code, municipality, zone_name, zone_code, property_type, source_id,
       quote_min, quote_med, quote_max, quote_year, quote_semester
FROM ranked
WHERE position <= $2
ORDER BY cadastral_code, quote_year DESC NULLS LAST, quote_semester DESC NULLS LAST, source_id
"""


_SALES_SQL = """
WITH eligible AS (
    SELECT DISTINCT ON (upper(btrim(m.cadastral_code)), t.keycode)
           upper(btrim(m.cadastral_code)) AS cadastral_code,
           coalesce(nullif(btrim(m.italian_name), ''), m.official_name) AS municipality,
           t.keycode,
           t.sale_date,
           t.price,
           st.name AS sale_type,
           z.name AS zone_name,
           z.code AS zone_code,
           t.total_properties
    FROM opendata.realestate_rmv_result AS rr
    JOIN opendata.realestate_transaction AS t ON t.keycode = rr.keycode
    JOIN opendata.realestate_omi_zone AS z ON z.id = t.zone_id
    JOIN opendata._municipalities AS m ON m.id = z.municipality_id
    JOIN opendata.realestate_sale_type AS st ON st.id = t.sale_type_id
    WHERE upper(btrim(m.cadastral_code)) = ANY($1::text[])
    ORDER BY upper(btrim(m.cadastral_code)), t.keycode, t.sale_date DESC
), ranked AS (
    SELECT eligible.*,
           row_number() OVER (PARTITION BY cadastral_code ORDER BY sale_date DESC, keycode) AS position
    FROM eligible
)
SELECT ranked.cadastral_code, ranked.municipality, ranked.keycode, ranked.sale_date, ranked.price,
       ranked.sale_type, ranked.zone_name, ranked.zone_code, ranked.total_properties,
       tp.seq, tp.category_code, tp.market_sector_code, ms.description AS market_sector,
       tp.sqm, tp.effective_sqm
FROM ranked
JOIN opendata.realestate_transaction_property AS tp ON tp.keycode = ranked.keycode
LEFT JOIN opendata.realestate_market_sector AS ms ON ms.code = tp.market_sector_code
WHERE ranked.position <= $2
ORDER BY ranked.cadastral_code, ranked.sale_date DESC, ranked.keycode, tp.seq
"""


_COMPARABLES_SQL = """
WITH targets AS (
    SELECT *
    FROM unnest(
        $1::text[], $2::text[], $3::text[], $4::text[],
        $5::double precision[], $6::double precision[]
    ) AS target(asset_key, cadastral_code, category_code, zone_code, latitude, longitude)
), candidates AS (
    SELECT target.asset_key,
           t.keycode,
           t.sale_date,
           t.price,
           st.name AS sale_type,
           z.name AS zone_name,
           z.code AS zone_code,
           tp.category_code,
           tp.market_sector_code,
           ms.description AS market_sector,
           tp.sqm,
           tp.effective_sqm,
           (t.price / NULLIF(tp.effective_sqm, 0)) AS unit_price,
           (target.zone_code IS NOT NULL AND z.code = target.zone_code) AS same_zone,
           CASE WHEN target.latitude IS NOT NULL AND target.longitude IS NOT NULL THEN
               6371.0 * 2 * asin(sqrt(LEAST(1.0,
                   power(sin(radians(t.latitude - target.latitude) / 2), 2)
                   + cos(radians(target.latitude)) * cos(radians(t.latitude))
                     * power(sin(radians(t.longitude - target.longitude) / 2), 2)
               )))
           END AS distance_km
    FROM targets AS target
    JOIN opendata._municipalities AS m
      ON upper(btrim(m.cadastral_code)) = target.cadastral_code
    JOIN opendata.realestate_omi_zone AS z ON z.municipality_id = m.id
    JOIN opendata.realestate_transaction AS t ON t.zone_id = z.id
    JOIN opendata.realestate_sale_type AS st ON st.id = t.sale_type_id
    JOIN opendata.realestate_transaction_property AS tp ON tp.keycode = t.keycode
    LEFT JOIN opendata.realestate_market_sector AS ms ON ms.code = tp.market_sector_code
    WHERE t.sale_date >= CURRENT_DATE - INTERVAL '5 years'
      AND t.price > 0
      AND t.total_properties = 1
      AND tp.effective_sqm > 0
      AND (
          CASE
              WHEN length(regexp_replace(upper(coalesce(tp.category_code, '')), '[^A-Z0-9]', '', 'g')) = 2
              THEN left(regexp_replace(upper(coalesce(tp.category_code, '')), '[^A-Z0-9]', '', 'g'), 1)
                   || '0' || right(regexp_replace(upper(coalesce(tp.category_code, '')), '[^A-Z0-9]', '', 'g'), 1)
              ELSE regexp_replace(upper(coalesce(tp.category_code, '')), '[^A-Z0-9]', '', 'g')
          END
      ) = target.category_code
      AND (
          SELECT count(*)
          FROM opendata.realestate_transaction_property AS all_tp
          WHERE all_tp.keycode = t.keycode
      ) = 1
      AND (
          (
              target.latitude IS NOT NULL AND target.longitude IS NOT NULL
              AND 6371.0 * 2 * asin(sqrt(LEAST(1.0,
                  power(sin(radians(t.latitude - target.latitude) / 2), 2)
                  + cos(radians(target.latitude)) * cos(radians(t.latitude))
                    * power(sin(radians(t.longitude - target.longitude) / 2), 2)
              ))) <= 3.0
          )
          OR (
              (target.latitude IS NULL OR target.longitude IS NULL)
              AND target.zone_code IS NOT NULL
              AND z.code = target.zone_code
          )
          -- no position and no zone: the whole comune (the sales then mix zones; the page says so)
          OR (
              (target.latitude IS NULL OR target.longitude IS NULL)
              AND target.zone_code IS NULL
          )
      )
), ranked AS (
    SELECT candidates.*,
           count(*) OVER (PARTITION BY asset_key) AS matches_found,
           row_number() OVER (
               PARTITION BY asset_key
               ORDER BY same_zone DESC, distance_km ASC NULLS LAST, sale_date DESC, keycode
           ) AS position
    FROM candidates
), displayed AS (
    SELECT * FROM ranked WHERE position <= $7
), stats AS (
    -- the median and the range use a larger pool than the sales listed on the page
    SELECT asset_key,
           count(*) AS sample_size,
           percentile_cont(0.25) WITHIN GROUP (ORDER BY unit_price)::numeric AS price_q25,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY unit_price)::numeric AS price_median,
           percentile_cont(0.75) WITHIN GROUP (ORDER BY unit_price)::numeric AS price_q75,
           min(unit_price)::numeric AS price_min,
           max(unit_price)::numeric AS price_max
    FROM ranked
    WHERE position <= $8
    GROUP BY asset_key
)
SELECT displayed.*, stats.sample_size, stats.price_q25, stats.price_median, stats.price_q75,
       stats.price_min, stats.price_max
FROM displayed
JOIN stats USING (asset_key)
ORDER BY displayed.asset_key, displayed.position
"""


# Sale quotations (OpenData ``realestate_sqm_value``) of one property type, by municipality; the zone is applied in
# Python so that a unit whose zone has no quotation can still fall back to the whole comune.
_VALUATION_QUOTES_SQL = """
WITH targets AS (
    SELECT *
    FROM unnest($1::text[], $2::text[], $3::text[], $4::int[])
        AS target(asset_key, cadastral_code, property_type, priority)
)
SELECT target.asset_key, target.priority,
       pt.name AS property_type,
       z.name AS zone_name,
       z.code AS zone_code,
       sv.id AS source_id,
       sv.quote_min, sv.quote_med, sv.quote_max,
       sv.quote_year, sv.quote_semester
FROM targets AS target
JOIN opendata._municipalities AS m ON upper(btrim(m.cadastral_code)) = target.cadastral_code
JOIN opendata.realestate_omi_zone AS z ON z.municipality_id = m.id
JOIN opendata.realestate_sqm_value AS sv ON sv.zone_id = z.id AND sv.contract_code = 'sale'
JOIN opendata.realestate_property_type AS pt ON pt.id = sv.property_type_id
WHERE lower(btrim(pt.name)) = target.property_type
  AND sv.quote_min IS NOT NULL
  AND sv.quote_max IS NOT NULL
ORDER BY target.asset_key, target.priority, sv.quote_year DESC NULLS LAST, sv.quote_semester DESC NULLS LAST, sv.id
"""


def _case_municipalities(assets: Iterable[dict[str, Any]]) -> OrderedDict[str, str]:
    municipalities: OrderedDict[str, str] = OrderedDict()
    for asset in assets:
        identity = asset.get("identity") if isinstance(asset.get("identity"), dict) else {}
        code = str(identity.get("municipality_code") or "").strip().upper()
        if not _BELFIORE_CODE.fullmatch(code):
            continue
        name = " ".join(str(identity.get("municipality") or "Comune").split())
        municipalities.setdefault(code, name)
    return municipalities


def _quote_property_types(normalized_category: str) -> list[str]:
    """OpenData ``realestate_property_type`` names (casefolded, best first) whose quotations stand for a category.

    Reuses the category → OMI typology table of the OMI estimate, so both estimates read the same typology.
    """
    from .omi_quotes import OMI_TYPOLOGY_BY_CATEGORY, OMI_TYPOLOGY_LABELS

    names = []
    for code in OMI_TYPOLOGY_BY_CATEGORY.get(normalized_category, ()):
        label = OMI_TYPOLOGY_LABELS.get(code)
        if label and label.casefold() not in names:
            names.append(label.casefold())
    return names


def _comparable_targets(assets: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Building targets of an exact category, with the cadastral area when the visura gives one.

    A unit without a zone or a position is kept: its sales and quotations are then read for the whole comune.
    """
    from .cadastral_values import normalize_category

    targets = []
    seen: set[str] = set()
    for index, asset in enumerate(assets):
        identity = asset.get("identity") if isinstance(asset.get("identity"), dict) else {}
        municipality_code = str(identity.get("municipality_code") or "").strip().upper()
        if not _BELFIORE_CODE.fullmatch(municipality_code):
            continue
        normalized_category = normalize_category(asset.get("category_code") or asset.get("category"))
        if not normalized_category:
            continue
        category_code = f"{normalized_category[0]}{int(normalized_category[1:]):02d}"
        zone_code = str(asset.get("zone_code") or "").strip().upper() or None
        latitude = _coordinate(asset.get("latitude"), -90, 90)
        longitude = _coordinate(asset.get("longitude"), -180, 180)
        if latitude is None or longitude is None:
            latitude = longitude = None
        asset_key = str(identity.get("asset_key") or asset.get("asset_key") or f"target-{index}")
        if asset_key in seen:
            continue
        seen.add(asset_key)
        area = _decimal(asset.get("area_sqm"))
        if area is not None and area <= 0:
            area = None
        identity_parts = [
            ("Foglio", identity.get("sheet")),
            ("Particella", identity.get("parcel")),
            ("Subalterno", identity.get("subunit")),
        ]
        label = " · ".join(f"{name} {value}" for name, value in identity_parts if value not in (None, ""))
        targets.append(
            {
                "asset_key": asset_key,
                "municipality_code": municipality_code,
                "municipality": " ".join(str(identity.get("municipality") or "Comune").split()),
                "category_code": category_code,
                "category_label": str(asset.get("category_label") or normalized_category),
                "zone_code": zone_code,
                "latitude": latitude,
                "longitude": longitude,
                "area_sqm": area,
                "area_label": _format_number_it(area) if area is not None else None,
                "label": label or "Unità catastale",
                "location_method": (
                    "raggio indicativo di 3 km"
                    if latitude is not None
                    else "stessa zona OMI" if zone_code else _COMUNE_WIDE
                ),
                "property_types": _quote_property_types(normalized_category),
                "comune_wide": latitude is None and not zone_code,
            }
        )
    return targets


def _coordinate(value: Any, minimum: float, maximum: float) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if minimum <= number <= maximum else None


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _format_number_it(value: Decimal | Any, *, decimals: int = 2) -> str:
    number = _decimal(value)
    if number is None:
        return ""
    rendered = f"{number:,.{decimals}f}"
    whole, _, fraction = rendered.partition(".")
    whole = whole.replace(",", ".")
    fraction = fraction.rstrip("0")
    return f"{whole},{fraction}" if fraction else whole


def _format_currency_it(value: Decimal | None) -> str | None:
    if value is None:
        return None
    rounded = value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"€ {_format_number_it(rounded, decimals=0)}"


def _row_decimal(row: Any, key: str) -> Decimal | None:
    return _decimal(row[key]) if row[key] is not None else None


def _median(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _period_label(year: Any, semester: Any) -> str | None:
    return f"{year} · {semester}° semestre" if year and semester else None


def _times(area: Decimal | None, unit_price: Decimal | None) -> Decimal | None:
    return area * unit_price if area is not None and unit_price is not None else None


def _quote_valuation(rows: list[Any], *, zone_code: str | None, area: Decimal | None) -> dict[str, Any] | None:
    """Value range of a unit from the OpenData sale quotations of its property type (€/m² min · median · max).

    Of the candidate property types the first one that has quotations is used, then only its newest period. With a known
    zone the quotations of that zone are used, otherwise (or when the zone has none) those of every zone of the comune:
    the range then runs from the lowest minimum to the highest maximum, so it widens instead of guessing a zone.
    """
    usable = [
        row for row in rows if _row_decimal(row, "quote_min") is not None and _row_decimal(row, "quote_max") is not None
    ]
    if not usable:
        return None
    best_priority = min(int(row["priority"]) for row in usable)
    usable = [row for row in usable if int(row["priority"]) == best_priority]

    def period_key(row: Any) -> int:
        return int(row["quote_year"] or 0) * 10 + int(row["quote_semester"] or 0)

    newest = max(period_key(row) for row in usable)
    usable = [row for row in usable if period_key(row) == newest]
    scope = "comune"
    if zone_code:
        in_zone = [row for row in usable if str(row["zone_code"] or "").strip().upper() == zone_code]
        if in_zone:
            usable, scope = in_zone, "zona"

    low = min(_row_decimal(row, "quote_min") for row in usable)
    high = max(_row_decimal(row, "quote_max") for row in usable)
    middles = [
        (
            _row_decimal(row, "quote_med")
            if _row_decimal(row, "quote_med") is not None
            else (_row_decimal(row, "quote_min") + _row_decimal(row, "quote_max")) / 2
        )
        for row in usable
    ]
    middle = _median(middles)
    zones = []
    for row in usable:
        zone = {"code": row["zone_code"], "name": row["zone_name"]}
        if zone not in zones:
            zones.append(zone)
    amounts = (_times(area, low), _times(area, middle), _times(area, high))
    return {
        "property_type": usable[0]["property_type"],
        "scope": scope,
        "zones": zones,
        "period": _period_label(usable[0]["quote_year"], usable[0]["quote_semester"]),
        "source_ids": [row["source_id"] for row in usable],
        "min_label": _format_number_it(low),
        "median_label": _format_number_it(middle),
        "max_label": _format_number_it(high),
        "value_min": _format_currency_it(amounts[0]),
        "value": _format_currency_it(amounts[1]),
        "value_max": _format_currency_it(amounts[2]),
        "amounts": amounts,
    }


def _primary_valuation(target: dict[str, Any]) -> dict[str, Any] | None:
    """The figure shown first for a unit: value with its min and max, and the method it comes from.

    Sales whose place matches the unit (radius or zone) lead when there are enough of them. A comune-wide search mixes
    zones (a central ring and a rural zone can differ several times over), so the zone-scoped quotation range leads then.
    """
    quote = target.get("quote_valuation")
    sales_located = (
        target["sample_size"] >= _MIN_ROBUST_SAMPLE and not target["comune_wide"] and target["estimate_value"]
    )
    if sales_located:
        method = "transactions"
    elif quote and quote["amounts"][1] is not None:
        method = "quotes"
    elif target["estimate_value"]:
        method = "transactions"
    else:
        return None
    if method == "quotes":
        return {
            "method": "quotes",
            "method_label": "quotazioni di vendita OpenData",
            "value": quote["value"],
            "value_min": quote["value_min"],
            "value_max": quote["value_max"],
            "unit_range": f"€ {quote['min_label']} – {quote['max_label']}/m²",
        }
    return {
        "method": "transactions",
        "method_label": "compravendite OpenData" + (" (tutto il comune)" if target["comune_wide"] else ""),
        "value": target["estimate_value"],
        "value_min": target["estimate_min"],
        "value_max": target["estimate_max"],
        "unit_range": (
            f"€ {target['price_q25']} – {target['price_q75']}/m²"
            if target["estimate_min"] and target["price_q25"]
            else None
        ),
    }


def _empty_result(status: str, message: str, *, municipalities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "message": message,
        "municipalities": municipalities or [],
        "comparables": [],
        "comparables_limited": False,
        "coverage_limited": False,
    }


async def _fetch_comparables(connection: Any, targets: list[dict[str, Any]]) -> list[Any]:
    if not targets:
        return []
    return await connection.fetch(
        _COMPARABLES_SQL,
        [target["asset_key"] for target in targets],
        [target["municipality_code"] for target in targets],
        [target["category_code"] for target in targets],
        [target["zone_code"] for target in targets],
        [target["latitude"] for target in targets],
        [target["longitude"] for target in targets],
        _COMPARABLES_PER_ASSET,
        _COMPARABLES_STATS_POOL,
    )


async def valuation_market_evidence(
    assets: Iterable[dict[str, Any]],
    *,
    comparable_assets: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Load bounded, transient quotes, RMV sales, and optional subject-specific comparables."""
    global _retry_at

    comparable_targets = _comparable_targets(comparable_assets)
    comparables_limited = len(comparable_targets) > _MAX_COMPARABLE_ASSETS
    comparable_targets = comparable_targets[:_MAX_COMPARABLE_ASSETS]
    municipalities = _case_municipalities(assets)
    for target in comparable_targets:
        municipalities.setdefault(target["municipality_code"], target["municipality"])
    if not municipalities:
        return _empty_result("no_municipality", "Il fascicolo non contiene codici catastali comunali utilizzabili.")

    coverage_limited = len(municipalities) > _MAX_MUNICIPALITIES
    municipalities = OrderedDict(list(municipalities.items())[:_MAX_MUNICIPALITIES])
    codes = list(municipalities)
    comparable_key = tuple(
        sorted(
            "|".join(
                str(target.get(key) if target.get(key) is not None else "")
                for key in (
                    "asset_key",
                    "municipality_code",
                    "category_code",
                    "zone_code",
                    "latitude",
                    "longitude",
                    "area_sqm",
                )
            )
            for target in comparable_targets
        )
    )
    cache_key = tuple(sorted(codes)) + ("comparables", f"limited={comparables_limited}") + comparable_key
    cached = _cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _CACHE_SECONDS:
        result = dict(cached[1])
        result["coverage_limited"] = coverage_limited
        return result

    dsn = _opendata_dsn()
    if not dsn:
        return _empty_result("unconfigured", "Fonte OpenData non configurata in questo ambiente.")
    if time.monotonic() < _retry_at:
        return _empty_result("unavailable", "Riferimenti di mercato temporaneamente non disponibili.")

    try:
        import asyncpg

        connection = await asyncio.wait_for(
            asyncpg.connect(
                dsn,
                timeout=3,
                command_timeout=6,
                server_settings={
                    "application_name": "sister_valuation_market_read",
                    "default_transaction_read_only": "on",
                    "statement_timeout": "6000",
                },
            ),
            timeout=4,
        )
        try:
            async with connection.transaction(readonly=True):
                quote_rows = await connection.fetch(_QUOTES_SQL, codes, _QUOTES_PER_MUNICIPALITY)
                sale_rows = await connection.fetch(_SALES_SQL, codes, _SALES_PER_MUNICIPALITY)
                comparable_rows = await _fetch_comparables(connection, comparable_targets)
                # A zone or radius without a single usable sale widens to the whole comune instead of ending empty.
                found = {row["asset_key"] for row in comparable_rows}
                widened = [
                    {**target, "zone_code": None, "latitude": None, "longitude": None}
                    for target in comparable_targets
                    if target["asset_key"] not in found and not target["comune_wide"]
                ]
                comparable_rows = [*comparable_rows, *await _fetch_comparables(connection, widened)]
                widened_keys = {row["asset_key"] for row in comparable_rows} & {t["asset_key"] for t in widened}
                quote_pairs = [
                    (target["asset_key"], target["municipality_code"], name, priority)
                    for target in comparable_targets
                    for priority, name in enumerate(target["property_types"])
                ]
                valuation_quote_rows = []
                if quote_pairs:
                    valuation_quote_rows = await connection.fetch(
                        _VALUATION_QUOTES_SQL,
                        [pair[0] for pair in quote_pairs],
                        [pair[1] for pair in quote_pairs],
                        [pair[2] for pair in quote_pairs],
                        [pair[3] for pair in quote_pairs],
                    )
        finally:
            await connection.close()
    except Exception as exc:  # noqa: BLE001 - market data must never break the private case page
        _retry_at = time.monotonic() + _RETRY_SECONDS
        logger.warning("OpenData valuation market lookup failed: %s", type(exc).__name__)
        return _empty_result("unavailable", "Riferimenti di mercato temporaneamente non disponibili.")

    result_by_code: dict[str, dict[str, Any]] = {
        code: {"code": code, "name": name, "quotes": [], "sales": []} for code, name in municipalities.items()
    }
    for row in quote_rows:
        municipality = result_by_code.get(row["cadastral_code"])
        if municipality is None:
            continue
        year, semester = row["quote_year"], row["quote_semester"]
        municipality["quotes"].append(
            {
                "source_id": row["source_id"],
                "zone_name": row["zone_name"],
                "zone_code": row["zone_code"],
                "property_type": row["property_type"],
                "quote_min": str(row["quote_min"]),
                "quote_med": str(row["quote_med"]),
                "quote_max": str(row["quote_max"]),
                "period": f"{year} · {semester}° semestre" if year and semester else None,
            }
        )

    for row in sale_rows:
        municipality = result_by_code.get(row["cadastral_code"])
        if municipality is None:
            continue
        sale = next((item for item in municipality["sales"] if item["keycode"] == row["keycode"]), None)
        if sale is None:
            sale = {
                "keycode": row["keycode"],
                "sale_date": row["sale_date"],
                "price": str(row["price"]),
                "sale_type": row["sale_type"],
                "zone_name": row["zone_name"],
                "zone_code": row["zone_code"],
                "total_properties": row["total_properties"],
                "properties": [],
            }
            municipality["sales"].append(sale)
        sale["properties"].append(
            {
                "category_code": row["category_code"],
                "market_sector": row["market_sector"] or row["market_sector_code"],
                "sqm": str(row["sqm"]),
                "effective_sqm": str(row["effective_sqm"]),
            }
        )

    comparable_by_key = {
        target["asset_key"]: {
            **target,
            "matches_found": 0,
            "sample_size": 0,
            "price_median": None,
            "price_q25": None,
            "price_q75": None,
            "price_min": None,
            "price_max": None,
            "estimate_value": None,
            "estimate_min": None,
            "estimate_max": None,
            "estimate_sample_min": None,
            "estimate_sample_max": None,
            "quote_valuation": None,
            "quote_valuation_message": "",
            "primary_valuation": None,
            "sales": [],
        }
        for target in comparable_targets
    }
    for key in widened_keys:
        target = comparable_by_key.get(key)
        if target is not None:
            target["comune_wide"] = True
            target["location_method"] = f"{_COMUNE_WIDE}: nessun atto nel raggio o nella zona"
    for row in comparable_rows:
        target = comparable_by_key.get(row["asset_key"])
        if target is None:
            continue
        target["matches_found"] = int(row["matches_found"])
        target["sample_size"] = int(row["sample_size"])
        median = _row_decimal(row, "price_median")
        q25 = _row_decimal(row, "price_q25")
        q75 = _row_decimal(row, "price_q75")
        lowest = _row_decimal(row, "price_min")
        highest = _row_decimal(row, "price_max")
        target["price_median"] = _format_number_it(median) if median is not None else None
        target["price_q25"] = _format_number_it(q25) if q25 is not None else None
        target["price_q75"] = _format_number_it(q75) if q75 is not None else None
        target["price_min"] = _format_number_it(lowest) if lowest is not None else None
        target["price_max"] = _format_number_it(highest) if highest is not None else None
        area = target["area_sqm"]
        if area is not None and median is not None:
            target["estimate_value"] = _format_currency_it(area * median)
            target["estimate_sample_min"] = _format_currency_it(_times(area, lowest))
            target["estimate_sample_max"] = _format_currency_it(_times(area, highest))
            if target["sample_size"] >= _MIN_ROBUST_SAMPLE:
                target["estimate_min"] = _format_currency_it(area * q25) if q25 is not None else None
                target["estimate_max"] = _format_currency_it(area * q75) if q75 is not None else None
        distance = _row_decimal(row, "distance_km")
        sale_price = _row_decimal(row, "price")
        effective_sqm = _row_decimal(row, "effective_sqm")
        unit_price = _row_decimal(row, "unit_price")
        target["sales"].append(
            {
                "keycode": row["keycode"],
                "sale_date": row["sale_date"],
                "sale_type": row["sale_type"],
                "zone_name": row["zone_name"],
                "zone_code": row["zone_code"],
                "category_code": row["category_code"],
                "market_sector": row["market_sector"] or row["market_sector_code"],
                "sqm": _format_number_it(_row_decimal(row, "sqm")) or None,
                "effective_sqm": _format_number_it(effective_sqm) if effective_sqm is not None else None,
                "price": _format_currency_it(sale_price),
                "unit_price": _format_number_it(unit_price) if unit_price is not None else None,
                "distance_km": _format_number_it(distance, decimals=1) if distance is not None else None,
                "same_zone": bool(row["same_zone"]),
            }
        )

    quote_rows_by_key: dict[str, list[Any]] = {}
    for row in valuation_quote_rows:
        quote_rows_by_key.setdefault(row["asset_key"], []).append(row)

    for target in comparable_by_key.values():
        target["sample_label"] = (
            "Campione limitato" if target["sample_size"] < _MIN_ROBUST_SAMPLE else "Campione di comparabili"
        )
        target["median_unit_price_label"] = (
            f"€ {target['price_median']}/m²" if target["price_median"] is not None else None
        )
        target["quote_valuation"] = _quote_valuation(
            quote_rows_by_key.get(target["asset_key"], []), zone_code=target["zone_code"], area=target["area_sqm"]
        )
        if target["quote_valuation"] is None:
            target["quote_valuation_message"] = (
                f"Nessuna quotazione di vendita OpenData per «{', '.join(target['property_types']).capitalize()}» "
                f"a {target['municipality']}."
                if target["property_types"]
                else f"La categoria {target['category_code']} non ha una tipologia di quotazione OpenData corrispondente."
            )
        target["primary_valuation"] = _primary_valuation(target)

    result = {
        "status": "ok",
        "message": "",
        "municipalities": list(result_by_code.values()),
        "comparables": list(comparable_by_key.values()),
        "comparables_limited": comparables_limited,
        "coverage_limited": coverage_limited,
    }
    if len(_cache) >= 512:
        _cache.pop(next(iter(_cache)))
    _cache[cache_key] = (time.monotonic(), result)
    _retry_at = 0.0
    return result
