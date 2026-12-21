"""Backfill the document table from /data/aecs4u.it/sister/reports/ using rename_map.json.

For each file in the rename_map old_to_new:
  - Parses the file (P7M/XML via _parse_visura_xml, PDF via filename convention)
  - Derives structured fields from the new meaningful filename
  - Inserts a row into document (skips duplicates by file name)

Usage:
    uv run python scripts/one_off/backfill_reports.py [--dry-run]
"""

import asyncio
import json
import re
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
from sister.environment import load_environment  # noqa: E402

load_environment()

REPORTS_DIR = Path("/data/aecs4u.it/sister/reports")
RENAME_MAP_PATH = REPORTS_DIR / "rename_map.json"

# Map new-name prefix → (document_type, tipo_catasto)
_TYPE_MAP = {
    "vs_att": ("visura_soggetto", "E"),
    "vs_sto": ("visura_soggetto", "E"),
    "vs_sin": ("visura_soggetto", "E"),
    "vi_att_fab": ("visura_fabbricati", "F"),
    "vi_att_ter": ("visura_terreni", "T"),
    "vi_sto": ("visura_storica", "F"),
    "elenco_fab": ("elenco_immobili", "F"),
    "el_sub": ("elenco_subalterni", "F"),
    "planimetria_elab": ("elaborato_planimetrico", "F"),
    "planimetria": ("planimetria", "F"),
    "epa": ("epa", "F"),
}

# Immobile pattern: <tipo>_<PROV>[_SEZ]_FG<n>_PT<n>[_SUB...].<ext>
# e.g. vi_att_fab_RA_FG104_PT2154_SUB1_4.pdf
#      vi_att_fab_RA_SAVIO_FG002_PT246.pdf  (SAVIO = sezione)
_RE_IMMOBILE = re.compile(
    r"^(?P<tipo>[a-z_]+)"
    r"_(?P<prov>[A-Z]{2})"
    r"(?:_(?P<sez>[A-Z]+(?:[A-Z0-9]*)))?"  # optional sezione (alpha only, before FG)
    r"_FG(?P<foglio>\d+)"
    r"_PT(?P<particella>\d+)"
    r"(?P<sub>(?:_SUB[\d_]+)?)?"
    r"\.\w+$"
)

# Soggetto pattern: <tipo>_<COGNOME>_<Nome>_<CF>[_PROV].<ext>
# e.g. vs_att_COGNOME_Nome_CF.pdf
#      vs_sin_COGNOME_Nome_CF_RA.pdf
_RE_SOGGETTO = re.compile(
    r"^(?P<tipo>[a-z_]+)"
    r"_(?P<cognome>[A-Z][A-Z0-9]*(?:_[A-Z][A-Z0-9]*)*)"
    r"_(?P<nome>[A-Z][a-z]+(?:[A-Z][a-z]+)*)"
    r"_(?P<cf>[A-Z0-9]{16})"
    r"(?:_(?P<prov>[A-Z]{2}))?"
    r"\.\w+$"
)


def _parse_new_name(new_name: str) -> dict:
    """Extract structured fields from the new meaningful filename."""
    stem = Path(new_name).stem
    ext = Path(new_name).suffix.lower()
    result: dict = {"file_format": ext.lstrip(".").upper()}

    # Identify tipo prefix
    tipo_key = next((k for k in _TYPE_MAP if stem.startswith(k + "_")), None)
    if tipo_key:
        doc_type, tipo_catasto = _TYPE_MAP[tipo_key]
        result["document_type"] = doc_type
        result["tipo_catasto"] = tipo_catasto
        result["oggetto"] = new_name
    else:
        result["document_type"] = "visura"
        result["tipo_catasto"] = ""
        result["oggetto"] = new_name

    if ext == ".dat":
        result["document_type"] = "elenco_immobili"
        result["tipo_catasto"] = ""

    # Try immobile pattern
    m = _RE_IMMOBILE.match(new_name)
    if m:
        result["provincia"] = m.group("prov") or ""
        sez = m.group("sez") or ""
        # Distinguish sezione from a comune abbreviation: sezione is 1-2 alpha chars
        # SAVIO is a comune (locality), single/double alpha sezione e.g. "A", "RA"
        if sez and len(sez) <= 2 and sez.isalpha():
            result["sezione_urbana"] = sez
        elif sez:
            result["comune"] = sez.title()  # e.g. SAVIO → Savio
        result["foglio"] = m.group("foglio").lstrip("0") or m.group("foglio")
        result["particella"] = m.group("particella").lstrip("0") or m.group("particella")
        sub_raw = (m.group("sub") or "").lstrip("_SUB").replace("_", "/")
        result["subalterno"] = sub_raw
        return result

    # Try soggetto pattern
    m = _re_soggetto_match(stem)
    if m:
        result["oggetto"] = f"{m['cognome']} {m['nome']} ({m['cf']})"
        result["provincia"] = m.get("prov") or ""
        return result

    return result


