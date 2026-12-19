"""Regressions seen on the 2026-12-19 production deploy (docs/design_quality_audit_2026-12-19.md)."""

import logging

from fastapi.testclient import TestClient

from sister import database, web
from sister import main as main_module

_OVERVIEW = {
    "subjects": 2,
    "with_visura": 1,
    "with_live_burdens": 0,
    "buildings": 3,
    "land": 1,
    "value_share": 123456.0,
    "widest": {"name": "", "fiscal_code": "", "provinces": "", "birth_place": ""},
    "max": {},
}


def test_subject_archives_render_through_the_app(monkeypatch):
    """SISTER's own subject_index.html called it_money() as a function; only the filter exists, so /persons/ was a 500."""

    async def _overview(kind, allowed_codes=None, tag_owners=None):
        return dict(_OVERVIEW)

    async def _tags(kind, allowed_codes=None, tag_owners=None):
        return []

    monkeypatch.setattr(database, "subject_overview", _overview)
    monkeypatch.setattr(database, "list_subject_tags", _tags)
    client = TestClient(main_module.app, raise_server_exceptions=False)
    for route in ("/persons/", "/companies/"):
        response = client.get(route, headers={"accept": "text/html"})
        assert response.status_code == 200, (route, response.text[:300])
        assert "123.456" in response.text


def test_health_of_a_web_only_deployment_is_ready_when_the_database_answers(monkeypatch):
    """Cloud Run has no SISTER browser service by design: /health was a permanent 503 there."""

    async def _counts():
        return {"total": 0}

    monkeypatch.setattr(main_module, "visura_service", None)
    monkeypatch.setattr(main_module, "count_responses", _counts)
    response = TestClient(main_module.app).get("/health", headers={"accept": "application/json"})
    assert response.status_code == 200
    assert response.json()["status"] in {"ok", "web_only"}


def test_health_of_a_web_only_deployment_is_unavailable_without_the_database(monkeypatch):
    async def _counts():
        raise OSError("database down")

    monkeypatch.setattr(main_module, "visura_service", None)
    monkeypatch.setattr(main_module, "count_responses", _counts)
    response = TestClient(main_module.app).get("/health", headers={"accept": "application/json"})
    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"


def test_tracebacks_do_not_log_local_variables_by_default():
    """Locals copied personal data into the logs and took 53 s to format for one template error."""
    from rich.logging import RichHandler

    handlers = [h for h in logging.getLogger().handlers + main_module.log_handlers if isinstance(h, RichHandler)]
    assert handlers
    assert not any(h.tracebacks_show_locals for h in handlers)


def test_subject_archive_helpers_are_still_where_the_route_imports_them():
    assert callable(web._render_subject_index)
