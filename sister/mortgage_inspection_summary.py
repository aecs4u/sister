"""Project Ocular ``elenco_sintetico`` extractions into normalized mortgage tables."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import delete, func
from sqlmodel import select

from .db_models import (
    DocumentExtractionPayload,
    MortgageInspectionSummary,
    MortgageInspectionSummaryFormality,
    MortgageInspectionSummarySubject,
    MortgageInspectionSummarySuccessiveFormality,
    MortgageInspectionSummaryUpdatePeriod,
    Subject,
)
from .result_parsers import parse_it_date

logger = logging.getLogger(__name__)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    result = str(value).strip()
    return result or None


async def _subject_id(session, fiscal_code: Any) -> int | None:
    code = _text(fiscal_code)
    if not code:
        return None
    return (
        await session.execute(
            select(Subject.id).where(func.upper(func.trim(Subject.fiscal_code)) == code.upper()).limit(1)
        )
    ).scalar_one_or_none()


async def project_inspection_summary_data(session, extraction_id: int, data: dict[str, Any]) -> dict[str, int]:
    """Replace the normalized summary projection for one extraction, retaining its original JSON payload."""
    summary_data = data.get("elenco_sintetico")
    if not isinstance(summary_data, dict):
        existing = await session.get(MortgageInspectionSummary, extraction_id)
        if existing is not None:
            await session.delete(existing)
            await session.flush()
        return {"subjects": 0, "periods": 0, "formalities": 0, "successive_formalities": 0}

    existing = await session.get(MortgageInspectionSummary, extraction_id)
    criteria = (summary_data.get("dati_richiesta") or {}).get("persona_fisica") or {}
    request_subject = criteria.get("soggetto") or {}
    restrictions = (criteria.get("restrizioni") or {}).get("dati_formalita") or {}
    request_code = _text(request_subject.get("codice_fiscale"))
    fields = {
        "office_code": _text(summary_data.get("codice_ufficio")),
        "office_description": _text(summary_data.get("descrizione_ufficio")),
        "requested_at": parse_it_date(summary_data.get("data_richiesta")),
        "executed_at": parse_it_date(summary_data.get("data_esecuzione")),
        "outcome": _text(summary_data.get("esito")),
        "list_identifier": _text(summary_data.get("identificativo_elenco")),
        "repertory_volume_info": _text(summary_data.get("informazioni_volumi_repertori")),
        "motivation": _text(summary_data.get("motivazione")),
        "request_subject_id": await _subject_id(session, request_code),
        "request_subject_fiscal_code": request_code,
        "request_subject_surname": _text(request_subject.get("cognome")),
        "request_subject_name": _text(request_subject.get("nome")),
        "request_subject_birth_date": parse_it_date(request_subject.get("data_nascita")),
        "request_subject_comune": _text(request_subject.get("comune")),
        "request_subject_province": _text(request_subject.get("provincia")),
        "request_subject_sex": _text(request_subject.get("sesso")),
        "request_subject_omocodici": _text(criteria.get("omocodici")),
        "restriction_date_from": parse_it_date(restrictions.get("data_dal")),
        "restriction_date_to": parse_it_date(restrictions.get("data_al")),
        "restriction_transcriptions": _text(restrictions.get("trascrizioni")),
        "restriction_registrations": _text(restrictions.get("iscrizioni")),
        "restriction_annotations": _text(restrictions.get("annotazioni")),
        "exclude_cancelled_mortgages": _text(restrictions.get("esclusione_ipoteche_cancellate")),
        "exclude_unrenewed_transcriptions": _text(restrictions.get("esclusione_trascrizioni_non_rinnovate")),
    }
    if existing is None:
        existing = MortgageInspectionSummary(extraction_id=extraction_id)
    for key, value in fields.items():
        setattr(existing, key, value)
    session.add(existing)
    await session.flush()

    formality_ids = select(MortgageInspectionSummaryFormality.id).where(
        MortgageInspectionSummaryFormality.extraction_id == extraction_id
    )
    await session.execute(
        delete(MortgageInspectionSummarySuccessiveFormality).where(
            MortgageInspectionSummarySuccessiveFormality.formality_id.in_(formality_ids)
        )
    )
    await session.execute(
        delete(MortgageInspectionSummaryFormality).where(
            MortgageInspectionSummaryFormality.extraction_id == extraction_id
        )
    )
    await session.execute(
        delete(MortgageInspectionSummaryUpdatePeriod).where(
            MortgageInspectionSummaryUpdatePeriod.extraction_id == extraction_id
        )
    )
    await session.execute(
        delete(MortgageInspectionSummarySubject).where(
            MortgageInspectionSummarySubject.extraction_id == extraction_id
        )
    )

    subjects = 0
    for ordinal, item in enumerate(summary_data.get("soggetti_immobili_selezionati") or [], start=1):
        if not isinstance(item, dict):
            continue
        code = _text(item.get("codice_fiscale"))
        session.add(
            MortgageInspectionSummarySubject(
                extraction_id=extraction_id,
                ordinal=ordinal,
                subject_id=await _subject_id(session, code),
                fiscal_code=code,
                surname=_text(item.get("cognome")),
                name=_text(item.get("nome")),
                birth_date=parse_it_date(item.get("data_nascita")),
                comune=_text(item.get("comune")),
                province=_text(item.get("provincia")),
                sex=_text(item.get("sesso")),
                national_comune_code=_text(item.get("codice_nazionale_comune")),
            )
        )
        subjects += 1

    periods = 0
    for ordinal, item in enumerate(summary_data.get("situazioni_aggiornamento") or [], start=1):
        if not isinstance(item, dict):
            continue
        session.add(
            MortgageInspectionSummaryUpdatePeriod(
                extraction_id=extraction_id,
                ordinal=ordinal,
                date_from=parse_it_date(item.get("data_dal")),
                date_to=parse_it_date(item.get("data_al")),
                description=_text(item.get("descrizione")),
                additional_information=_text(item.get("informazioni_aggiuntive")),
            )
        )
        periods += 1

    formalities = 0
    successive_count = 0
    for category_ordinal, category in enumerate(summary_data.get("elenchi_formalita") or [], start=1):
        if not isinstance(category, dict):
            continue
        category_description = _text(category.get("descrizione"))
        for ordinal, item in enumerate(category.get("documenti_ipotecari") or [], start=1):
            if not isinstance(item, dict):
                continue
            property_location = item.get("ubicazione_immobili") or {}
            if not isinstance(property_location, dict):
                property_location = {}
            row = MortgageInspectionSummaryFormality(
                extraction_id=extraction_id,
                category_ordinal=category_ordinal,
                category_description=category_description,
                ordinal=ordinal,
                formality_date=parse_it_date(item.get("data")),
                title_date=parse_it_date(item.get("data_titolo")),
                act_code=_text(item.get("codice_atto")),
                description=_text(item.get("descrizione")),
                public_official=_text(item.get("denominazione_pubblico_ufficiale")),
                public_official_type=_text(item.get("tipo_pubblico_ufficiale")),
                public_official_qualification=_text(item.get("tipo_qualifica")),
                qualification=_text(item.get("qualifica")),
                repertory=_text(item.get("repertorio")),
                cancellation_flag=_text(item.get("flag_cancellazione")),
                related_documents_flag=_text(item.get("flag_documenti_correlati")),
                registro_generale=_text(item.get("numero_registro_generale")),
                registro_particolare=_text(item.get("numero_registro_particolare")),
                registro_particolare_bis=_text(item.get("numero_registro_particolare_bis")),
                provenance=_text(item.get("provenienza")),
                act_species=_text(item.get("specie_atto")),
                note_type=_text(item.get("tipo_nota")),
                reference_year=_text(item.get("riferimento_anno")),
                reference_registro_particolare=_text(item.get("riferimento_numero_registro_particolare")),
                reference_note_type=_text(item.get("riferimento_tipo_nota")),
                property_comune_code=_text(property_location.get("codice_comune")),
                property_location=_text(property_location.get("descrizione")),
            )
            session.add(row)
            await session.flush()
            formalities += 1
            for sub_ordinal, successor in enumerate(item.get("formalita_successive") or [], start=1):
                if not isinstance(successor, dict):
                    continue
                session.add(
                    MortgageInspectionSummarySuccessiveFormality(
                        formality_id=row.id,
                        ordinal=sub_ordinal,
                        year=_text(successor.get("anno")),
                        act_code=_text(successor.get("codice_atto")),
                        formality_date=parse_it_date(successor.get("data")),
                        description=_text(successor.get("descrizione")),
                        additional_information=_text(successor.get("informazioni_aggiuntive")),
                        registro_particolare=_text(successor.get("numero_registro_particolare")),
                        registro_particolare_bis=_text(successor.get("numero_registro_particolare_bis")),
                        note_type=_text(successor.get("tipo_nota")),
                    )
                )
                successive_count += 1

    return {
        "subjects": subjects,
        "periods": periods,
        "formalities": formalities,
        "successive_formalities": successive_count,
    }


async def backfill_inspection_summaries(
    *, force: bool = False, limit: int | None = None, extraction_ids: list[int] | None = None, dry_run: bool = False
) -> dict[str, int]:
    """Project stored Ocular summary payloads without changing their extraction provenance or raw JSON."""
    from .database import _get_session_factory

    stats = {
        "candidates": 0,
        "projected": 0,
        "failed": 0,
        "subjects": 0,
        "periods": 0,
        "formalities": 0,
        "successive_formalities": 0,
    }
    session_factory = _get_session_factory()
    async with session_factory() as session:
        statement = select(DocumentExtractionPayload.extraction_id, DocumentExtractionPayload.structured_data).order_by(
            DocumentExtractionPayload.extraction_id
        ).where(DocumentExtractionPayload.structured_data.has_key("elenco_sintetico"))
        if extraction_ids:
            statement = statement.where(DocumentExtractionPayload.extraction_id.in_(extraction_ids))
        existing_ids = set((await session.execute(select(MortgageInspectionSummary.extraction_id))).scalars().all())
        rows = [
            (int(extraction_id), payload)
            for extraction_id, payload in (await session.execute(statement)).all()
            if isinstance(payload, dict)
            and isinstance(payload.get("elenco_sintetico"), dict)
            and (force or int(extraction_id) not in existing_ids)
        ]
    if limit:
        rows = rows[: max(0, int(limit))]
    stats["candidates"] = len(rows)
    if dry_run:
        stats["projected"] = len(rows)
        for _, payload in rows:
            summary_data = payload.get("elenco_sintetico") or {}
            stats["subjects"] += sum(
                isinstance(item, dict)
                for item in summary_data.get("soggetti_immobili_selezionati") or []
            )
            stats["periods"] += sum(
                isinstance(item, dict) for item in summary_data.get("situazioni_aggiornamento") or []
            )
            for category in summary_data.get("elenchi_formalita") or []:
                if not isinstance(category, dict):
                    continue
                for item in category.get("documenti_ipotecari") or []:
                    if not isinstance(item, dict):
                        continue
                    stats["formalities"] += 1
                    stats["successive_formalities"] += sum(
                        isinstance(successor, dict) for successor in item.get("formalita_successive") or []
                    )
        return stats

    for extraction_id, payload in rows:
        try:
            async with session_factory() as session:
                counts = await project_inspection_summary_data(session, extraction_id, payload)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - one malformed summary must not stop other documents
            logger.warning("Mortgage inspection summary %s not projected: %s", extraction_id, exc)
            stats["failed"] += 1
            continue
        stats["projected"] += 1
        for key, count in counts.items():
            stats[key] += count
    return stats