def _re_soggetto_match(stem: str) -> dict | None:
    """Extract soggetto fields from a stem like vs_att_COGNOME_Nome_CF."""
    # Try the standard pattern first
    m = _RE_SOGGETTO.match(stem + ".pdf")
    if m:
        return m.groupdict()
    # Fallback: anything after the tipo_ prefix is the soggetto identifier
    for tipo_key in _TYPE_MAP:
        if stem.startswith(tipo_key + "_"):
            rest = stem[len(tipo_key) + 1 :]
            return {"cognome": rest, "nome": "", "cf": "", "prov": ""}
    return None


async def run(dry_run: bool = False):
    from sqlalchemy import select

    from sister.database import _get_session_factory, init_db
    from sister.db_models import Document, DocumentContent
    from sister.reference import clean, ensure_lookup, get_or_create_cadastral_unit
    from sister.result_parsers import parse_it_datetime
    from sister.utils import _parse_visura_xml

    await init_db()
    session_factory = _get_session_factory()

    rename_map = json.loads(RENAME_MAP_PATH.read_text())
    old_to_new: dict[str, str] = rename_map["old_to_new"]

    # Pre-fetch the stored file names to avoid duplicates
    async with session_factory() as session:
        existing = set((await session.execute(select(Document.file_name))).scalars().all())

    inserted = 0
    skipped = 0

    for old_name, new_name in old_to_new.items():
        file_path = REPORTS_DIR / old_name
        if not file_path.exists():
            print(f"  MISSING  {old_name}")
            continue

        abs_path = str(file_path.resolve())
        if old_name in existing:
            print(f"  EXISTS   {old_name}")
            skipped += 1
            continue

        # Parse structured fields from new filename
        fields = _parse_new_name(new_name)
        fields["filename"] = old_name
        fields["file_path"] = abs_path
        fields["file_size"] = file_path.stat().st_size
        fields["richiesta_del"] = datetime.fromtimestamp(file_path.stat().st_mtime).strftime("%Y-%m-%d")

        # For P7M/XML: parse XML content and override filename heuristics
        xml_data: dict | None = None
        ext = file_path.suffix.lower()
        if ext in (".p7m", ".xml"):
            xml_data = _parse_visura_xml(abs_path)
            if xml_data:
                for key in (
                    "provincia",
                    "comune",
                    "foglio",
                    "particella",
                    "subalterno",
                    "sezione_urbana",
                    "tipo_catasto",
                    "document_type",
                ):
                    if xml_data.get(key):
                        fields[key] = xml_data[key]
                fields["xml_content"] = xml_data.get("xml_content", "")

        doc = Document(
            document_type=fields.get("document_type", "visura"),
            file_format=fields.get("file_format", ext.lstrip(".").upper()),
            file_name=fields["filename"],  # the database keeps the name only; the directory is configuration
            file_size=fields.get("file_size"),
            subject_text=fields.get("oggetto") or new_name,
            requested_at=parse_it_datetime(fields.get("richiesta_del")),
        )

        action = "DRY-RUN" if dry_run else "INSERT "
        print(f"  {action}  {old_name:45s} → {new_name}")
        print(
            f"           type={doc.document_type} prov={fields.get('provincia', '')} "
            f"FG={fields.get('foglio', '')} PT={fields.get('particella', '')} sub={fields.get('subalterno', '')}"
        )

        if not dry_run:
            async with session_factory() as session:
                await ensure_lookup(session, "document_type", doc.document_type)
                has_location = fields.get("foglio") or fields.get("xml_content")
                if has_location:
                    doc.cadastral_unit_id = await get_or_create_cadastral_unit(
                        session,
                        cadastre_type=fields.get("tipo_catasto"),
                        province=fields.get("provincia"),
                        municipality=fields.get("comune"),
                        sheet=fields.get("foglio"),
                        parcel=fields.get("particella"),
                        subunit=fields.get("subalterno"),
                        section=fields.get("sezione_urbana"),
                    )
                doc.file_format = clean(str(doc.file_format or "").upper())
                session.add(doc)
                await session.flush()  # get doc.id
                if fields.get("xml_content"):
                    session.add(DocumentContent(document_id=doc.id, content=fields["xml_content"]))

                await session.commit()
            inserted += 1

    print(f"\nDone: {inserted} inserted, {skipped} skipped (already in DB)")


if __name__ == "__main__":
    dry_run = "--dry-run" in sys.argv
    asyncio.run(run(dry_run=dry_run))
