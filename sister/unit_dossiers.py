"""Private storage and manifest helpers for cadastral-unit dossiers.

Dossiers use ``aecs4u-storage`` with either a dedicated GCS object prefix or an
explicitly configured Google Drive folder. The Drive folder ID can be supplied
by SISTER_UNIT_DOSSIERS_GDRIVE_FOLDER_ID; it defaults to the folder shared for
the initial Condominio Dante dossier.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import document_storage

logger = logging.getLogger("sister")

DOSSIER_ID_RE = re.compile(r"^[A-Z0-9]{2,4}_(?:FG|TF)\d+_PT\d+(?:_SUB\d+|_LOT\d+)?$")
# A lot (``RA_FG101_PT2_LOT4``) groups several units/parcels, listed as ``members`` in its local manifest.
LOT_ID_RE = re.compile(r"^[A-Z0-9]{2,4}_(?:FG|TF)\d+_PT\d+_LOT\d+$")
MAX_LOT_MEMBERS = 50
DOCUMENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
DRIVE_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
DEFAULT_PREFIX = "unit-dossiers"
DEFAULT_DRIVE_FOLDER_ID = "1XWXDkm2Qh86qEXWH6DCDF9L5zAePYvt0"
OFFLINE_DOSSIER_ID = "RA_FG103_PT1714_SUB8"
OFFLINE_PARCEL_DOSSIER_ID = "RA_FG103_PT1714"
RECONSTRUCTIONS = {
    "RA_FG103_PT1714_SUB7": "appartamento in alto a sinistra",
    "RA_FG103_PT1714_SUB9": "appartamento a destra",
}
DOSSIER_DRIVE_FOLDER_IDS = {
    OFFLINE_DOSSIER_ID: "1CprJClSj1uTnZwzMq4lAv29rt6r-fkek",
}


@dataclass
class _Storage:
    backend: str
    provider: Any
    folder_id: str | None = None


class UnitDossierError(Exception):
    """Base error for unit dossier storage operations."""


class UnitDossierNotFound(UnitDossierError):
    """The requested dossier or file is not present in storage."""


class UnitDossierStorageUnavailable(UnitDossierError):
    """Private cloud storage is not configured or could not be reached."""


class UnitDossierConflict(UnitDossierError):
    """An existing object differs from the requested initial dossier content."""


# Superficie commerciale as the cadastre computes it (DPR 138/1998, allegato C; the OMI uses the same rules):
# kind -> (label, [(up to m², coefficient), ...], uncovered). Uncovered parts are left out of the visura's
# "Totale escluse aree scoperte".
COMMERCIAL_RULES: dict[str, tuple[str, list[tuple[float | None, float]], bool]] = {
    "main": ("Vani principali e accessori diretti", [(None, 1.0)], False),
    "accessory_communicating": ("Accessori comunicanti (depositi, soffitte)", [(None, 0.5)], False),
    "accessory_separate": ("Accessori non comunicanti (cantine, soffitte)", [(None, 0.25)], False),
    "balcony": ("Balconi, terrazze e logge comunicanti", [(25.0, 0.30), (None, 0.10)], True),
    "balcony_separate": ("Balconi e terrazze non comunicanti", [(25.0, 0.15), (None, 0.05)], True),
    "garden": ("Aree scoperte di pertinenza esclusiva", [], True),  # 10% up to the main rooms' area, 2% beyond
}


def _percent(value: float) -> str:
    return f"{value * 100:.0f}%"


def commercial_comparison(
    components: list[dict[str, Any]] | None, visura: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Plan components weighted by DPR 138/98, side by side with the visura's two cadastral surfaces.

    A component is ``{"kind", "name", "gross_m2" | "net_m2", "note"}``; only the gross area is comparable with the
    visura, so a net-only component is flagged.
    """
    visura = {k: v for k, v in (visura or {}).items() if isinstance(v, (int, float)) and v}
    rows = []
    for component in components or []:
        rule = COMMERCIAL_RULES.get(str(component.get("kind")))
        gross, net = component.get("gross_m2"), component.get("net_m2")
        measured = gross if isinstance(gross, (int, float)) else net
        if rule is None or not isinstance(measured, (int, float)):
            continue
        label, bands, uncovered = rule
        if component.get("kind") == "garden":
            main = sum(row["measured_m2"] for row in rows if row["kind"] == "main")
            bands = [(main or None, 0.10), (None, 0.02)]
        weighted, rest, lower = 0.0, float(measured), 0.0
        for upper, coefficient in bands:
            part = rest if upper is None else max(0.0, min(rest, upper - lower))
            weighted += part * coefficient
            rest -= part
            lower = upper or lower
        coefficient_text = ", ".join(
            _percent(c) + (f" fino a {u:g} m²" if u and i == 0 else " oltre" if i else "")
            for i, (u, c) in enumerate(bands)
        )
        rows.append(
            {
                "kind": component["kind"],
                "category": label,
                "name": str(component.get("name") or label),
                "basis": "lorda" if isinstance(gross, (int, float)) else "netta",
                "measured_m2": round(float(measured), 2),
                "net_m2": (
                    round(float(net), 2) if isinstance(net, (int, float)) and isinstance(gross, (int, float)) else None
                ),
                "coefficient": coefficient_text,
                "weighted_m2": round(weighted, 2),
                "uncovered": uncovered,
                "note": component.get("note") or "",
            }
        )
    if not rows and not visura:
        return None
    covered = round(sum(row["weighted_m2"] for row in rows if not row["uncovered"]), 2)
    total = round(sum(row["weighted_m2"] for row in rows), 2)

    def total_row(label: str, plan: float | None, reference: float | None) -> dict[str, Any]:
        difference = (plan - reference) / reference * 100 if plan and reference else None
        return {"label": label, "plan_m2": plan, "visura_m2": reference, "difference_pct": difference}

    totals = []
    if any(row["uncovered"] for row in rows) or visura.get("excluded_m2") not in (None, visura.get("total_m2")):
        totals.append(
            total_row("Esclusi balconi e aree scoperte", covered if rows else None, visura.get("excluded_m2"))
        )
    totals.append(total_row("Superficie commerciale totale", total if rows else None, visura.get("total_m2")))
    net_only = any(row["basis"] == "netta" and row["kind"] == "main" for row in rows)
    final = totals[-1]
    if not rows:
        summary = "Nessuna planimetria misurata: è disponibile solo la superficie catastale della visura."
    elif final["difference_pct"] is None:
        summary = (
            f"Superficie commerciale ricostruita dalla planimetria: {total:.2f} m²".replace(".", ",")
            + "; la visura non riporta la superficie catastale."
        )
    elif net_only:
        summary = (
            "La superficie ricostruita è netta (senza muri) e per questo risulta inferiore a quella catastale, "
            "che è lorda: il confronto è solo orientativo."
        )
    else:
        summary = (
            "La superficie commerciale ricostruita dalla planimetria "
            + ("è coerente con" if abs(final["difference_pct"]) <= 5 else "si discosta da")
            + " quella catastale della visura."
        )
    return {
        "rows": rows,
        "totals": totals,
        "net_only": net_only,
        "summary": summary,
        "source": "DPR 138/1998, allegato C",
    }


