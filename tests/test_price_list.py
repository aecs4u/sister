"""The price list is the single source of truth for prices (table ``price``, module ``sister.prices``)."""

import importlib.util
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sister import ade_tariff, prices, web
from sister import main as main_module
from tests.price_fixtures import rec, use_prices

ROOT = Path(__file__).resolve().parents[1]


def _migration():
    spec = importlib.util.spec_from_file_location(
        "price_list_migration", ROOT / "alembic/versions/20261219_price_list.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seeded_query_prices_are_the_openapi_equivalent_plus_vat():
    rows = {row["code"]: row for row in _migration()._query_rows()}
    assert rows["query:/visura/soggetto"]["base_eur"] == Decimal("1.90")
    assert rows["query:/visura/soggetto"]["amount_eur"] == Decimal("2.3180")
    assert rows["query:/visura/soggetto"]["credits"] == Decimal("232")
    assert rows["query:/visura"]["amount_eur"] == Decimal("1.2078")
    assert rows["query:/visura"]["credits"] == Decimal("121")
    assert {row["uplift_pct"] for row in rows.values()} == {Decimal("22")}


def test_seeded_ade_fees_match_the_fallback_table():
    for row in _migration()._ade_rows():
        key = row["code"].split(":", 1)[1]
        assert row["amount_eur"] == ade_tariff.RATES[key].amount
        assert row["measured_on"] == ade_tariff.RATES[key].measured_on


def test_legacy_environment_prices_are_carried_over_once(monkeypatch):
    monkeypatch.setenv("SISTER_DOCUMENT_PRICE_CENTS", "1290")
    monkeypatch.setenv("SISTER_DOCUMENT_CREDITS", "10")
    monkeypatch.setenv("SISTER_PERSON_PRICE_ID", "price_person")
    monkeypatch.setenv("SISTER_COMPANY_CREDITS", "not-a-number")
    rows = {row["code"]: row for row in _migration()._legacy_env_rows()}
    assert rows["document"]["amount_eur"] == Decimal("12.90") and rows["document"]["credits"] == Decimal("10")
    assert rows["subject:person"]["stripe_price_id"] == "price_person"
    assert rows["subject:company"]["credits"] is None  # a malformed value is dropped, not carried over


def test_nothing_reads_a_price_from_the_environment_or_a_template_literal():
    """Guard for the single source of truth: no price setting in code, and no euro amount typed into a template."""
    offenders = []
    for path in (ROOT / "sister").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if re.search(
            r"""getenv\(\s*f?["']SISTER_(?:\{[^}]+\}|DOCUMENT|PERSON|COMPANY)[A-Z_{}.()]*(?:PRICE|CREDITS)""", text
        ):
            offenders.append(str(path.relative_to(ROOT)))
        if "SISTER_QUERY_SHARED_PRICE_PATH" in text or "OPENDATA_API_URL" in text and "api/pricing" in text:
            offenders.append(str(path.relative_to(ROOT)))
    for path in (ROOT / "sister/templates").rglob("*.html"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"€\s?\d|\d\s?€|\bEUR\s?\d", line) and "{{" not in line:
                offenders.append(f"{path.relative_to(ROOT)}:{number}")
    assert offenders == []


def test_unloaded_price_list_has_no_prices(monkeypatch):
    monkeypatch.setattr(prices, "_snapshot", None)
    assert prices.query_prices() is None
    assert prices.get("document") is None and prices.credit_price("document") is None
    assert prices.euro_label(None) is None


def test_credits_are_explicit_except_for_queries(monkeypatch):
    use_prices(
        monkeypatch,
        rec("document", amount="12.90"),
        rec("subject:person", amount="9.90", credits=8),
        rec("query:/visura/nota", category="query", amount="0.45"),
        rec("query:/visura/soggetto", category="query", amount="2.318", credits=232),
    )
    assert prices.credit_price("document") is None  # a card price never makes a document payable in credits
    assert prices.credit_price("subject:person") == Decimal("8")
    assert prices.query_prices() == {"/visura/nota": Decimal("45"), "/visura/soggetto": Decimal("232")}


@pytest.mark.parametrize(
    ("amount", "label"),
    [
        ("2.318", "€ 2,318"),
        ("1290", "€ 1.290,00"),
        ("4", "€ 4,00"),
        ("0.0015", "€ 0,0015"),
        (Decimal("9.90"), "€ 9,90"),
    ],
)
def test_euro_label(amount, label):
    assert prices.euro_label(Decimal(str(amount))) == label


@pytest.mark.asyncio
async def test_a_failed_reload_keeps_the_last_good_snapshot(monkeypatch):
    use_prices(monkeypatch, rec("document", amount="12.90"))

    def _broken():
        raise OSError("database down")

    from sister import database

    monkeypatch.setattr(database, "_get_session_factory", _broken)
    assert await prices.refresh() is False
    assert prices.get("document").amount_eur == Decimal("12.90")


def test_ade_quotes_use_the_database_fee_and_fall_back_to_the_seed_only_before_the_first_load(monkeypatch):
    monkeypatch.setattr(prices, "_snapshot", None)
    assert ade_tariff.measured_rate("note").amount == Decimal("4.00")
    use_prices(monkeypatch, rec("ade:note", category="ade_fee", amount="4.50", measured_on=date(2026, 12, 18)))
    rate = ade_tariff.measured_rate("note")
    assert (rate.amount, rate.measured_on, rate.kind) == (Decimal("4.50"), date(2026, 12, 18), "note")
    assert ade_tariff.measured_rate("title").amount == Decimal("8.00")  # no row yet: the seed table


def _prices_page(monkeypatch, *, admin):
    use_prices(
        monkeypatch,
        rec(
            "query:/visura/soggetto",
            category="query",
            label="Ricerca soggetto",
            amount="2.318",
            credits=232,
            base="1.90",
            uplift="22",
        ),
        rec("document", amount="12.90", label="Documento archiviato", credits=10),
        rec("ade:note", category="ade_fee", label="Nota", amount="4", measured_on=date(2026, 11, 11)),
    )
    monkeypatch.setattr(web, "_is_admin", lambda user: admin)
    return TestClient(main_module.app, raise_server_exceptions=False).get("/prices", headers={"accept": "text/html"})


def test_prices_page_is_rendered_from_the_price_list(monkeypatch):
    response = _prices_page(monkeypatch, admin=False)
    assert response.status_code == 200
    text = response.text
    for expected in (
        "Ricerca soggetto",
        "€ 2,318",
        "232",
        "Documento archiviato",
        "€ 12,90",
        "Nota",
        "€ 4,00",
        "11/11/2026",
    ):
        assert expected in text, expected
    assert "da verificare" in text  # measured more than 30 days ago
    assert "Costo base" not in text and "1.90" not in text  # supplier cost and margin are for admins only


def test_prices_page_shows_cost_and_margin_to_admins(monkeypatch):
    text = _prices_page(monkeypatch, admin=True).text
    assert "Costo base" in text and "€ 1.90" in text and "+22%" in text


def test_prices_page_says_so_when_the_list_cannot_be_loaded(monkeypatch):
    async def _no_load():
        return None

    monkeypatch.setattr(prices, "refresh", _no_load)
    monkeypatch.setattr(prices, "_snapshot", None)
    response = TestClient(main_module.app, raise_server_exceptions=False).get(
        "/prices", headers={"accept": "text/html"}
    )
    assert response.status_code == 200 and "Il listino non è disponibile" in response.text
