"""FastAPI route handler functions for sister.

These are plain async functions that accept their dependencies as arguments.
They are registered with FastAPI decorators in main.py.
"""

import logging
from typing import Optional
from uuid import uuid4

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from .database import count_responses, find_responses
from .models import (
    CaptchaRequired,
    ElencoImmobiliInput,
    ElencoImmobiliRequest,
    GenericSisterRequest,
    IspezioneIpotecariaInput,
    IspezioneIpotecariaRequest,
    QueueFullError,
    SezioniExtractionRequest,
    SubmitResult,
    VisuraInput,
    VisuraIntestatiInput,
    VisuraIntestatiRequest,
    VisuraPersonaGiuridicaInput,
    VisuraPersonaGiuridicaRequest,
    VisuraRequest,
    VisuraSoggettoInput,
    VisuraSoggettoRequest,
)
from .services import VisuraService

logger = logging.getLogger("sister")


def _response_status(response) -> str:
    """Poll status for a stored response: completed, error, or needs_human (a CAPTCHA nobody solved).

    A CAPTCHA timeout can arrive either as a failed response (marker in ``error``) or as a successful extraction
    whose document request is still pending (``data["needs_human"]``).
    """
    if not response.success:
        return "needs_human" if (response.error or "").startswith(CaptchaRequired.MARKER) else "error"
    data = response.data
    return "needs_human" if isinstance(data, dict) and data.get("needs_human") else "completed"


def _submit_result_to_response(results: list, tipos_catasto: list, message: str):
    """Convert SubmitResult list to JSONResponse, handling cached results."""
    any_cached = any(isinstance(r, SubmitResult) and r.cached for r in results)
    request_ids = []
    cached_data = []
    for r in results:
        if isinstance(r, SubmitResult):
            request_ids.append(r.request_id)
            if r.cached and r.response:
                cached_data.append(
                    {
                        "request_id": r.request_id,
                        "tipo_catasto": r.response.cadastre_type,
                        "status": _response_status(r.response),
                        "data": r.response.data,
                        "error": r.response.error,
                        "stale": r.stale,
                    }
                )
        elif isinstance(r, str):
            request_ids.append(r)

    resp: dict = {
        "request_ids": request_ids,
        "tipos_catasto": tipos_catasto,
        "status": "cached" if any_cached and len(cached_data) == len(results) else "queued",
        "message": message,
    }
    if cached_data:
        resp["cached_results"] = cached_data
    resp["stale"] = any(item["stale"] for item in cached_data)
    return JSONResponse(resp)


def _cached_answer_meta(result: SubmitResult) -> dict:
    """When a cached answer was given and whether it is stale (older than the cache window, returned only because the
    client sent ``reuse_previous``): the CLI and the batch engine ask before downloading again only when ``stale`` is set.
    """
    resp = result.response
    return {
        "error": resp.error,
        "timestamp": resp.timestamp.isoformat() if resp.timestamp else None,
        "stale": bool(result.stale),
    }


def _cached_single_response(result, tipo_catasto: str):
    """JSONResponse for a single request answered from the cache, else None.

    The cached answer lives under the id of the original request, so that id (not the freshly generated one,
    which is never stored) is what the client has to poll.
    """
    if not (isinstance(result, SubmitResult) and result.cached and result.response):
        return None
    resp = result.response
    return JSONResponse(
        {
            "request_id": result.request_id,
            "tipo_catasto": tipo_catasto,
            "status": _response_status(resp),
            "data": resp.data,
            "error": resp.error,
            "timestamp": resp.timestamp.isoformat() if resp.timestamp else None,
            "stale": result.stale,
        }
    )