SUB8_INDOOR_M2 = 75.53325
SUB8_BALCONY_M2 = 8.5638
SUB8_GROSS_M2 = 90.81
SUB8_CANTINA_SPEC = "RA_FG103_PT1714_SUB8_cantina"
# DPR 138/1998, all. C: an accessory room not communicating with the main rooms counts for 25% of its gross area.
CANTINA_WEIGHT = 0.25


def _sub8_cantina_m2() -> dict[str, float] | None:
    """Net and gross area of the sub 8 cantina, from its locally built model (build_unit_model)."""
    local = _local_manifest(OFFLINE_DOSSIER_ID)
    surfaces = ((local or {}).get("surfaces_by_spec") or {}).get(SUB8_CANTINA_SPEC)
    if not isinstance(surfaces, dict) or not surfaces.get("gross_main_m2"):
        return None
    return {"net": float(surfaces.get("net_main_m2") or 0), "gross": float(surfaces["gross_main_m2"])}


def _surface_comparison_rows() -> list[dict[str, Any]]:
    total = round(SUB8_INDOOR_M2 + SUB8_BALCONY_M2, 2)
    cantina = _sub8_cantina_m2()
    if cantina is None:
        return [
            {"measurement": "Indoor area", "floor_plan_m2": SUB8_INDOOR_M2, "visura_m2": 95.0},
            {"measurement": "Including balcony", "floor_plan_m2": total, "visura_m2": 97.0},
        ]
    weighted = round(cantina["gross"] * CANTINA_WEIGHT, 2)
    # The visura figures (DPR 138/98) already include the cantina at 25%, so it is added to both rows.
    return [
        {"measurement": "Indoor area", "floor_plan_m2": SUB8_INDOOR_M2, "visura_m2": 95.0},
        {
            "measurement": "Indoor area with cantina",
            "floor_plan_m2": round(SUB8_INDOOR_M2 + weighted, 2),
            "visura_m2": 95.0,
        },
        {
            "measurement": "Including balcony and cantina",
            "floor_plan_m2": round(total + weighted, 2),
            "visura_m2": 97.0,
        },
    ]


def _offline_surface_check() -> dict[str, Any]:
    cantina = _sub8_cantina_m2()
    caveat = (
        "La visura riporta 95 m² per la superficie esclusi balconi e 97 m² includendo il balcone. "
        "Quattro etichette dimensionali nel disegno non coincidono con la geometria: verificare "
        "calibrazione e perimetri. Non è una certificazione della superficie commerciale o catastale."
    )
    check: dict[str, Any] = {
        "indoor_plan_m2": SUB8_INDOOR_M2,
        "outdoor_plan_m2": SUB8_BALCONY_M2,
        "total_plan_m2": 84.09,
        "cadastral_reference_m2": 95,
        "comparison": _surface_comparison_rows(),
        "summary": (
            "La stima geometrica della planimetria non coincide con i dati di superficie riportati nella visura."
        ),
        "caveat": caveat,
    }
    # Gross from the unit's SVG (cm): 75,54 m² of rooms + 15,27 m² of walls and pillar; the 1,13 m² shaft is left out.
    components: list[dict[str, Any]] = [
        {
            "kind": "main",
            "name": "Appartamento (terzo piano)",
            "gross_m2": SUB8_GROSS_M2,
            "net_m2": SUB8_INDOOR_M2,
            "note": "Stanze 75,54 m² + muri 15,27 m² (cavedio escluso), misurati sulla planimetria dell’unità.",
        },
    ]
    if cantina is not None:
        components.append(
            {
                "kind": "accessory_separate",
                "name": "Cantina (piano terra)",
                "gross_m2": cantina["gross"],
                "net_m2": cantina["net"],
                "note": "Dalla pianta dello stato attuale (TAV.01).",
            }
        )
    components.append(
        {
            "kind": "balcony",
            "name": "Balcone",
            "gross_m2": SUB8_BALCONY_M2,
            "note": "Superficie del balcone sulla planimetria dell’unità.",
        }
    )
    check["commercial_components"] = components
    check["visura_surface"] = {"total_m2": 97.0, "excluded_m2": 95.0}
    if cantina is not None:
        weighted = round(cantina["gross"] * CANTINA_WEIGHT, 2)
        check["cantina_plan_m2"] = cantina["gross"]
        check["total_plan_m2"] = round(SUB8_INDOOR_M2 + SUB8_BALCONY_M2 + weighted, 2)
        check["caveat"] = (
            "Quattro etichette dimensionali nel disegno dell’appartamento non coincidono con la geometria: "
            "verificare calibrazione e perimetri. Non è una certificazione della superficie commerciale o catastale."
        )
    return check


def _reconstruction_surface_check(dossier_id: str) -> dict[str, Any]:
    # Estimated clear floor areas from the dimensioned third-floor drawing.
    # Only Sub 7 has a cadastral comparison in the available visura.
    plan_area = 121.5
    comparison = []
    reference = 140.0 if dossier_id.endswith("_SUB7") else None
    if reference:
        comparison.append({"measurement": "Indoor area", "floor_plan_m2": plan_area, "visura_m2": reference})
    return {
        "commercial_components": [
            {
                "kind": "main",
                "name": "Appartamento (terzo piano)",
                "net_m2": plan_area,
                "note": "Superficie netta stimata dalla TAV.02: i muri non sono misurati.",
            },
        ],
        "visura_surface": {"total_m2": 144.0, "excluded_m2": 140.0} if reference else None,
        "indoor_plan_m2": plan_area,
        "cadastral_reference_m2": reference,
        "comparison": comparison,
        "summary": "Stima indicativa ricavata dalla planimetria del terzo piano.",
        "caveat": "Superficie netta approssimata dalla tavola TAV.02. Verificare misure e perimetri su planimetria catastale aggiornata.",
    }


def local_dossiers_base() -> Path:
    """Folder of locally built dossiers: ``<base>/<dossier id>/manifest.json`` (``build_unit_model`` output)."""
    configured = os.getenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", "").strip()
    if configured:
        return Path(configured).expanduser()
    dossiers = os.getenv("DOSSIERS_BASE", "").strip()
    root = Path(dossiers).expanduser().parent if dossiers else Path(__file__).resolve().parents[1] / "data"
    return root / "unit-dossiers"


def local_dossier_ids() -> list[str]:
    base = local_dossiers_base()
    if not base.is_dir():
        return []
    return sorted(
        child.name
        for child in base.iterdir()
        if DOSSIER_ID_RE.fullmatch(child.name) and (child / "manifest.json").is_file()
    )


def is_lot_id(dossier_id: str) -> bool:
    return bool(LOT_ID_RE.fullmatch(dossier_id or ""))


def lot_members(dossier_id: str) -> list[str]:
    """Ids of the unit/parcel dossiers a lot is made of (its manifest's ``members``), in the manifest's order.

    A member is a plain unit or parcel id (``RA_FG101_PT2_SUB62``, ``RA_FG101_PT229``); lots do not nest. Empty when
    ``dossier_id`` is not a lot or has no locally built manifest.
    """
    local = _local_manifest(dossier_id) if is_lot_id(dossier_id) else None
    members: list[str] = []
    for member in (local or {}).get("members") or []:
        member = str(member or "").strip().upper()
        if DOSSIER_ID_RE.fullmatch(member) and not LOT_ID_RE.fullmatch(member) and member not in members:
            members.append(member)
    return members[:MAX_LOT_MEMBERS]


