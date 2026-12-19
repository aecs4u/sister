"""Build price-list snapshots for tests: the price list is the only source of prices (``sister.prices``)."""

from decimal import Decimal

from sister import prices


def rec(
    code,
    *,
    amount=None,
    credits=None,
    price_id=None,
    category=None,
    label="test",
    base=None,
    uplift=None,
    measured_on=None,
):
    return prices.PriceRecord(
        code=code,
        category=category or code.split(":", 1)[0].replace("subject", "subject"),
        label=label,
        description=None,
        base_eur=None if base is None else Decimal(str(base)),
        uplift_pct=None if uplift is None else Decimal(str(uplift)),
        amount_eur=None if amount is None else Decimal(str(amount)),
        credits=None if credits is None else Decimal(str(credits)),
        stripe_price_id=price_id,
        currency="EUR",
        measured_on=measured_on,
        source=None,
    )


def use_prices(monkeypatch, *records):
    """Make exactly these rows the loaded price list for the test."""
    monkeypatch.setattr(prices, "_snapshot", {r.code: r for r in records})
