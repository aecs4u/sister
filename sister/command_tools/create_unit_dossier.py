"""Create the initial RA_FG103_PT1714_SUB8 dossier in private GCS storage.

Run with ``python -m sister.command_tools.create_unit_dossier`` after setting
the Drive refresh token for the shared folder, or a GCS bucket setting with
service-account object create/read access.
"""

from __future__ import annotations

import argparse
import asyncio
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sister.environment import CURRENT_ENVIRONMENT  # noqa: F401 - load the selected dotenv profile
from sister.unit_dossiers import UnitDossierError, create_dossier

DOSSIER_ID = "RA_FG103_PT1714_SUB8"
FLOORPLAN = Path(
    "/mnt/mobile/data/aecs4u.it/aecs4u-energy/uploads/emanuele.cannizzaro@gmail.com/"
    "condominio_dante/8/flat-floorplan/floorplan.svg"
)
SWEET_HOME_3D = Path(
    "/data/aecs4u.it/aecs4u-energy/uploads/emanuele.cannizzaro@gmail.com/"
    "condominio_dante/8/flat-floorplan/flat.sh3d"
)
MODEL_DIR = Path("/mnt/data")


def build_sources(bundle_path: Path) -> list[dict[str, str]]:
    candidates = [
        {
            "id": "floorplan-svg",
            "path": FLOORPLAN,
            "name": "Planimetria catastale — originale SVG",
            "content_type": "image/svg+xml",
            "category": "document",
            "description": "File SVG originale fornito per l’unità 8.",
        },
        {
            "id": "sweet-home-3d-source",
            "path": SWEET_HOME_3D,
            "name": "Progetto Sweet Home 3D — sorgente",
            "content_type": "application/zip",
            "category": "model",
            "description": "File sorgente .sh3d; conservato senza modifiche.",
        },
        {
            "id": "model-glb",
            "path": MODEL_DIR / "Dante-8.glb",
            "name": "Modello 3D — GLB",
            "content_type": "model/gltf-binary",
            "category": "model",
            "description": "Modello 3D esportato dal progetto Sweet Home 3D.",
        },
        {
            "id": "viewer-html",
            "path": MODEL_DIR / "Dante-8.html",
            "name": "Visualizzatore interattivo 3D",
            "content_type": "text/html",
            "category": "model",
            "description": "Visualizzatore orbitabile con controlli per pareti, arredi e vista dall’alto.",
        },
        {
            "id": "model-preview",
            "path": MODEL_DIR / "Dante-8.png",
            "name": "Anteprima del modello 3D",
            "content_type": "image/png",
            "category": "preview",
            "description": "Vista prospettica del modello 3D.",
        },
        {
            "id": "model-top-preview",
            "path": MODEL_DIR / "Dante-8-top.png",
            "name": "Anteprima del modello — vista dall’alto",
            "content_type": "image/png",
            "category": "preview",
            "description": "Vista dall’alto del modello 3D.",
        },
        {
            "id": "viewer-bundle",
            "path": bundle_path,
            "name": "Pacchetto offline del visualizzatore 3D",
            "content_type": "application/zip",
            "category": "model",
            "description": "Archivio con visualizzatore e modello per consultazione offline.",
        },
    ]
    return [
        {**entry, "path": str(entry["path"])}
        for entry in candidates
        if Path(entry["path"]).is_file()
    ]


def build_offline_bundle(target: Path) -> None:
    viewer = MODEL_DIR / "Dante-8.html"
    model = MODEL_DIR / "Dante-8.glb"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.write(viewer, viewer.name)
        bundle.write(model, model.name)
        for name in ("Dante-8.png", "Dante-8-top.png"):
            image = MODEL_DIR / name
            if image.is_file():
                bundle.write(image, image.name)
        bundle.writestr(
            "README.txt",
            "Estrai tutti i file nella stessa cartella e apri Dante-8.html in un browser.\n"
            "Il modello è una ricostruzione architettonica derivata dal progetto .sh3d.\n",
        )


def build_manifest() -> dict:
    now = datetime.now(ZoneInfo("Europe/Rome"))
    return {
        "id": DOSSIER_ID,
        "title": "Condominio Dante — unità 8",
        "created_at": now.isoformat(timespec="seconds"),
        "unit": {
            "identifier": DOSSIER_ID,
            "municipality": "Ravenna",
            "municipality_code": "H199",
            "province": "RA",
            "section": "RA",
            "sheet": "103",
            "parcel": "1714",
            "subunit": "8",
            "type": "unità immobiliare urbana",
        },
        "source_references": [
            {"label": "Planimetria fornita", "filename": "floorplan.svg"},
            {"label": "Progetto Sweet Home 3D fornito", "filename": "flat.sh3d"},
        ],
        "surface_check": {
            "indoor_plan_m2": 75.53325,
            "outdoor_plan_m2": 8.5638,
            "total_plan_m2": 84.09,
            "cadastral_reference_m2": 95,
            "summary": (
                "La stima geometrica della planimetria non coincide con il dato di superficie "
                "riportato nei record catastali consultati."
            ),
            "caveat": (
                "Stima preliminare ricavata dai poligoni SVG: gli ambienti interni sommano "
                "75,53 m² e il balcone 8,56 m². Il confronto catastale di 95 m² esclude gli "
                "spazi esterni. Quattro etichette dimensionali nel disegno non coincidono con "
                "la geometria; verificare calibrazione e perimetri. Non è una certificazione "
                "della superficie commerciale o catastale."
            ),
        },
    }


async def run(dossier_id: str) -> dict:
    if dossier_id != DOSSIER_ID:
        raise ValueError(f"This initial seed is defined only for {DOSSIER_ID}")
    with tempfile.TemporaryDirectory(prefix="sister-unit-dossier-") as temp_dir:
        bundle_path = Path(temp_dir) / "Dante-8-viewer-bundle.zip"
        build_offline_bundle(bundle_path)
        result = await create_dossier(build_manifest(), build_sources(bundle_path))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", default=DOSSIER_ID, help="Cadastral dossier ID")
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.id))
    except (UnitDossierError, OSError, ValueError) as exc:
        print(f"Dossier creation failed: {exc}")
        return 2
    print(f"Created or verified /dossiers/{result['id']}")
    print(f"Stored files: {len(result['files'])}")
    for item in result["files"]:
        print(f"- {item['id']}: {item['filename']} ({item['size_bytes']} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