def lot_parts(dossier_id: str) -> dict[str, dict[str, str]]:
    """Members of a lot that are physically part of another member: ``{child id: {"of": parent id, "kind": ...}}``.

    The lot manifest's ``parts`` says, for instance, that sub. 30 and 31 are the *depositi* drawn in the plan of
    sub. 62 (``"kind": "accessory_communicating"``, a key of ``COMMERCIAL_RULES``): the surface table then shows that
    component once, against both subs, instead of counting it again. Entries whose ids are not members of the lot, or
    whose parent is itself a part, are ignored.
    """
    local = _local_manifest(dossier_id) if is_lot_id(dossier_id) else None
    members = lot_members(dossier_id)
    declared = (local or {}).get("parts")
    parts: dict[str, dict[str, str]] = {}
    for child, spec in declared.items() if isinstance(declared, dict) else ():
        child = str(child).strip().upper()
        parent = str((spec or {}).get("of") or "").strip().upper() if isinstance(spec, dict) else ""
        kind = str(spec.get("kind") or "") if isinstance(spec, dict) else ""
        if child in members and parent in members and child != parent and kind in COMMERCIAL_RULES:
            parts[child] = {"of": parent, "kind": kind, "label": str(spec.get("label") or "").strip()}
    return {child: spec for child, spec in parts.items() if spec["of"] not in parts}


def unit_parts(dossier_id: str) -> dict[str, dict[str, str]]:
    """Units that are physically part of this one, from its local manifest's ``parts`` (same shape as ``lot_parts``).

    The manifest of sub. 62 says that sub. 30 and 31 are the *depositi* in its plan, so its surface table shows them
    as their own rows. Only entries whose parent is this unit count; a part is never itself a parent.
    """
    local = _local_manifest(dossier_id) if DOSSIER_ID_RE.fullmatch(dossier_id or "") else None
    declared = (local or {}).get("parts")
    parts: dict[str, dict[str, str]] = {}
    for child, spec in declared.items() if isinstance(declared, dict) else ():
        child = str(child).strip().upper()
        if not isinstance(spec, dict) or str(spec.get("of") or "").strip().upper() != dossier_id:
            continue
        kind = str(spec.get("kind") or "")
        if (
            DOSSIER_ID_RE.fullmatch(child)
            and not LOT_ID_RE.fullmatch(child)
            and child != dossier_id
            and kind in COMMERCIAL_RULES
        ):
            parts[child] = {"of": dossier_id, "kind": kind, "label": str(spec.get("label") or "").strip()}
    return dict(list(parts.items())[:MAX_LOT_MEMBERS])


def _local_manifest(dossier_id: str) -> dict[str, Any] | None:
    """Manifest of a locally built dossier, with each file resolved inside its folder (absolute paths allowed)."""
    if not DOSSIER_ID_RE.fullmatch(dossier_id or ""):
        return None
    folder = local_dossiers_base() / dossier_id
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Local dossier manifest unreadable for %s: %s", dossier_id, type(exc).__name__)
        return None
    if not isinstance(manifest, dict) or manifest.get("id") != dossier_id:
        return None
    sources = {}
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict) or not DOCUMENT_ID_RE.fullmatch(str(entry.get("id") or "")):
            continue
        declared = Path(str(entry.get("file") or ""))
        if not declared.name:
            continue
        # A relative name stays inside the dossier folder; an absolute path (e.g. the source scan) is used as is.
        path = declared if declared.is_absolute() else (folder / declared).resolve()
        if not declared.is_absolute() and not path.is_relative_to(folder.resolve()):
            continue
        sources[entry["id"]] = {**{k: v for k, v in entry.items() if k != "file"}, "path": path}
    manifest["sources"] = sources
    return manifest


def _offline_sources(dossier_id: str) -> dict[str, dict[str, Any]]:
    """Files read from local disk: the built-in ones, then those of a locally built dossier (same id wins)."""
    local = _local_manifest(dossier_id)
    builtin = _builtin_offline_sources(dossier_id)
    return {**builtin, **local["sources"]} if local is not None else builtin


def _builtin_offline_sources(dossier_id: str) -> dict[str, dict[str, Any]]:
    if dossier_id in RECONSTRUCTIONS:
        root = Path(__file__).resolve().parent / "dossier_assets" / OFFLINE_PARCEL_DOSSIER_ID
        number = dossier_id.split("_SUB")[1]
        return {
            key: {
                "id": key,
                "path": root / f"sub{number}.{extension}",
                "name": f"{label} — sub. {number}",
                "content_type": mime,
                "category": category,
                "description": "Ricostruzione indicativa del terzo piano da TAV.02. Altezza ipotizzata 2,80 m.",
            }
            for key, extension, label, mime, category in (
                ("floorplan-svg", "svg", "Planimetria", "image/svg+xml", "plan"),
                ("model-glb", "glb", "Modello 3D", "model/gltf-binary", "model"),
            )
        }
    if dossier_id == OFFLINE_PARCEL_DOSSIER_ID:
        plan_root = Path(__file__).resolve().parent / "dossier_assets" / "RA_FG103_PT1714"
        entries = (
            {
                "id": "floorplan-ground",
                "path": plan_root / "piano-terra.png",
                "name": "Tavola comparativa — piano terra",
                "content_type": "image/png",
                "category": "plan",
                "description": "Piano terra con autorimesse, locali comuni e scala.",
            },
            {
                "id": "floorplan-third",
                "path": plan_root / "piano-terzo.png",
                "name": "Tavola comparativa — piano terzo",
                "content_type": "image/png",
                "category": "plan",
                "description": "Piano terzo con tre appartamenti e scala.",
            },
        )
        return {entry["id"]: entry for entry in entries}
    if dossier_id != OFFLINE_DOSSIER_ID:
        return {}
    plan_root = Path(
        "/mnt/mobile/data/aecs4u.it/aecs4u-energy/uploads/emanuele.cannizzaro@gmail.com/"
        "condominio_dante/8/flat-floorplan"
    )
    model_root = Path("/mnt/data")
    entries = (
        {
            "id": "floorplan-svg",
            "path": plan_root / "floorplan.svg",
            "name": "Planimetria catastale — originale SVG",
            "content_type": "image/svg+xml",
            "category": "plan",
            "description": "Planimetria fornita per l’unità 8.",
        },
        {
            "id": "sweet-home-3d-source",
            "path": Path(
                "/data/aecs4u.it/aecs4u-energy/uploads/emanuele.cannizzaro@gmail.com/"
                "condominio_dante/8/flat-floorplan/flat.sh3d"
            ),
            "name": "Progetto Sweet Home 3D — sorgente",
            "content_type": "application/zip",
            "category": "model",
            "description": "Progetto sorgente conservato senza modifiche.",
        },
        {
            "id": "model-glb",
            "path": model_root / "Dante-8.glb",
            "name": "Modello 3D — GLB",
            "content_type": "model/gltf-binary",
            "category": "model",
            "description": "Modello esportato dal progetto Sweet Home 3D.",
        },
        {
            "id": "viewer-html",
            "path": model_root / "Dante-8.html",
            "name": "Visualizzatore interattivo 3D",
            "content_type": "text/html",
            "category": "model",
            "description": "Modello orbitabile con vista dall’alto e livelli per pareti e arredi.",
        },
        {
            "id": "model-preview",
            "path": model_root / "Dante-8.png",
            "name": "Anteprima del modello 3D",
            "content_type": "image/png",
            "category": "preview",
            "description": "Vista prospettica del modello.",
        },
        {
            "id": "model-top-preview",
            "path": model_root / "Dante-8-top.png",
            "name": "Anteprima del modello — vista dall’alto",
            "content_type": "image/png",
            "category": "preview",
            "description": "Vista dall’alto del modello.",
        },
    )
    return {entry["id"]: entry for entry in entries}