async def richiedi_visura(request: VisuraInput, service: VisuraService, force: bool = False):
    """Richiede una visura catastale fornendo direttamente i dati catastali"""
    try:
        section = None if request.section == "_" else request.section

        tipos_catasto = [request.cadastre_type] if request.cadastre_type else ["T", "F"]
        visura_requests = []
        for tipo_catasto in tipos_catasto:
            request_id = f"req_{tipo_catasto}_{uuid4().hex}"
            visura_requests.append(
                VisuraRequest(
                    request_id=request_id,
                    form_fields=request.form_fields,
                    cadastre_type=tipo_catasto,
                    province=request.province,
                    municipality=request.municipality,
                    section=section,
                    urban_section=request.urban_section,
                    sheet=request.sheet,
                    parcel=request.parcel,
                    subunit=request.subunit,
                )
            )
        results = await service.add_requests_batch(visura_requests, force=force)

        return _submit_result_to_response(
            results,
            tipos_catasto,
            f"Richieste per {request.municipality} F.{request.sheet} P.{request.parcel}",
        )

    except HTTPException:
        raise
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Errore nella richiesta visura: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def ottieni_visura(request_id: str, service: VisuraService):
    """Ottiene il risultato di una visura"""
    try:
        response = await service.get_response(request_id)

        if response is None:
            request_state = service.get_request_state(request_id)

            if request_state == "processing":
                return JSONResponse(
                    {"request_id": request_id, "status": "processing", "message": "Richiesta in elaborazione"}
                )

            if request_state == "expired":
                return JSONResponse(
                    {
                        "request_id": request_id,
                        "status": "expired",
                        "message": "Risultato non più disponibile (cache scaduta)",
                    },
                    status_code=410,
                )

            raise HTTPException(status_code=404, detail="request_id non trovato")

        return JSONResponse(
            {
                "request_id": request_id,
                "tipo_catasto": response.cadastre_type,
                "status": _response_status(response),
                "data": response.data,
                "error": response.error,
                "timestamp": response.timestamp.isoformat(),
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Errore nell'ottenere visura: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def richiedi_intestati_immobile(request: VisuraIntestatiInput, service: VisuraService, force: bool = False):
    """Richiede gli intestati per un immobile specifico."""
    try:
        section = None if request.section == "_" else request.section
        tipo_catasto = request.cadastre_type or "T"

        request_id = f"intestati_{tipo_catasto}_{uuid4().hex}"

        intestati_request = VisuraIntestatiRequest(
            request_id=request_id,
            form_fields=request.form_fields,
            cadastre_type=tipo_catasto,
            province=request.province,
            municipality=request.municipality,
            sheet=request.sheet,
            parcel=request.parcel,
            subunit=request.subunit,
            section=section,
            urban_section=request.urban_section,
            request_documents=request.request_documents,
        )

        result = await service.add_intestati_request(intestati_request, force=force)

        if (cached := _cached_single_response(result, tipo_catasto)) is not None:
            return cached

        return JSONResponse(
            {
                "request_id": request_id,
                "tipo_catasto": tipo_catasto,
                "subalterno": request.subunit,
                "status": "queued",
                "message": f"Richiesta intestati aggiunta alla coda per {request.municipality} F.{request.sheet} P.{request.parcel}",
                "queue_position": service.request_queue.qsize(),
            }
        )

    except HTTPException:
        raise
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Errore nella richiesta intestati: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def health_check(service: VisuraService):
    """Controlla lo stato del servizio"""
    db_stats = await count_responses()
    from .web import optional_data_degradation_summary

    optional_data_degradations = optional_data_degradation_summary()
    auth_status = service.auth_status
    auth_ready = bool(service.auth_ready and auth_status.get("state") == "ready")
    return JSONResponse(
        {
            "status": "healthy" if auth_ready and not optional_data_degradations["active_components"] else "degraded",
            "auth": auth_status,
            "auth_ready": auth_ready,
            "authenticated": auth_ready and service.browser_manager.authenticated,
            "queue_size": service.request_queue.qsize(),
            "pending_requests": len(service.pending_request_ids),
            "cached_responses": len(service.response_store),
            "response_ttl_seconds": service.response_ttl_seconds,
            "response_max_items": service.response_max_items,
            "queue_max_size": service.queue_max_size,
            "response_cleanup_interval_seconds": service.response_cleanup_interval_seconds,
            "optional_data_degradations": optional_data_degradations,
            "database": db_stats,
        }
    )


async def visura_history(
    provincia: Optional[str] = None,
    comune: Optional[str] = None,
    foglio: Optional[str] = None,
    particella: Optional[str] = None,
    tipo_catasto: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    status: Optional[str] = None,
):
    """Cerca nello storico delle visure salvate nel database (``status``: completed, failed o pending)."""
    if status and status.lower() not in {"completed", "failed", "pending"}:
        raise HTTPException(status_code=422, detail="status deve essere completed, failed o pending")
    results = await find_responses(
        provincia=provincia,
        comune=comune,
        foglio=foglio,
        particella=particella,
        tipo_catasto=tipo_catasto,
        limit=min(limit, 200),
        offset=offset,
        status=status,
    )
    return JSONResponse({"count": len(results), "results": results})


async def graceful_shutdown_endpoint(service: VisuraService):
    """Effettua uno shutdown graceful del servizio"""
    try:
        logger.info("Shutdown graceful richiesto via API")
        await service.graceful_shutdown()
        return JSONResponse({"status": "success", "message": "Shutdown graceful completato"})
    except Exception as e:
        logger.error("Errore durante shutdown graceful via API: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def extract_sezioni(request: SezioniExtractionRequest, service: VisuraService):
    """Start a durable extraction job and return links to poll and control it."""
    try:
        job_id = str(uuid4())
        job = await service.start_section_extraction(job_id, request.cadastre_type, request.max_provinces)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return JSONResponse(
        jsonable_encoder(
            {
                **job,
                "status_url": f"/api/v1/sezioni/extract/{job_id}",
                "cancel_url": f"/api/v1/sezioni/extract/{job_id}/cancel",
                "resume_url": f"/api/v1/sezioni/extract/{job_id}/resume",
            }
        ),
        status_code=202,
    )


async def get_section_extraction(job_id: str):
    from .extraction_jobs import get_extraction_job

    job = await get_extraction_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Estrazione non trovata")
    return JSONResponse(jsonable_encoder(job))


async def list_section_extractions(limit: int = 50):
    from .extraction_jobs import list_extraction_jobs

    jobs = await list_extraction_jobs(limit=max(1, min(limit, 200)))
    return JSONResponse(jsonable_encoder({"count": len(jobs), "jobs": jobs}))


async def cancel_section_extraction(job_id: str, service: VisuraService):
    try:
        job = await service.cancel_section_extraction(job_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Estrazione non trovata")
    return JSONResponse(jsonable_encoder(job))


async def resume_section_extraction(job_id: str, service: VisuraService):
    try:
        job = await service.resume_section_extraction(job_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Estrazione non trovata")
    return JSONResponse(jsonable_encoder(job), status_code=202)


async def richiedi_visura_soggetto(request: VisuraSoggettoInput, service: VisuraService, force: bool = False):
    """Ricerca per soggetto (codice fiscale) — ambito nazionale o provinciale."""
    try:
        tipo_catasto = request.cadastre_type or "E"
        request_id = f"soggetto_{tipo_catasto}_{uuid4().hex}"

        soggetto_request = VisuraSoggettoRequest(
            request_id=request_id,
            form_fields=request.form_fields,
            fiscal_code=request.fiscal_code,
            cadastre_type=tipo_catasto,
            province=request.province,
        )

        result = await service.add_soggetto_request(soggetto_request, force=force)
        if (cached := _cached_single_response(result, tipo_catasto)) is not None:
            return cached

        return JSONResponse(
            {
                "request_id": request_id,
                "codice_fiscale": request.fiscal_code,
                "tipo_catasto": tipo_catasto,
                "provincia": request.province or "NAZIONALE",
                "status": "queued",
                "message": f"Ricerca soggetto {request.fiscal_code} aggiunta alla coda",
                "queue_position": service.request_queue.qsize(),
            }
        )

    except HTTPException:
        raise
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Errore nella richiesta soggetto: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def richiedi_visura_persona_giuridica(
    request: VisuraPersonaGiuridicaInput, service: VisuraService, force: bool = False
):
    """Ricerca per persona giuridica (P.IVA o denominazione)."""
    try:
        tipo_catasto = request.cadastre_type or "E"
        request_id = f"pnf_{tipo_catasto}_{uuid4().hex}"

        pnf_request = VisuraPersonaGiuridicaRequest(
            request_id=request_id,
            form_fields=request.form_fields,
            identifier=request.identifier,
            cadastre_type=tipo_catasto,
            province=request.province,
        )

        result = await service.add_persona_giuridica_request(pnf_request, force=force)
        if (cached := _cached_single_response(result, tipo_catasto)) is not None:
            return cached

        return JSONResponse(
            {
                "request_id": request_id,
                "identificativo": request.identifier,
                "tipo_catasto": tipo_catasto,
                "provincia": request.province or "NAZIONALE",
                "status": "queued",
                "message": f"Ricerca persona giuridica {request.identifier} aggiunta alla coda",
                "queue_position": service.request_queue.qsize(),
            }
        )

    except HTTPException:
        raise
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Errore nella richiesta PNF: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def richiedi_elenco_immobili(request: ElencoImmobiliInput, service: VisuraService, force: bool = False):
    """Elenco immobili per un comune."""
    try:
        tipo_catasto = request.cadastre_type or "T"
        request_id = f"eimm_{tipo_catasto}_{uuid4().hex}"

        eimm_request = ElencoImmobiliRequest(
            request_id=request_id,
            form_fields=request.form_fields,
            province=request.province,
            municipality=request.municipality,
            cadastre_type=tipo_catasto,
            sheet=request.sheet,
            section=request.section,
        )

        result = await service.add_elenco_immobili_request(eimm_request, force=force)
        if (cached := _cached_single_response(result, tipo_catasto)) is not None:
            return cached

        return JSONResponse(
            {
                "request_id": request_id,
                "provincia": request.province,
                "comune": request.municipality,
                "tipo_catasto": tipo_catasto,
                "status": "queued",
                "message": f"Elenco immobili per {request.municipality} aggiunto alla coda",
                "queue_position": service.request_queue.qsize(),
            }
        )

    except HTTPException:
        raise
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Errore nella richiesta elenco immobili: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def download_documents(service: VisuraService, since: str = "", skip_known: bool = False):
    """Download the available documents from the SISTER Richieste page.

    All of them by default; ``since=YYYY-MM-DD`` keeps the requests of that day onwards and ``skip_known=true``
    leaves out the ones whose document is already stored (the list holds the whole history).
    """
    try:
        documents = await service.download_richieste_documents(since=since, skip_known=skip_known)
        blocked_paid = getattr(documents, "blocked_paid", [])
        return JSONResponse(
            {
                "status": "partial" if blocked_paid else "completed",
                "total_documents": len(documents),
                "documents": [{k: v for k, v in d.items() if k != "parsed_data"} for d in documents],
                "blocked_paid": blocked_paid,
            }
        )
    except Exception as e:
        logger.error("Errore download documenti: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


async def richiedi_ispezione_ipotecaria(
    request: IspezioneIpotecariaInput,
    service: VisuraService,
    force: bool = False,
    reuse_cached: bool = False,
):
    """Submit an Ispezione Ipotecaria (paid inspection) request."""
    try:
        tipo_catasto = request.cadastre_type or "T"
        request_id = f"ipotecaria_{request.search_type}_{uuid4().hex}"

        ipotecaria_request = IspezioneIpotecariaRequest(
            request_id=request_id,
            search_type=request.search_type,
            province=request.province,
            municipality=request.municipality,
            cadastre_type=tipo_catasto,
            fiscal_code=request.fiscal_code,
            identifier=request.identifier,
            sheet=request.sheet,
            parcel=request.parcel,
            note_number=request.note_number,
            note_year=request.note_year,
            # The legacy endpoint is a preview-only path. Paid confirmation now requires the
            # dedicated flow and an authenticated admin session.
            auto_confirm=False,
        )

        result = await service.add_ispezione_ipotecaria_request(
            ipotecaria_request, force=force, reuse_cached=reuse_cached
        )

        if isinstance(result, SubmitResult) and result.cached and result.response:
            return JSONResponse(
                {
                    "request_id": result.request_id,
                    "tipo_ricerca": request.search_type,
                    "status": "cached",
                    "data": result.response.data,
                    **_cached_answer_meta(result),
                }
            )

        return JSONResponse(
            {
                "request_id": request_id,
                "tipo_ricerca": request.search_type,
                "provincia": request.province,
                "tipo_catasto": tipo_catasto,
                "auto_confirm": False,
                "paid_step": "accept",
                "status": "queued",
                "message": (
                    f"Anteprima ispezione ipotecaria ({request.search_type}) aggiunta alla coda; "
                    "la conferma a pagamento richiede la procedura admin dedicata"
                ),
                "queue_position": service.request_queue.qsize(),
            }
        )

    except HTTPException:
        raise
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Errore nella richiesta ispezione ipotecaria: %s", e)
        raise HTTPException(status_code=500, detail="Errore interno del server")


async def richiedi_generic_sister(
    search_type: str,
    provincia: str,
    service: VisuraService,
    comune: Optional[str] = None,
    tipo_catasto: str = "T",
    params: Optional[dict] = None,
    force: bool = False,
):
    """Generic handler for SISTER search types (IND, PART, NOTA, EM, EXPM, OOII, FID, ISP, ISPCART)."""
    try:
        request_id = f"{search_type}_{tipo_catasto}_{uuid4().hex}"

        request = GenericSisterRequest(
            request_id=request_id,
            search_type=search_type,
            province=provincia,
            municipality=comune,
            cadastre_type=tipo_catasto,
            params=params or {},
        )

        submit = await service.add_generic_request(request, force=force)

        if isinstance(submit, SubmitResult) and submit.cached and submit.response:
            return JSONResponse(
                {
                    "request_id": submit.request_id,
                    "search_type": search_type,
                    "status": "cached",
                    "data": submit.response.data,
                    **_cached_answer_meta(submit),
                }
            )

        return JSONResponse(
            {
                "request_id": request_id,
                "search_type": search_type,
                "provincia": provincia,
                "tipo_catasto": tipo_catasto,
                "status": "queued",
                "queue_position": service.request_queue.qsize(),
            }
        )

    except HTTPException:
        raise
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Errore nella richiesta %s: %s", search_type, e)
        raise HTTPException(status_code=500, detail="Errore interno del server")
