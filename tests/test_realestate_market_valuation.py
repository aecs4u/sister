"""Value and min–max range of a building unit from the OpenData ``realestate_*`` quotations and sales (no database)."""

from __future__ import annotations

from decimal import Decimal

from sister.realestate_market_data import (
    _COMUNE_WIDE,
    _comparable_targets,
    _median,
    _primary_valuation,
    _quote_valuation,
)


def quote_row(
    *,
    zone="R1",
    name="Zona Rurale E Frazioni Minori",
    low=692,
    med=897,
    high=1101,
    year=None,
    semester=None,
    priority=0,
    property_type="Uffici",
    source_id="q1",
):
    return {
        "priority": priority,
        "property_type": property_type,
        "zone_code": zone,
        "zone_name": name,
        "source_id": source_id,
        "quote_min": Decimal(low),
        "quote_med": None if med is None else Decimal(med),
        "quote_max": Decimal(high),
        "quote_year": year,
        "quote_semester": semester,
    }


def asset(**overrides):
    base = {
        "identity": {
            "municipality_code": "H199",
            "municipality": "RAVENNA",
            "sheet": "101",
            "parcel": "2",
            "subunit": "62",
            "asset_key": "k",
        },
        "category_code": "A10",
        "area_sqm": 131.0,
    }
    return {**base, **overrides}


def test_ravenna_uffici_quotation_gives_value_and_min_max_for_131_sqm():
    result = _quote_valuation([quote_row()], zone_code=None, area=Decimal("131"))

    assert (result["min_label"], result["median_label"], result["max_label"]) == ("692", "897", "1.101")
    assert (result["value_min"], result["value"], result["value_max"]) == ("€ 90.652", "€ 117.507", "€ 144.231")
    assert result["zones"] == [{"code": "R1", "name": "Zona Rurale E Frazioni Minori"}]
    assert result["period"] is None  # the OpenData row carries no year/semester: said so, not invented


def test_without_a_zone_the_range_spans_every_zone_with_a_quotation():
    rows = [
        quote_row(zone="B1", name="Centro", low=1500, med=1800, high=2100, source_id="a"),
        quote_row(zone="R1", low=692, med=897, high=1101, source_id="b"),
        quote_row(zone="C1", name="Semicentro", low=1000, med=1200, high=1400, source_id="c"),
    ]

    result = _quote_valuation(rows, zone_code=None, area=Decimal("100"))

    assert result["scope"] == "comune"
    assert (result["min_label"], result["max_label"]) == ("692", "2.100")  # lowest minimum, highest maximum
    assert result["median_label"] == "1.200"  # median of the zone medians, not of the extremes
    assert result["value_min"] == "€ 69.200" and result["value_max"] == "€ 210.000"


def test_a_known_zone_narrows_the_range_and_an_unquoted_zone_falls_back_to_the_comune():
    rows = [quote_row(zone="B1", name="Centro", low=1500, med=1800, high=2100), quote_row(zone="R1")]

    in_zone = _quote_valuation(rows, zone_code="R1", area=Decimal("131"))
    elsewhere = _quote_valuation(rows, zone_code="E9", area=Decimal("131"))

    assert in_zone["scope"] == "zona" and in_zone["max_label"] == "1.101"
    assert elsewhere["scope"] == "comune" and elsewhere["max_label"] == "2.100"


def test_only_the_newest_period_and_the_first_candidate_type_are_used():
    rows = [
        quote_row(low=500, med=600, high=700, year=2024, semester=2, source_id="old"),
        quote_row(low=692, med=897, high=1101, year=2025, semester=1, source_id="new"),
        quote_row(low=10, med=20, high=30, year=2025, semester=2, priority=1, property_type="Altro", source_id="other"),
    ]

    result = _quote_valuation(rows, zone_code=None, area=None)

    assert result["source_ids"] == ["new"]
    assert result["period"] == "2025 · 1° semestre"
    assert result["value"] is None and result["amounts"] == (None, None, None)  # no area: €/m² only


def test_a_quotation_without_median_uses_the_middle_of_its_band_and_nothing_usable_gives_none():
    assert (
        _quote_valuation([quote_row(med=None, low=600, high=800)], zone_code=None, area=Decimal(10))["median_label"]
        == "700"
    )
    assert _quote_valuation([], zone_code=None, area=Decimal(10)) is None


def test_median_of_odd_and_even_samples():
    assert _median([Decimal(3), Decimal(1), Decimal(2)]) == 2
    assert _median([Decimal(1), Decimal(2), Decimal(3), Decimal(10)]) == Decimal("2.5")


def test_unlocated_units_are_kept_and_searched_in_the_whole_comune():
    [bare] = _comparable_targets([asset()])
    [zoned] = _comparable_targets([asset(zone_code="R1")])
    [pinned] = _comparable_targets([asset(zone_code="R1", latitude=44.4, longitude=12.2)])

    assert bare["comune_wide"] is True and bare["location_method"] == _COMUNE_WIDE
    assert zoned["comune_wide"] is False and zoned["location_method"] == "stessa zona OMI"
    assert pinned["comune_wide"] is False and pinned["location_method"].startswith("raggio")
    assert bare["property_types"] == ["uffici"] and bare["category_code"] == "A10"
    assert str(bare["area_sqm"]) == "131.0"


def test_units_without_a_usable_category_or_comune_are_not_valued():
    assert _comparable_targets([asset(category_code="")]) == []
    assert _comparable_targets([asset(identity={"municipality_code": "??", "asset_key": "x"})]) == []


def target(**overrides):
    base = {
        "sample_size": 4,
        "comune_wide": True,
        "estimate_value": "€ 194.452",
        "estimate_min": "€ 131.192",
        "estimate_max": "€ 237.213",
        "price_q25": "1.001,46",
        "price_q75": "1.810,78",
        "quote_valuation": None,
    }
    return {**base, **overrides}


def test_comune_wide_sales_do_not_lead_when_a_quotation_range_exists():
    quote = _quote_valuation([quote_row()], zone_code=None, area=Decimal("131"))

    primary = _primary_valuation(target(quote_valuation=quote))

    assert primary["method"] == "quotes"
    assert (primary["value_min"], primary["value"], primary["value_max"]) == ("€ 90.652", "€ 117.507", "€ 144.231")
    assert primary["unit_range"] == "€ 692 – 1.101/m²"


def test_sales_matching_the_place_lead_when_there_are_enough_of_them():
    quote = _quote_valuation([quote_row()], zone_code=None, area=Decimal("131"))

    primary = _primary_valuation(target(comune_wide=False, quote_valuation=quote))

    assert primary["method"] == "transactions"
    assert (primary["value_min"], primary["value"], primary["value_max"]) == ("€ 131.192", "€ 194.452", "€ 237.213")


def test_comune_wide_sales_are_the_fallback_when_there_is_no_quotation_and_nothing_when_there_is_neither():
    fallback = _primary_valuation(target())
    nothing = _primary_valuation(target(sample_size=0, estimate_value=None, estimate_min=None, estimate_max=None))

    assert fallback["method"] == "transactions" and "tutto il comune" in fallback["method_label"]
    assert nothing is None