def validate_dossier_id(dossier_id: str) -> str:
    if not DOSSIER_ID_RE.fullmatch(dossier_id or ""):
        raise UnitDossierNotFound("Dossier non trovato")
    return dossier_id


def offline_manifest(dossier_id: str) -> dict[str, Any]:
    """Minimal page data so a dossier URL remains useful during a cloud outage."""
    validate_dossier_id(dossier_id)
    match = re.fullmatch(r"([A-Z0-9]{2,4})_(FG|TF)(\d+)_PT(\d+)(?:_(SUB|LOT)(\d+))?", dossier_id)
    if not match:
        raise UnitDossierNotFound("Dossier non trovato")
    qualifier, registry, sheet, parcel, suffix_kind, suffix_number = match.groups()
    lot = suffix_number if suffix_kind == "LOT" else ""
    subunit = suffix_number if suffix_kind == "SUB" else ""
    unit = {
        "identifier": dossier_id,
        "municipality": "Non disponibile",
        "municipality_code": "Non disponibile",
        "province": "Non disponibile",
        "section": qualifier,
        "sheet": sheet,
        "parcel": parcel,
        "subunit": subunit or "—",
        "type": "lotto catastale" if lot else "unità immobiliare urbana" if subunit else "particella catastale",
        "registry": "Fabbricati" if registry == "FG" else "Terreni",
    }
    if dossier_id in {OFFLINE_DOSSIER_ID, OFFLINE_PARCEL_DOSSIER_ID, *RECONSTRUCTIONS}:
        unit.update(municipality="Ravenna", municipality_code="H199", province="RA", section="RA")
    local = _local_manifest(dossier_id)
    if local is not None and isinstance(local.get("unit"), dict):
        unit.update({key: str(value) for key, value in local["unit"].items() if key in unit and value})
    files = []
    for source in _offline_sources(dossier_id).values():
        path = source["path"]
        if not path.is_file():
            continue
        files.append(
            {
                **{key: value for key, value in source.items() if key != "path"},
                "filename": path.name,
                "size_bytes": path.stat().st_size,
            }
        )
    title = (
        f"Condominio Dante — unità {subunit}"
        if dossier_id == OFFLINE_DOSSIER_ID or dossier_id in RECONSTRUCTIONS
        else (
            "Tavole comparate — particella 1714, foglio 103"
            if dossier_id == OFFLINE_PARCEL_DOSSIER_ID
            else f"Lotto {lot} — foglio {sheet}, particella {parcel}" if lot else f"Dossier catastale — {dossier_id}"
        )
    )
    surface_check = (
        _offline_surface_check()
        if dossier_id == OFFLINE_DOSSIER_ID
        else _reconstruction_surface_check(dossier_id) if dossier_id in RECONSTRUCTIONS else None
    )
    # A locally built dossier adds files; it replaces title and surface check only when it has its own
    # (a secondary model, e.g. the cantina of a built-in unit, leaves them alone).
    if local is not None:
        title = str(local.get("title") or title)
        if isinstance(local.get("surface_check"), dict):
            surface_check = local["surface_check"]
    return {
        "schema_version": 1,
        "id": dossier_id,
        "title": title,
        "created_at": str(local.get("created_at") or "") if local is not None else "",
        "unit": unit,
        "files": files,
        "surface_check": surface_check,
        "drive_folder_url": drive_folder_url(dossier_id),
        **({"members": lot_members(dossier_id)} if lot else {}),
    }


def prefix() -> str:
    return (os.getenv("SISTER_UNIT_DOSSIERS_GCS_PREFIX") or DEFAULT_PREFIX).strip("/")


def object_key(dossier_id: str, suffix: str) -> str:
    validate_dossier_id(dossier_id)
    safe_suffix = suffix.strip("/")
    if not safe_suffix or ".." in safe_suffix.split("/"):
        raise ValueError("Invalid dossier object suffix")
    root = prefix()
    return f"{root}/{dossier_id}/{safe_suffix}" if root else f"{dossier_id}/{safe_suffix}"


def _oauth_values() -> dict[str, str]:
    """Read only the OAuth values needed by Drive, without adding secrets to logs."""
    values: dict[str, str] = {}
    project_root = Path(__file__).resolve().parents[1]
    shared_root = project_root.parent
    environment = os.getenv("ENVIRONMENT", "development").strip().lower()
    if environment not in {"development", "testing", "staging", "production"}:
        environment = "development"
    try:
        from dotenv import dotenv_values

        for path in (
            shared_root / ".env",
            shared_root / f".env.{environment}",
            project_root / ".env",
            project_root / f".env.{environment}",
        ):
            if path.is_file():
                values.update(
                    {
                        key: str(value).strip()
                        for key, value in dotenv_values(path, interpolate=False).items()
                        if key and value
                    }
                )
    except Exception as exc:  # noqa: BLE001 - malformed optional dotenv does not expose its contents
        logger.warning("Drive credential configuration could not be read: %s", type(exc).__name__)

    def pick(*keys: str) -> str:
        for key in keys:
            value = os.getenv(key, "").strip()
            if value:
                return value
        for key in keys:
            value = values.get(key, "").strip()
            if value:
                return value
        return ""

    return {
        "client_id": pick("GDRIVE_CLIENT_ID", "GOOGLE_CLIENT_ID"),
        "client_secret": pick("GDRIVE_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET"),
        "refresh_token": pick("GDRIVE_REFRESH_TOKEN", "GOOGLE_REFRESH_TOKEN"),
    }


def _drive_store(dossier_id: str | None = None, *, folder_id: str | None = None) -> _Storage | None:
    oauth = _oauth_values()
    if not all(oauth.values()):
        return None
    try:
        from google.oauth2.credentials import Credentials

        folder_id = folder_id or _configured_drive_folder_id(dossier_id) or DEFAULT_DRIVE_FOLDER_ID
        credentials = Credentials(
            None,
            refresh_token=oauth["refresh_token"],
            token_uri="https://oauth2.googleapis.com/token",
            client_id=oauth["client_id"],
            client_secret=oauth["client_secret"],
            scopes=["https://www.googleapis.com/auth/drive.file"],
        )
        return _drive_store_for_credentials(credentials, folder_id)
    except Exception as exc:  # noqa: BLE001 - do not leak credentials or bucket details to the UI
        logger.warning("Unit dossier Drive initialization failed: %s", type(exc).__name__)
        raise UnitDossierStorageUnavailable("Google Drive storage is unavailable") from exc


