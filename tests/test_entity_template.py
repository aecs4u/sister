from __future__ import annotations

from pathlib import Path

import aecs4u_theme
import land_registry
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, PrefixLoader


def test_property_document_template_renders_without_subject_fiscal_code():
    project_templates = Path(__file__).parents[1] / "sister" / "templates"
    theme_templates = Path(aecs4u_theme.__file__).parent / "templates"
    land_registry_templates = Path(land_registry.__file__).parent / "templates"
    loader = ChoiceLoader(
        [
            DictLoader(
                {
                    "test_land_parent.html": (
                        "{% block extra_css %}{% endblock %}"
                        "{% block content %}<h1 id='profile-heading'>Profilo</h1>"
                        "{% block before_stats %}{% endblock %}{% endblock %}"
                        "{% block extra_js %}{% endblock %}"
                    ),
                    "catasto/visura_soggetto_archive.html": (
                        "{% block extra_css %}{% endblock %}"
                        "{% block content %}<h1 id='profile-heading'>Profilo</h1>"
                        "{% block before_stats %}{% endblock %}{% endblock %}"
                        "{% block extra_js %}{% endblock %}"
                    )
                }
            ),
            FileSystemLoader(str(project_templates)),
            FileSystemLoader(str(theme_templates)),
            PrefixLoader({"land_registry": FileSystemLoader(str(land_registry_templates))}),
        ]
    )
    template = Environment(loader=loader, autoescape=True).get_template("catasto/entity.html")

    rendered = template.render(
        land_map_parent="test_land_parent.html",
        land_map_slot="test",
        doc={"id": 1886, "query_only": False, "favorites_enabled": True, "is_favorite": False},
        pdf_url="/documents/1886/pdf",
        subject_fiscal_code=None,
        subject_route_prefix=None,
        subject_documents=[],
        subject_asset_documents=[],
        subject_portfolio=None,
        subject_hub=None,
        subject_archive=None,
        land_registry_map=None,
        land_registry_kpis=None,
        land_registry_history=None,
        manual_valuation_enabled=False,
        csp_nonce="test-nonce",
    )

    assert 'data-favorite-id="1886"' in rendered
    assert 'aria-label="Aggiungi ai preferiti"' in rendered
    assert '<span data-favorite-label>Aggiungi ai preferiti</span>' in rendered
    favorite_markup = rendered[rendered.index('data-favorite-id="1886"') :]
    favorite_button = favorite_markup[: favorite_markup.index(">")]
    assert "disabled" not in favorite_button
    assert 'href="/documents/1886/pdf"' in rendered
    assert "data-drive-share-url" not in rendered

    notice_template = Environment(loader=loader, autoescape=True).from_string(
        '{% from "_doc_macros.html" import optional_data_notice %}'
        "{{ optional_data_notice(map_context) }}"
    )
    notice = notice_template.render(map_context={"adjacent_lookup_status": "unavailable"})
    assert "Le particelle confinanti non sono disponibili" in notice
    assert notice_template.render(map_context={"adjacent_lookup_status": "available"}).strip() == ""


def test_subject_actions_follow_heading_and_long_omi_note_is_compact():
    project_templates = Path(__file__).parents[1] / "sister" / "templates"
    theme_templates = Path(aecs4u_theme.__file__).parent / "templates"
    land_registry_templates = Path(land_registry.__file__).parent / "templates"
    loader = ChoiceLoader(
        [
            DictLoader(
                {
                    "catasto/visura_soggetto_archive.html": (
                        "{% block extra_css %}{% endblock %}"
                        "{% block content %}<h1 id='profile-heading'>Profilo</h1>"
                        "{% block before_stats %}{% endblock %}{% endblock %}"
                        "{% block extra_js %}{% endblock %}"
                    )
                }
            ),
            FileSystemLoader(str(project_templates)),
            FileSystemLoader(str(theme_templates)),
            PrefixLoader({"land_registry": FileSystemLoader(str(land_registry_templates))}),
        ]
    )
    template = Environment(loader=loader, autoescape=True).get_template("catasto/entity.html")
    long_note = "Metodo di stima dettagliato. " * 24

    rendered = template.render(
        land_map_parent="catasto/visura_soggetto_archive.html",
        land_map_slot="sidecar",
        land_map_kind="visura",
        doc=None,
        subject_fiscal_code="RSSMRA85T10A562S",
        subject_route_prefix="/persons",
        subject_documents=[],
        subject_archive=None,
        subject_portfolio=None,
        land_registry_map=None,
        land_registry_kpis={
            "asset_value_note": long_note,
            "asset_value": "€ 120.000",
            "owner_assessment": {"preferred_source_used": False},
        },
        manual_valuation_enabled=False,
        subject_favorite_enabled=True,
        subject_is_favorite=True,
        csp_nonce="test-nonce",
    )

    assert rendered.index("id='profile-heading'") < rendered.index("data-subject-favorite-actions")
    assert "Stima OMI indicativa; per metodo, ipotesi e limiti consulta" in rendered
    assert long_note not in rendered
    assert "/valuation#stima-omi" in rendered


def test_property_document_renders_opendata_market_evidence_in_the_after_query_slot():
    """The property layout has no `before_stats` block: the evidence, estimate and comparables must still show."""
    project_templates = Path(__file__).parents[1] / "sister" / "templates"
    theme_templates = Path(aecs4u_theme.__file__).parent / "templates"
    land_registry_templates = Path(land_registry.__file__).parent / "templates"
    loader = ChoiceLoader(
        [
            DictLoader(
                {
                    # Same blocks as the theme's visura_immobile.html: no `before_stats`.
                    "property_layout.html": (
                        "{% block extra_css %}{% endblock %}"
                        "{% block content %}<main>{% block after_query %}{% endblock %}</main>{% endblock %}"
                        "{% block extra_js %}{% endblock %}"
                    )
                }
            ),
            FileSystemLoader(str(project_templates)),
            FileSystemLoader(str(theme_templates)),
            PrefixLoader({"land_registry": FileSystemLoader(str(land_registry_templates))}),
        ]
    )
    template = Environment(loader=loader, autoescape=True).get_template("catasto/entity.html")
    market_evidence = {
        "status": "ok",
        "municipalities": [{"code": "H199", "name": "RAVENNA", "quotes": [], "sales": []}],
        "comparables": [],
        "comparables_limited": False,
        "coverage_limited": False,
        "comparable_location_message": "Nessuna posizione univoca per FG 101 · PT 2.",
    }

    def render(**overrides):
        return template.render(
            land_map_parent="property_layout.html",
            land_map_slot="after_query",
            land_map_kind="fabbricati",
            doc={"id": 157, "query_only": False, "favorites_enabled": False, "is_favorite": False},
            subject_fiscal_code=None,
            subject_route_prefix=None,
            subject_documents=[],
            subject_portfolio=None,
            subject_hub=None,
            subject_archive=None,
            land_registry_map=None,
            land_registry_kpis=None,
            manual_valuation_enabled=False,
            csp_nonce="test-nonce",
            **overrides,
        )

    rendered = render(market_evidence=market_evidence, show_open_data_comparables=True)

    assert rendered.count('id="valuation-market-evidence-heading"') == 1
    assert "Stima indicativa OpenData" in rendered
    assert "Compravendite comparabili nell'area" in rendered
    assert "Nessuna posizione univoca per FG 101" in rendered
    # Nothing is shown (and no empty card) when no evidence was computed, e.g. terreni or the PDF export.
    assert "valuation-market-evidence-heading" not in render(market_evidence=None)
