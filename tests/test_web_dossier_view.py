"""The /dossiers/view page opens a dossier JSON (it used to crash on an undefined ``_json``)."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

FIXTURE = Path(__file__).parent / "fixtures" / "single_step" / "elenco" / "success.json"


def test_dossier_view_renders_a_stored_response(main_module, monkeypatch, tmp_path):
    monkeypatch.setenv("SISTER_DOSSIERS_BASE", str(tmp_path))
    (tmp_path / "elenco_fixture.json").write_text(
        json.dumps(json.loads(FIXTURE.read_text(encoding="utf-8"))["response"]), encoding="utf-8"
    )
    response = TestClient(main_module.app).get("/dossiers/view/elenco_fixture.json")
    assert response.status_code == 200, response.text[:300]
    assert "elenco_fixture.json" in response.text


def test_dossier_view_reports_invalid_json_instead_of_failing(main_module, monkeypatch, tmp_path):
    monkeypatch.setenv("SISTER_DOSSIERS_BASE", str(tmp_path))
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    response = TestClient(main_module.app).get("/dossiers/view/broken.json")
    assert response.status_code == 200
    assert "broken.json" in response.text


def test_dossier_view_rejects_path_traversal(main_module, monkeypatch, tmp_path):
    monkeypatch.setenv("SISTER_DOSSIERS_BASE", str(tmp_path))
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