def _configured_drive_folder_id(dossier_id: str | None) -> str | None:
    return os.getenv("SISTER_UNIT_DOSSIERS_GDRIVE_FOLDER_ID", "").strip() or DOSSIER_DRIVE_FOLDER_IDS.get(
        dossier_id or ""
    )


def _drive_store_for_credentials(credentials: Any, folder_id: str) -> _Storage:
    from aecs4u_storage.providers.gdrive import GoogleDriveStorageProvider

    class SharedFolderProvider(GoogleDriveStorageProvider):
        """Use the explicitly selected folder with the shared aecs4u-storage provider."""

        def __init__(self):
            super().__init__(credentials, folder_name="SISTER unit dossiers")

        def _get_or_create_folder(self) -> str:
            return folder_id

    return _Storage(backend="gdrive", provider=SharedFolderProvider(), folder_id=folder_id)


def _drive_file_url(file_id: str) -> str:
    return f"https://drive.google.com/open?id={quote(file_id, safe='')}"


def drive_folder_url(dossier_id: str) -> str | None:
    """Return the explicitly configured Drive folder link for this dossier."""
    folder_id = _configured_drive_folder_id(dossier_id)
    if not folder_id or not DRIVE_FILE_ID_RE.fullmatch(folder_id):
        return None
    return f"https://drive.google.com/drive/folders/{folder_id}"


async def list_drive_folder_files(dossier_id: str, credentials: Any) -> list[dict[str, Any]]:
    """List file links in the dossier's explicit shared Drive folder without downloading contents."""
    folder_id = _configured_drive_folder_id(dossier_id)
    if not folder_id or not DRIVE_FILE_ID_RE.fullmatch(folder_id):
        return []
    store = _drive_store_for_credentials(credentials, folder_id)
    result: list[dict[str, Any]] = []
    continuation_token = None
    while True:
        page = await store.provider.list_files(limit=1000, continuation_token=continuation_token)
        for item in page.files:
            filename = str(item.filename or "").strip()
            if not filename or filename == _manifest_filename(dossier_id):
                continue
            suffix = Path(filename).suffix.casefold()
            if suffix in {".glb", ".gltf", ".sh3d"}:
                category = "model"
            elif suffix in {".svg", ".pdf", ".cxf", ".cmf", ".dxf"}:
                category = "plan"
            elif suffix in {".png", ".jpg", ".jpeg", ".webp"}:
                category = "preview"
            else:
                category = "document"
            result.append(
                {
                    "id": f"drive-file-{hashlib.sha256(item.key.encode('utf-8')).hexdigest()[:24]}",
                    "drive_file_id": item.key,
                    "name": filename,
                    "filename": filename,
                    "description": f"Google Drive · {item.content_type or 'file'}",
                    "category": category,
                    "external_url": _drive_file_url(item.key),
                    "size_bytes": item.size,
                }
            )
        if not page.has_more or not page.continuation_token:
            break
        continuation_token = page.continuation_token
    return result


def _storage(backend: str | None = None, dossier_id: str | None = None) -> _Storage:
    selected = (backend or os.getenv("SISTER_UNIT_DOSSIERS_STORAGE", "")).strip().lower()
    if selected not in {"", "gcs", "gdrive"}:
        raise UnitDossierStorageUnavailable("Unknown unit dossier storage provider")

    if selected == "gdrive":
        store = _drive_store(dossier_id)
        if store is None:
            raise UnitDossierStorageUnavailable(
                "Configure Google Drive client ID, client secret, and GDRIVE_REFRESH_TOKEN"
            )
        return store
    if selected == "gcs":
        if not document_storage.enabled():
            raise UnitDossierStorageUnavailable("Configure DOCUMENTS_GCS_BUCKET or GCS_BUCKET")
        try:
            return _Storage(backend="gcs", provider=document_storage.get_provider())
        except Exception as exc:  # noqa: BLE001 - do not leak credentials or bucket details to the UI
            logger.warning("Unit dossier GCS initialization failed: %s", type(exc).__name__)
            raise UnitDossierStorageUnavailable("Google Cloud Storage is unavailable") from exc

    # The explicitly shared Drive folder is preferred when Drive OAuth is ready.
    store = _drive_store(dossier_id)
    if store is not None:
        return store
    if document_storage.enabled():
        try:
            return _Storage(backend="gcs", provider=document_storage.get_provider())
        except Exception as exc:  # noqa: BLE001 - do not leak credentials or bucket details to the UI
            logger.warning("Unit dossier GCS initialization failed: %s", type(exc).__name__)
            raise UnitDossierStorageUnavailable("Google Cloud Storage is unavailable") from exc
    raise UnitDossierStorageUnavailable("Configure GDRIVE_REFRESH_TOKEN or DOCUMENTS_GCS_BUCKET/GCS_BUCKET")


async def _find_drive_file(store: _Storage, filename: str):
    result = await store.provider.list_files(prefix=filename, limit=1000)
    matches = [item for item in result.files if item.filename == filename]
    if len(matches) > 1:
        raise UnitDossierConflict(f"Multiple Drive files use the dossier name {filename}")
    return matches[0] if matches else None


def _manifest_filename(dossier_id: str) -> str:
    return f"{validate_dossier_id(dossier_id)}__manifest.json"


async def _find_manifest(store: _Storage, dossier_id: str):
    if store.backend == "gcs":
        key = object_key(dossier_id, "manifest.json")
        return key if await store.provider.exists(key) else None
    found = await _find_drive_file(store, _manifest_filename(dossier_id))
    return found.key if found else None


def _stores_for_listing() -> list[_Storage]:
    selected = os.getenv("SISTER_UNIT_DOSSIERS_STORAGE", "").strip().lower()
    if selected == "gcs":
        return [_storage("gcs")]
    if selected not in {"", "gdrive"}:
        raise UnitDossierStorageUnavailable("Unknown unit dossier storage provider")
    if selected == "gdrive" or all(_oauth_values().values()):
        override = os.getenv("SISTER_UNIT_DOSSIERS_GDRIVE_FOLDER_ID", "").strip()
        folder_ids = [override] if override else sorted({DEFAULT_DRIVE_FOLDER_ID, *DOSSIER_DRIVE_FOLDER_IDS.values()})
        stores = [_drive_store(folder_id=folder_id) for folder_id in folder_ids]
        if any(store is None for store in stores):
            raise UnitDossierStorageUnavailable("Configure Google Drive OAuth credentials")
        return [store for store in stores if store is not None]
    if document_storage.enabled():
        return [_storage("gcs")]
    raise UnitDossierStorageUnavailable("Configure GDRIVE_REFRESH_TOKEN or DOCUMENTS_GCS_BUCKET/GCS_BUCKET")


async def _existing_file(store: _Storage, dossier_id: str, document_id: str, filename: str):
    if store.backend == "gcs":
        key = object_key(dossier_id, f"files/{document_id}/{filename}")
        return (key, await store.provider.download(key)) if await store.provider.exists(key) else (None, None)
    stored_name = f"{dossier_id}__{document_id}__{filename}"
    found = await _find_drive_file(store, stored_name)
    return (found.key, await store.provider.download(found.key)) if found else (None, None)


