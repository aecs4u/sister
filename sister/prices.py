"""The price list: the only place SISTER reads a price from.

Every amount shown or charged (document and profile purchases, paid queries, AdE pass-through fees) is a row of the
``price`` table. There is no environment variable, template literal or OpenData lookup behind it. Rows are loaded into an
in-process snapshot at startup and refreshed every ``REFRESH_SECONDS`` so the synchronous readers (templates, billing
helpers) never wait for the database; a price edited in the table is live within a minute on every instance.

An unreadable table keeps the last good snapshot. Before the first load there is no price at all, and every reader then
answers "no price" (a paid action stays unavailable) instead of inventing one.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 60.0
QUERY_PREFIX = "query:"
CATEGORIES = ("document", "subject", "query", "ade_fee")


@dataclass(frozen=True)
class PriceRecord:
    code: str
    category: str
    label: str
    description: str | None
    base_eur: Decimal | None
    uplift_pct: Decimal | None
    amount_eur: Decimal | None
    credits: Decimal | None
    stripe_price_id: str | None
    currency: str
    measured_on: date | None
    source: str | None

    @property
    def credit_price(self) -> Decimal | None:
        """The price in wallet credits: the stored value. Only a paid query without one falls back to the euro price at
        100 credits per euro; a document or profile is never payable in credits unless its row says so."""
        if self.credits is not None:
            return self.credits
        if self.category == "query" and self.amount_eur is not None:
            return (self.amount_eur * 100).quantize(Decimal("1"), ROUND_HALF_UP)
        return None

    @property
    def amount_label(self) -> str | None:
        return euro_label(self.amount_eur)


_snapshot: dict[str, PriceRecord] | None = None
_loaded_at: datetime | None = None
_task: "asyncio.Task[None] | None" = None


def euro_label(amount: Decimal | float | int | None) -> str | None:
    """``€ 1.234,50`` (Italian grouping); more than two decimals are kept only when they matter."""
    if amount is None:
        return None
    value = Decimal(str(amount))
    shown = value.quantize(Decimal("0.01")) if value == value.quantize(Decimal("0.01")) else value.normalize()
    text = f"{shown:,f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"€ {text}"


def _record(row: Any) -> PriceRecord:
    return PriceRecord(
        code=row.code,
        category=row.category,
        label=row.label,
        description=row.description,
        base_eur=row.base_eur,
        uplift_pct=row.uplift_pct,
        amount_eur=row.amount_eur,
        credits=row.credits,
        stripe_price_id=(row.stripe_price_id or "").strip() or None,
        currency=row.currency or "EUR",
        measured_on=row.measured_on,
        source=row.source,
    )


async def refresh() -> bool:
    """Reload the snapshot from the ``price`` table. Returns False (keeping the previous snapshot) when it cannot."""
    global _snapshot, _loaded_at
    from sqlalchemy import select

    from .database import _get_session_factory
    from .db_models import Price

    try:
        async with _get_session_factory()() as session:
            rows = (await session.execute(select(Price).where(Price.is_active.is_(True)))).scalars().all()
    except Exception as exc:  # noqa: BLE001 - a database outage must not take the page down
        logger.warning("Price list not reloaded: %s", type(exc).__name__)
        return False
    _snapshot = {row.code: _record(row) for row in rows}
    _loaded_at = datetime.now(timezone.utc)
    return True


async def ensure_loaded() -> dict[str, PriceRecord] | None:
    """The snapshot, loading it first when nothing has been loaded yet (e.g. before the refresh task has run)."""
    if _snapshot is None:
        await refresh()
    return _snapshot


def snapshot() -> dict[str, PriceRecord]:
    return dict(_snapshot or {})


def get(code: str) -> PriceRecord | None:
    return (_snapshot or {}).get(code)


def category(name: str) -> list[PriceRecord]:
    return sorted((r for r in (_snapshot or {}).values() if r.category == name), key=lambda r: r.code)


def stripe_price_id(code: str) -> str | None:
    record = get(code)
    return record.stripe_price_id if record else None


def credit_price(code: str) -> Decimal | None:
    record = get(code)
    price = record.credit_price if record else None
    return price if price is not None and price > 0 else None


def query_prices() -> dict[str, Decimal] | None:
    """Paid-query prices in credits, keyed by API path; ``None`` before the first successful load."""
    if _snapshot is None:
        return None
    prices: dict[str, Decimal] = {}
    for record in _snapshot.values():
        credit = record.credit_price
        if record.category == "query" and record.code.startswith(QUERY_PREFIX) and credit is not None:
            prices["/" + record.code[len(QUERY_PREFIX) :].strip("/").lower()] = credit
    return prices


async def upsert(
    code: str,
    *,
    category: str,
    label: str,
    amount_eur: Decimal | None = None,
    credits: Decimal | None = None,
    base_eur: Decimal | None = None,
    uplift_pct: Decimal | None = None,
    stripe_price_id: str | None = None,
    description: str | None = None,
    source: str | None = None,
    measured_on: date | None = None,
    is_active: bool = True,
    updated_by: str = "",
) -> None:
    """Create or update one price (used by scripts and the admin); the snapshot reloads right after."""
    from sqlalchemy.dialects.postgresql import insert

    from .database import _get_session_factory
    from .db_models import Price

    if category not in CATEGORIES:
        raise ValueError(f"unknown price category {category!r}")
    if base_eur is not None and uplift_pct is not None and amount_eur is None:
        amount_eur = (base_eur * (1 + uplift_pct / 100)).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    values = dict(
        code=code,
        category=category,
        label=label,
        description=description,
        base_eur=base_eur,
        uplift_pct=uplift_pct,
        amount_eur=amount_eur,
        credits=credits,
        stripe_price_id=stripe_price_id,
        measured_on=measured_on,
        source=source,
        is_active=is_active,
        updated_by=updated_by or None,
        updated_at=datetime.now(timezone.utc),
    )
    async with _get_session_factory()() as session:
        stmt = insert(Price).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[Price.code], set_={k: v for k, v in values.items() if k != "code"}
        )
        await session.execute(stmt)
        await session.commit()
    await refresh()


def set_snapshot(records: Iterable[PriceRecord] | None) -> None:
    """Replace the snapshot directly (tests and one-off tools)."""
    global _snapshot, _loaded_at
    _snapshot = None if records is None else {r.code: r for r in records}
    _loaded_at = datetime.now(timezone.utc) if records is not None else None


async def _loop(interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        await refresh()


def start(interval: float = REFRESH_SECONDS) -> None:
    """Start the periodic reload (call from the application's startup, after the first ``refresh``)."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(interval), name="price-list-refresh")


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        _task = None
