"""Render a saved valuation scenario from its immutable, sanitized snapshot."""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("sister")
_TEMPLATE = Path(__file__).with_name("typst") / "valuation_case.typ"
_PURPOSE_LABELS = {
    "sale": "Vendita",
    "purchase": "Acquisto",
    "portfolio": "Patrimonio / portafoglio",
    "credit": "Credito",
    "tax": "Finalità fiscale",
    "other": "Altro",
}


class PdfExportError(RuntimeError):
    """The valuation scenario cannot be rendered as a PDF."""


def _date(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.strftime("%d/%m/%Y")
    return str(value or "—")


def _asset_label(asset: dict[str, Any]) -> str:
    identity = asset.get("identity") or {}
    kind = "Terreno" if identity.get("cadastre_type") == "T" else "Fabbricato"
    place = identity.get("municipality") or "Comune non indicato"
    if identity.get("province"):
        place += f" ({identity['province']})"
    identifiers = []
    if identity.get("section"):
        identifiers.append(f"Sezione {identity['section']}")
    if identity.get("sheet"):
        identifiers.append(f"Foglio {identity['sheet']}")
    if identity.get("parcel"):
        identifiers.append(f"Particella {identity['parcel']}")
    if identity.get("subunit"):
        identifiers.append(f"Subalterno {identity['subunit']}")
    return " · ".join([kind, place, *identifiers])


def _build_context(case: dict[str, Any], scenario: dict[str, Any]) -> dict[str, Any]:
    snapshot = scenario.get("snapshot") if isinstance(scenario.get("snapshot"), dict) else {}
    assets = []
    for asset in snapshot.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        rights = []
        for right in asset.get("rights") or []:
            description = str(right.get("right_description") or "Diritto non specificato")
            share = right.get("share_display")
            rights.append(f"{description} · quota {share}" if share else f"{description} · quota non indicata")
        area = asset.get("area_sqm")
        area_line = f"{area} m²" if area is not None else "Superficie non disponibile"
        if asset.get("area_source"):
            area_line += f" · {asset['area_source']}"
        cadastral_value = asset.get("cadastral_value")
        cadastral_line = (
            f"€ {cadastral_value} · base imponibile fiscale, non valore di mercato"
            if cadastral_value is not None
            else "Non disponibile"
        )
        if asset.get("cadastral_value_note"):
            cadastral_line += f" · {asset['cadastral_value_note']}"
        assets.append(
            {
                "label": _asset_label(asset),
                "category": str(asset.get("category") or "Categoria non indicata"),
                "area": area_line,
                "cadastral_value": cadastral_line,
                "rights": rights or ["Nessun diritto associato nella visura acquisita"],
            }
        )
    market_note = (snapshot.get("market_evidence") or {}).get(
        "note"
    ) or "Quotazioni OMI, annunci e compravendite non sono inclusi nel fascicolo."
    conclusion_min = scenario.get("conclusion_min")
    conclusion_max = scenario.get("conclusion_max")
    if conclusion_min is None and conclusion_max is None:
        conclusion = "Nessun intervallo inserito."
    else:
        conclusion = (
            f"€ {conclusion_min or '—'} – € {conclusion_max or '—'} · inserito dall'utente, non calcolato da SISTER"
        )
    captured_at = snapshot.get("captured_at")
    if isinstance(captured_at, str):
        captured_at = captured_at[:10]
    return {
        "title": str(case.get("title") or "Fascicolo di valutazione"),
        "purpose": _PURPOSE_LABELS.get(str(case.get("purpose") or "other"), "Altro"),
        "scenario_title": str(scenario.get("title") or "Scenario"),
        "reference_date": _date(scenario.get("reference_date")),
        "captured_at": str(captured_at or "—"),
        "source_document": str(snapshot.get("source_document_id") or "Non indicata"),
        "assumptions": str(scenario.get("assumptions") or "Nessuna assunzione inserita."),
        "conclusion": conclusion,
        "assets": assets,
        "market_note": str(market_note),
        "disclaimer": (
            "Documento informativo costruito dai dati catastali archiviati e dalle ipotesi dell'utente. "
            "Non è una perizia né un'offerta. Il valore catastale è una base fiscale e non un valore di mercato."
        ),
    }


def render_valuation_case_pdf(case: dict[str, Any], scenario: dict[str, Any]) -> bytes:
    """Typeset a report using JSON data; user-entered text is never interpolated into Typst source."""
    try:
        import typst
    except ImportError as exc:  # pragma: no cover - package is declared by the app
        raise PdfExportError("the typst package is not installed") from exc
    if not _TEMPLATE.is_file():
        raise PdfExportError("the valuation case template is missing")
    workdir = Path(tempfile.mkdtemp(prefix="sister-valuation-case-"))
    try:
        shutil.copyfile(_TEMPLATE, workdir / "valuation_case.typ")
        (workdir / "data.json").write_text(
            json.dumps(_build_context(case, scenario), ensure_ascii=False), encoding="utf-8"
        )
        return typst.compile(str(workdir / "valuation_case.typ"), root=str(workdir), format="pdf")
    except Exception as exc:  # typst raises a plain RuntimeError with compiler diagnostics
        logger.warning("Valuation case Typst compilation failed: %s", type(exc).__name__)
        raise PdfExportError("Typst compilation failed") from exc
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