def _json_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _validate_manifest(manifest: Any, dossier_id: str, store: _Storage) -> dict[str, Any]:
    if not isinstance(manifest, dict) or manifest.get("id") != dossier_id:
        logger.error("Unit dossier manifest has an invalid identity for %s", dossier_id)
        raise UnitDossierStorageUnavailable("Dossier manifest is invalid")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise UnitDossierStorageUnavailable("Dossier manifest is invalid")
    storage_config = manifest.get("storage")
    if not isinstance(storage_config, dict):
        raise UnitDossierStorageUnavailable("Dossier manifest is invalid")
    storage_backend = storage_config.get("provider")
    if storage_backend != store.backend:
        raise UnitDossierStorageUnavailable("Dossier storage provider does not match this deployment")
    seen_ids: set[str] = set()
    file_root = object_key(dossier_id, "files") + "/"
    for item in files:
        if not isinstance(item, dict):
            raise UnitDossierStorageUnavailable("Dossier manifest is invalid")
        document_id = item.get("id")
        storage_key = item.get("storage_key")
        if (
            not isinstance(document_id, str)
            or not DOCUMENT_ID_RE.fullmatch(document_id)
            or document_id in seen_ids
            or not isinstance(storage_key, str)
            or (
                store.backend == "gcs"
                and (
                    not storage_key.startswith(file_root)
                    or "\\" in storage_key
                    or any(part in {"", ".", ".."} for part in storage_key[len(file_root) :].split("/"))
                )
            )
            or (store.backend == "gdrive" and not DRIVE_FILE_ID_RE.fullmatch(storage_key))
        ):
            raise UnitDossierStorageUnavailable("Dossier manifest is invalid")
        seen_ids.add(document_id)
    if dossier_id == OFFLINE_DOSSIER_ID:
        surface_check = manifest.get("surface_check")
        if isinstance(surface_check, dict):
            surface_check.setdefault("comparison", _surface_comparison_rows())
            for key in ("commercial_components", "visura_surface"):
                surface_check.setdefault(key, _offline_surface_check()[key])
        else:
            manifest["surface_check"] = _offline_surface_check()
    if storage_backend == "gdrive":
        for item in files:
            item["external_url"] = _drive_file_url(item["storage_key"])
        folder_id = storage_config.get("folder_id") or _configured_drive_folder_id(dossier_id)
        if isinstance(folder_id, str) and DRIVE_FILE_ID_RE.fullmatch(folder_id):
            manifest["drive_folder_url"] = f"https://drive.google.com/drive/folders/{folder_id}"
    return manifest


def _dossier_id_from_manifest_file(store: _Storage, item: Any) -> str | None:
    filename_or_key = getattr(item, "key", "") if store.backend == "gcs" else getattr(item, "filename", "")
    if store.backend == "gcs":
        root = prefix().strip("/")
        if root:
            marker = f"{root}/"
            if not filename_or_key.startswith(marker):
                return None
            filename_or_key = filename_or_key[len(marker) :]
        parts = filename_or_key.split("/")
        if len(parts) != 2 or parts[1] != "manifest.json":
            return None
        candidate = parts[0]
    else:
        match = re.fullmatch(r"(.+)__manifest\.json", filename_or_key)
        if not match:
            return None
        candidate = match.group(1)
    try:
        return validate_dossier_id(candidate)
    except UnitDossierNotFound:
        return None


async def list_dossiers() -> list[dict[str, Any]]:
    """List validated cadastral-unit dossier summaries from the configured private store."""
    found_manifests = []
    try:
        for store in _stores_for_listing():
            list_prefix = f"{prefix().strip('/')}/" if store.backend == "gcs" and prefix().strip("/") else ""
            if store.backend == "gdrive":
                list_prefix = "__manifest.json"
            token = None
            while True:
                page = await store.provider.list_files(
                    prefix=list_prefix,
                    limit=1000,
                    continuation_token=token,
                )
                found_manifests.extend(
                    (store, item, dossier_id)
                    for item in page.files
                    if (dossier_id := _dossier_id_from_manifest_file(store, item)) is not None
                )
                if not page.has_more or not page.continuation_token:
                    break
                token = page.continuation_token
    except Exception as exc:  # noqa: BLE001 - the legacy query dossier index stays usable
        logger.warning("Unit dossier listing failed: %s", type(exc).__name__)
        raise UnitDossierStorageUnavailable("Dossier storage is unavailable") from exc

    semaphore = asyncio.Semaphore(8)

    async def read_summary(store: _Storage, stored_file: Any, dossier_id: str) -> dict[str, Any] | None:
        async with semaphore:
            try:
                raw = await store.provider.download(stored_file.key)
                manifest = _validate_manifest(json.loads(raw.decode("utf-8")), dossier_id, store)
            except Exception as exc:  # noqa: BLE001 - one bad record should not hide other dossiers
                logger.warning("Skipping invalid unit dossier %s: %s", dossier_id, type(exc).__name__)
                return None
        unit = manifest.get("unit") if isinstance(manifest.get("unit"), dict) else {}
        files = manifest.get("files", [])
        total_bytes = 0
        for item in files:
            try:
                total_bytes += max(0, int(item.get("size_bytes") or 0))
            except (TypeError, ValueError):
                continue
        return {
            "id": dossier_id,
            "title": str(manifest.get("title") or dossier_id),
            "created_at": str(manifest.get("created_at") or ""),
            "unit": unit,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "preview_id": next(
                (item.get("id") for item in files if item.get("category") == "preview"),
                None,
            ),
            "surface_check": manifest.get("surface_check"),
        }

    summaries = await asyncio.gather(
        *(read_summary(store, item, dossier_id) for store, item, dossier_id in found_manifests)
    )
    return sorted(
        (summary for summary in summaries if summary is not None),
        key=lambda summary: summary["created_at"],
        reverse=True,
    )


async def load_dossier(dossier_id: str) -> dict[str, Any]:
    validate_dossier_id(dossier_id)
    store = _storage(dossier_id=dossier_id)
    try:
        manifest_key = await _find_manifest(store, dossier_id)
        if not manifest_key:
            raise UnitDossierNotFound("Dossier non trovato")
        manifest = json.loads((await store.provider.download(manifest_key)).decode("utf-8"))
    except UnitDossierNotFound:
        raise
    except Exception as exc:  # noqa: BLE001 - provider errors may contain private project information
        logger.warning("Unit dossier manifest read failed: %s", type(exc).__name__)
        raise UnitDossierStorageUnavailable("Dossier storage is unavailable") from exc
    return _validate_manifest(manifest, dossier_id, store)


