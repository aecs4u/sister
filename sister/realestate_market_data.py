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
_COMPARABLES_PER_ASSET = 10
_MAX_COMPARABLE_ASSETS = 100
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
    SELECT asset_key,
           count(*) AS sample_size,
           percentile_cont(0.25) WITHIN GROUP (ORDER BY unit_price)::numeric AS price_q25,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY unit_price)::numeric AS price_median,
           percentile_cont(0.75) WITHIN GROUP (ORDER BY unit_price)::numeric AS price_q75
    FROM displayed
    GROUP BY asset_key
)
SELECT displayed.*, stats.sample_size, stats.price_q25, stats.price_median, stats.price_q75
FROM displayed
JOIN stats USING (asset_key)
ORDER BY displayed.asset_key, displayed.position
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


def _comparable_targets(assets: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only exact-category building targets with a real location basis and optional cadastral area."""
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
        if latitude is None and not zone_code:
            continue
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
                "location_method": "raggio indicativo di 3 km" if latitude is not None else "stessa zona OMI",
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


def _empty_result(status: str, message: str, *, municipalities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "message": message,
        "municipalities": municipalities or [],
        "comparables": [],
        "comparables_limited": False,
        "coverage_limited": False,
    }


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
                    "asset_key", "municipality_code", "category_code", "zone_code", "latitude", "longitude", "area_sqm"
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
                comparable_rows = []
                if comparable_targets:
                    comparable_rows = await connection.fetch(
                        _COMPARABLES_SQL,
                        [target["asset_key"] for target in comparable_targets],
                        [target["municipality_code"] for target in comparable_targets],
                        [target["category_code"] for target in comparable_targets],
                        [target["zone_code"] for target in comparable_targets],
                        [target["latitude"] for target in comparable_targets],
                        [target["longitude"] for target in comparable_targets],
                        _COMPARABLES_PER_ASSET,
                    )
        finally:
            await connection.close()
    except Exception as exc:  # noqa: BLE001 - market data must never break the private case page
        _retry_at = time.monotonic() + _RETRY_SECONDS
        logger.warning("OpenData valuation market lookup failed: %s", type(exc).__name__)
        return _empty_result("unavailable", "Riferimenti di mercato temporaneamente non disponibili.")

    result_by_code: dict[str, dict[str, Any]] = {
        code: {"code": code, "name": name, "quotes": [], "sales": []}
        for code, name in municipalities.items()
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
            "estimate_value": None,
            "estimate_min": None,
            "estimate_max": None,
            "sales": [],
        }
        for target in comparable_targets
    }
    for row in comparable_rows:
        target = comparable_by_key.get(row["asset_key"])
        if target is None:
            continue
        target["matches_found"] = int(row["matches_found"])
        target["sample_size"] = int(row["sample_size"])
        median = _row_decimal(row, "price_median")
        q25 = _row_decimal(row, "price_q25")
        q75 = _row_decimal(row, "price_q75")
        target["price_median"] = _format_number_it(median) if median is not None else None
        target["price_q25"] = _format_number_it(q25) if q25 is not None else None
        target["price_q75"] = _format_number_it(q75) if q75 is not None else None
        area = target["area_sqm"]
        if area is not None and median is not None:
            target["estimate_value"] = _format_currency_it(area * median)
            if target["sample_size"] >= 3:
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

    for target in comparable_by_key.values():
        target["sample_label"] = (
            "Campione limitato" if target["sample_size"] < 3 else "Campione di comparabili"
        )
        target["median_unit_price_label"] = (
            f"€ {target['price_median']}/m²" if target["price_median"] is not None else None
        )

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
