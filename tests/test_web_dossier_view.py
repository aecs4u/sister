"""The /dossiers/view page opens a dossier JSON (it used to crash on an undefined ``_json``)."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

FIXTURE = Path(__file__).parent / "fixtures" / "single_step" / "elenco" / "success.json"


def test_dossier_view_renders_a_stored_response(main_module, monkeypatch, tmp_path):
    monkeypatch.setenv("DOSSIERS_BASE", str(tmp_path))
    (tmp_path / "elenco_fixture.json").write_text(
        json.dumps(json.loads(FIXTURE.read_text(encoding="utf-8"))["response"]), encoding="utf-8"
    )
    response = TestClient(main_module.app).get("/dossiers/view/elenco_fixture.json")
    assert response.status_code == 200, response.text[:300]
    assert "elenco_fixture.json" in response.text


def test_dossier_view_reports_invalid_json_instead_of_failing(main_module, monkeypatch, tmp_path):
    monkeypatch.setenv("DOSSIERS_BASE", str(tmp_path))
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    response = TestClient(main_module.app).get("/dossiers/view/broken.json")
    assert response.status_code == 200
    assert "broken.json" in response.text


def test_dossier_view_rejects_path_traversal(main_module, monkeypatch, tmp_path):
    monkeypatch.setenv("DOSSIERS_BASE", str(tmp_path))
    assert TestClient(main_module.app).get("/dossiers/view/..%2f..%2fetc%2fpasswd").status_code in (403, 404)


def test_unit_dossier_links_its_pdf_report(main_module, monkeypatch, tmp_path):
    """A manifest entry of category "report" gets a header button and opens inline as PDF."""
    dossier_id = "RA_FG1_PT2_SUB3"
    folder = tmp_path / dossier_id
    folder.mkdir()
    (folder / "report.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    manifest = {
        "schema_version": 1,
        "id": dossier_id,
        "title": "Prova",
        "unit": {"municipality": "Ravenna", "province": "RA"},
        "files": [
            {
                "id": "report-pdf",
                "file": "report.pdf",
                "name": "Report (PDF)",
                "content_type": "application/pdf",
                "category": "report",
                "description": "Valutazione",
                "report_label": "Report cambio d’uso",
            }
        ],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", str(tmp_path))
    client = TestClient(main_module.app)

    page = client.get(f"/dossiers/{dossier_id}")
    assert page.status_code == 200, page.text[:300]
    assert f'href="/dossiers/{dossier_id}/files/report-pdf?inline=true"' in page.text
    assert "Report cambio d’uso" in page.text

    pdf = client.get(f"/dossiers/{dossier_id}/files/report-pdf?inline=true")
    assert pdf.status_code == 200
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"].startswith("inline")


# --- per-user visibility (non-admins see only their own dossiers) -------------------------------------------


def _scope(document_ids=(), units=(), subject_codes=()):
    from sister import web

    return web._DossierScope(set(document_ids), list(units), set(subject_codes))


_UNIT = {"id": "H199_FG10_PT20_SUB3", "unit": {"municipality": "Ravenna", "sheet": "10", "parcel": "20"}}


def _entry(**params):
    labels = {"cf": "CF / P.IVA", "comune": "Comune", "foglio": "Foglio", "particella": "Particella"}
    return {"request_params": [{"k": labels[key], "v": value} for key, value in params.items()]}


def test_dossier_entry_visibility_follows_subject_grants_and_purchased_parcels():
    from sister import web

    scope = _scope(document_ids={7}, units=[_UNIT], subject_codes={"RSSMRA80A01H501U"})
    assert web._dossier_entry_visible(_entry(cf="rssmra80a01h501u"), scope)
    assert not web._dossier_entry_visible(_entry(cf="BNCLRA70A41H501X"), scope)
    assert web._dossier_entry_visible(_entry(comune="RAVENNA", foglio="10", particella="20"), scope)
    assert web._dossier_entry_visible(_entry(comune="H199", foglio="10", particella="20"), scope)
    assert not web._dossier_entry_visible(_entry(comune="Ravenna", foglio="10", particella="21"), scope)
    assert not web._dossier_entry_visible({}, scope)
    assert web._dossier_entry_visible({}, None)  # admin


def test_unit_dossier_files_keep_only_purchased_documents_for_non_admins():
    from sister import web

    files = [{"id": "database-document-7"}, {"id": "database-document-8"}, {"id": "report-pdf"}]
    assert web._unit_dossier_files_for(_scope(document_ids={7}), files) == [{"id": "database-document-7"}]
    assert web._unit_dossier_files_for(None, files) == files


def test_non_admin_dossier_hub_hides_other_users_dossiers(main_module, monkeypatch, tmp_path):
    from sister import web

    monkeypatch.setenv("DOSSIERS_BASE", str(tmp_path))
    (tmp_path / "elenco_fixture.json").write_text(
        json.dumps(json.loads(FIXTURE.read_text(encoding="utf-8"))["response"]), encoding="utf-8"
    )

    async def no_access(_user):
        return _scope()

    monkeypatch.setattr(web, "_dossier_scope", no_access)
    client = TestClient(main_module.app)
    index = client.get("/dossiers")
    assert index.status_code == 200
    assert "elenco_fixture.json" not in index.text
    assert client.get("/dossiers/view/elenco_fixture.json").status_code == 404
    assert client.get("/dossiers/elenco_fixture.json").status_code == 404
    assert client.get("/dossiers/RA_FG1_PT2_SUB3").status_code == 404
    assert client.get("/dossiers/RA_FG1_PT2_SUB3/files/report-pdf").status_code == 404


def test_non_admin_dossier_hub_lists_own_unit_dossiers(main_module, monkeypatch, tmp_path):
    from sister import web

    monkeypatch.setenv("DOSSIERS_BASE", str(tmp_path))

    async def own_unit(_user):
        return _scope(
            document_ids={7}, units=[{**_UNIT, "title": "Ravenna · Foglio 10 · Particella 20", "file_count": 1}]
        )

    monkeypatch.setattr(web, "_dossier_scope", own_unit)
    index = TestClient(main_module.app).get("/dossiers")
    assert index.status_code == 200
    assert "/dossiers/H199_FG10_PT20_SUB3" in index.text