async def load_document(dossier_id: str, document_id: str) -> tuple[dict[str, Any], bytes]:
    if not DOCUMENT_ID_RE.fullmatch(document_id or ""):
        raise UnitDossierNotFound("File non trovato")
    local_source = _offline_sources(dossier_id).get(document_id)
    if local_source and (dossier_id in RECONSTRUCTIONS or _local_manifest(dossier_id) is not None):
        return _read_local_dossier_source(local_source, document_id)
    try:
        manifest = await load_dossier(dossier_id)
    except (UnitDossierStorageUnavailable, UnitDossierNotFound):
        if local_source is None:
            raise
        return _read_local_dossier_source(local_source, document_id)
    item = next((entry for entry in manifest["files"] if entry.get("id") == document_id), None)
    if not item or not isinstance(item.get("storage_key"), str):
        if local_source is not None:
            return _read_local_dossier_source(local_source, document_id)
        raise UnitDossierNotFound("File non trovato")
    try:
        store = _storage((manifest.get("storage") or {}).get("provider"), dossier_id)
        if not await store.provider.exists(item["storage_key"]):
            if local_source is not None:
                return _read_local_dossier_source(local_source, document_id)
            raise UnitDossierNotFound("File non trovato")
        content = await store.provider.download(item["storage_key"])
    except UnitDossierNotFound:
        if local_source is not None:
            return _read_local_dossier_source(local_source, document_id)
        raise
    except Exception as exc:  # noqa: BLE001 - provider errors may contain private project information
        if local_source is not None:
            return _read_local_dossier_source(local_source, document_id)
        logger.warning("Unit dossier file read failed for %s: %s", document_id, type(exc).__name__)
        raise UnitDossierStorageUnavailable("Dossier storage is unavailable") from exc
    return item, content


def _read_local_dossier_source(source: dict[str, Any], document_id: str) -> tuple[dict[str, Any], bytes]:
    path: Path = source["path"]
    if not path.is_file():
        raise UnitDossierStorageUnavailable("File non disponibile localmente o nell’archivio cloud")
    item = {
        **{key: value for key, value in source.items() if key != "path"},
        "filename": path.name,
        "size_bytes": path.stat().st_size,
    }
    try:
        return item, path.read_bytes()
    except OSError as exc:
        logger.warning("Local unit dossier file read failed for %s: %s", document_id, type(exc).__name__)
        raise UnitDossierStorageUnavailable("File non disponibile localmente o nell’archivio cloud") from exc


async def create_dossier(
    manifest: dict[str, Any],
    sources: list[dict[str, str]],
) -> dict[str, Any]:
    """Upload a dossier's files and manifest without replacing different stored objects."""
    dossier_id = validate_dossier_id(str(manifest.get("id", "")))
    store = _storage(dossier_id=dossier_id)
    try:
        existing_manifest = None
        manifest_key = await _find_manifest(store, dossier_id)
        if manifest_key:
            existing_manifest = json.loads((await store.provider.download(manifest_key)).decode("utf-8"))
            if not isinstance(existing_manifest, dict) or existing_manifest.get("id") != dossier_id:
                raise UnitDossierConflict("Existing dossier manifest is invalid")

        files: list[dict[str, Any]] = []
        for source in sources:
            document_id = source["id"]
            if not DOCUMENT_ID_RE.fullmatch(document_id):
                raise ValueError(f"Invalid dossier document id: {document_id}")
            path = Path(source["path"]).expanduser().resolve(strict=True)
            if not path.is_file():
                raise FileNotFoundError(path)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            storage_key, current = await _existing_file(store, dossier_id, document_id, path.name)
            if storage_key and current is not None:
                if hashlib.sha256(current).hexdigest() != digest:
                    raise UnitDossierConflict(f"Stored object differs from the source for dossier file {document_id}")
            else:
                storage_name = (
                    object_key(dossier_id, f"files/{document_id}/{path.name}")
                    if store.backend == "gcs"
                    else f"{dossier_id}__{document_id}__{path.name}"
                )
                stored = await store.provider.upload_from_path(
                    path,
                    storage_name,
                    content_type=source["content_type"],
                    metadata={
                        "source": "sister-unit-dossier",
                        "dossier-id": dossier_id,
                        "document-id": document_id,
                        "sha256": digest,
                    },
                )
                storage_key = stored.key
                uploaded = await store.provider.download(storage_key)
                if hashlib.sha256(uploaded).hexdigest() != digest:
                    raise UnitDossierStorageUnavailable(f"Storage verification failed for {document_id}")

            files.append(
                {
                    "id": document_id,
                    "name": source["name"],
                    "filename": path.name,
                    "content_type": source["content_type"],
                    "size_bytes": path.stat().st_size,
                    "sha256": digest,
                    "storage_key": storage_key,
                    "description": source.get("description", ""),
                    "category": source.get("category", "document"),
                }
            )

        result = {
            **manifest,
            "schema_version": 1,
            "id": dossier_id,
            "created_at": (
                existing_manifest.get("created_at") if existing_manifest is not None else manifest.get("created_at")
            )
            or datetime.now(UTC).isoformat(),
            "files": files,
            "storage": (
                {"provider": "gcs", "prefix": prefix()}
                if store.backend == "gcs"
                else {"provider": "gdrive", "folder_id": store.folder_id}
            ),
        }
        payload = _json_bytes(result)
        if existing_manifest is not None:
            if _json_bytes(existing_manifest) != payload:
                raise UnitDossierConflict(
                    "A dossier already exists with different metadata; no stored file was replaced"
                )
        else:
            manifest_name = _manifest_filename(dossier_id)
            storage_name = object_key(dossier_id, "manifest.json") if store.backend == "gcs" else manifest_name
            stored_manifest = await store.provider.upload(
                storage_name,
                payload,
                "application/json",
                filename=manifest_name,
                metadata={"source": "sister-unit-dossier", "dossier-id": dossier_id},
            )
            manifest_key = stored_manifest.key
            saved = await store.provider.download(manifest_key)
            if saved != payload:
                raise UnitDossierStorageUnavailable("Storage verification failed for the dossier manifest")
        return result
    except (UnitDossierConflict, UnitDossierStorageUnavailable, FileNotFoundError, ValueError):
        raise
    except Exception as exc:  # noqa: BLE001 - provider errors may contain private project information
        logger.warning("Unit dossier creation failed for %s: %s", dossier_id, type(exc).__name__)
        raise UnitDossierStorageUnavailable("Dossier storage is unavailable") from exc


def _unit_label(unit: dict[str, Any]) -> str:
    parts = [f"Foglio {unit.get('sheet')}", f"Particella {unit.get('parcel')}"]
    if unit.get("subunit") and unit.get("subunit") != "—":
        parts.append(f"Sub. {unit['subunit']}")
    return " · ".join(parts)


def _short_label(member_id: str) -> str:
    sub = re.search(r"_SUB(\d+)$", member_id)
    if sub:
        return f"Sub. {sub.group(1)}"
    parcel = re.search(r"_PT(\d+)", member_id)
    return f"Part. {parcel.group(1)}" if parcel else member_id


def lot_summary(members: list[dict[str, Any]], parts: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """One row per member of a lot plus the lot's totals, from the members' stored cadastral data.

    ``members`` are ``{"id", "unit", "properties", "files", "visura_surface"}`` as built by
    ``database.get_lot_dossier_database_data`` (``unit`` is ``None`` for a member nothing is stored about).
    A member's current record is its first property (the most recent search). Totals are plain sums over the members
    that have the figure: ``valued``/``surface_members`` say how many that is, so a partial total is never presented
    as complete. The valore catastale is the IMU base (``cadastral_values``), not a market value.
    """
    from .cadastral_values import building_cadastral_value

    rows: list[dict[str, Any]] = []
    by_category: dict[str, dict[str, Any]] = {}
    income_total = value_total = surface_total = 0.0
    valued = surface_members = income_members = 0
    for member in members:
        unit = member.get("unit") or {}
        properties = member.get("properties") or []
        record = properties[0] if properties else {}
        surface = (member.get("visura_surface") or {}).get("total_m2")
        income = record.get("income_eur")
        value = None
        if unit.get("registry", "Fabbricati") == "Fabbricati" and income is not None:
            computed = building_cadastral_value(income, record.get("category"))
            value = float(computed.value) if computed is not None else None
        if income is not None:
            income_total += float(income)
            income_members += 1
        if value is not None:
            value_total += value
            valued += 1
        if surface is not None:
            surface_total += float(surface)
            surface_members += 1
        category = str(record.get("category") or "").strip()
        if category:
            bucket = by_category.setdefault(category, {"category": category, "count": 0, "income_eur": 0.0})
            bucket["count"] += 1
            bucket["income_eur"] += float(income or 0)
        rows.append(
            {
                "id": member["id"],
                "label": _unit_label(unit) if unit else member["id"],
                "part_of": _short_label(parts[member["id"]]["of"]) if parts and member["id"] in parts else None,
                "part_label": (
                    (parts[member["id"]].get("label") or "Parte") if parts and member["id"] in parts else None
                ),
                "found": bool(unit),
                "unit": unit,
                "record": record,
                "other_records": max(0, len(properties) - 1),
                "surface_m2": surface,
                "excluded_surface_m2": (member.get("visura_surface") or {}).get("excluded_m2"),
                "cadastral_value": value,
                "documents": len(member.get("files") or []),
            }
        )
    return {
        "rows": rows,
        "categories": sorted(by_category.values(), key=lambda item: item["category"]),
        "totals": {
            "members": len(rows),
            "found": sum(1 for row in rows if row["found"]),
            "income_eur": income_total if income_members else None,
            "income_members": income_members,
            "cadastral_value": value_total if valued else None,
            "valued": valued,
            "surface_m2": surface_total if surface_members else None,
            "surface_members": surface_members,
            "documents": sum(row["documents"] for row in rows),
        },
    }


def _difference(measured: float | None, reference: float | None) -> tuple[float | None, float | None]:
    if not measured or not reference:
        return None, None
    return round(measured - reference, 2), (measured - reference) / reference * 100


def lot_surface_table(
    members: list[dict[str, Any]],
    parts: dict[str, dict[str, str]],
    plan_checks: dict[str, dict[str, Any] | None],
) -> dict[str, Any]:
    """The "Verifica della superficie" of a lot as one table: a row per unit, its plan components under it.

    ``plan_checks`` maps a member id to its dossier's ``surface_check`` (``commercial_components`` measured on its
    plan, weighted with ``COMMERCIAL_RULES``); a member without one has only its visura figure. A member that is a
    part of another (``lot_parts``) follows its parent: the parent's components of that kind are taken out of the
    parent's own row and shown once, under the parts, against the sum of their visura areas. That figure is the
    parts' own (unweighted) surface, so it is compared with the *gross* measured area, not the weighted one.

    Totals never count a component twice: the plan total is the sum of each plan's weighted components, the visura
    total the sum of the members' "Totale" (a member without one, or only a consistency, is left out and counted in
    ``visura_units``).
    """
    by_id = {member["id"]: member for member in members}
    parts = {c: spec for c, spec in parts.items() if c in by_id and spec["of"] in by_id and spec["of"] not in parts}
    children_of: dict[str, list[str]] = {}
    for child, spec in parts.items():
        children_of.setdefault(spec["of"], []).append(child)

    def visura(member_id: str) -> tuple[float | None, str | None]:
        member = by_id[member_id]
        total = (member.get("visura_surface") or {}).get("total_m2")
        if total is not None:
            return float(total), "totale"
        record = (member.get("properties") or [{}])[0]
        for key in ("area_sqm", "consistency_sqm"):
            if record.get(key) is not None:
                return float(record[key]), "consistenza"
        return None, None

    def unit_row(
        member_id: str, plan_m2: float | None, part_of: str | None = None, own_rows: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        reference, basis = visura(member_id)
        delta, pct = _difference(plan_m2, reference) if basis == "totale" else (None, None)
        # "Totale escluse aree scoperte" of the visura, against the plan without balconies/gardens.
        excluded_visura = (by_id[member_id].get("visura_surface") or {}).get("excluded_m2")
        excluded = None
        if own_rows and excluded_visura not in (None, reference):
            covered = round(sum(row["weighted_m2"] for row in own_rows if not row["uncovered"]), 2)
            ex_delta, ex_pct = _difference(covered, float(excluded_visura))
            excluded = {
                "plan_m2": covered,
                "visura_m2": float(excluded_visura),
                "difference_m2": ex_delta,
                "difference_pct": ex_pct,
            }
        record = (by_id[member_id].get("properties") or [{}])[0]
        return {
            "type": "unit",
            "id": member_id,
            "label": _short_label(member_id),
            "category": record.get("category") or "",
            "found": bool(by_id[member_id].get("unit")),
            "part_of": _short_label(part_of) if part_of else None,
            "part_label": (parts[member_id].get("label") or "Parte") if part_of else None,
            "plan_m2": plan_m2,
            "excluded": excluded,
            "visura_m2": reference,
            "visura_basis": basis,
            "difference_m2": delta,
            "difference_pct": pct,
        }

    rows: list[dict[str, Any]] = []
    plan_total, plan_units, visura_total, visura_units = 0.0, 0, 0.0, 0
    for member_id in (m for m in by_id if m not in parts):
        components = (plan_checks.get(member_id) or {}).get("commercial_components") or []
        claimed = {parts[child]["kind"] for child in children_of.get(member_id, [])}
        own = (commercial_comparison([c for c in components if c.get("kind") not in claimed], None) or {}).get("rows")
        shared = (commercial_comparison([c for c in components if c.get("kind") in claimed], None) or {}).get("rows")
        whole = (commercial_comparison(components, None) or {}).get("rows")
        if whole:
            plan_total += sum(row["weighted_m2"] for row in whole)
            plan_units += 1
        rows.append(unit_row(member_id, round(sum(r["weighted_m2"] for r in own), 2) if own else None, own_rows=own))
        rows.extend({"type": "component", **row} for row in own or [])
        children = children_of.get(member_id, [])
        for child in children:
            rows.append(unit_row(child, None, part_of=member_id))
        for row in shared or []:
            child_total = [visura(child) for child in children]
            reference = sum(v for v, basis in child_total if v is not None and basis == "totale") or None
            delta, pct = _difference(row["measured_m2"], reference)
            rows.append(
                {
                    "type": "shared",
                    **row,
                    "plan_m2": row["weighted_m2"],
                    "of": _short_label(member_id),
                    "parts": [_short_label(child) for child in children],
                    "visura_m2": reference,
                    "difference_m2": delta,
                    "difference_pct": pct,
                }
            )
    for member_id in by_id:
        reference, basis = visura(member_id)
        if basis == "totale":
            visura_total += reference or 0.0
            visura_units += 1
    return {
        "rows": rows,
        "totals": {
            "plan_m2": round(plan_total, 2) if plan_units else None,
            "plan_units": plan_units,
            "visura_m2": visura_total if visura_units else None,
            "visura_units": visura_units,
            "units": len(by_id),
        },
        "has_parts": bool(parts),
    }
