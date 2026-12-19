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


# --- lots: one dossier made of several units/parcels ----------------------------------------------------------


LOT_ID = "RA_FG101_PT2_LOT4"
_SUBS = ("RA_FG101_PT2_SUB62", "RA_FG101_PT2_SUB30", "RA_FG101_PT229", "RA_FG101_PT2_SUB99")


def _member(member_id, category, income, surface=None, documents=1):
    sheet, parcel = "101", "229" if member_id.endswith("PT229") else "2"
    sub = member_id.split("_SUB")[1] if "_SUB" in member_id else "—"
    unit = {"sheet": sheet, "parcel": parcel, "subunit": sub, "registry": "Fabbricati", "municipality": "Ravenna"}
    return {
        "id": member_id,
        "unit": unit,
        "properties": [{"address": "VIA PETROSA", "category": category, "cadastral_class": "2", "income_eur": income}],
        "files": [
            {
                "id": f"database-document-{n}",
                "name": "Visura",
                "filename": f"vi_att_{member_id}.p7m",
                "group": "visura",
                "member": member_id,
                "description": "P7M",
            }
            for n in range(documents)
        ],
        "visura_surface": {"total_m2": surface, "excluded_m2": surface} if surface else None,
    }


def _lot_fixture(monkeypatch, tmp_path, members=_SUBS):
    folder = tmp_path / LOT_ID
    folder.mkdir()
    (folder / "manifest.json").write_text(
        json.dumps(
            {"schema_version": 1, "id": LOT_ID, "title": "Lotto di prova", "members": list(members), "files": []}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", str(tmp_path))


def test_lot_ids_and_members_come_from_the_manifest(monkeypatch, tmp_path):
    from sister import unit_dossiers

    assert unit_dossiers.is_lot_id(LOT_ID) and not unit_dossiers.is_lot_id("RA_FG101_PT2_SUB62")
    assert unit_dossiers.validate_dossier_id(LOT_ID) == LOT_ID
    _lot_fixture(monkeypatch, tmp_path, members=[*_SUBS, "RA_FG101_PT2_SUB62", "not an id", "RA_FG1_PT2_LOT9"])
    # duplicates, invalid ids and nested lots are dropped; the manifest's order is kept
    assert unit_dossiers.lot_members(LOT_ID) == list(_SUBS)
    assert unit_dossiers.lot_members("RA_FG101_PT2_SUB62") == []
    manifest = unit_dossiers.offline_manifest(LOT_ID)
    assert manifest["unit"]["type"] == "lotto catastale" and manifest["members"] == list(_SUBS)


def test_lot_summary_totals_only_count_what_is_known():
    from sister import unit_dossiers

    members = [
        _member("RA_FG101_PT2_SUB62", "A/10", 1665.57, surface=131),
        _member("RA_FG101_PT2_SUB30", "C/6", 40.28, surface=12),
        _member("RA_FG101_PT229", "C/6", 13.79),
        {"id": "RA_FG101_PT2_SUB99", "unit": None, "properties": [], "files": [], "visura_surface": None},
    ]
    summary = unit_dossiers.lot_summary(members)
    totals = summary["totals"]
    assert (totals["members"], totals["found"], totals["documents"]) == (4, 3, 3)
    assert round(totals["income_eur"], 2) == 1719.64
    # IMU base: rendita x 1,05 x 80 (A/10) or 160 (C/6)
    assert round(totals["cadastral_value"], 2) == round(1665.57 * 1.05 * 80 + (40.28 + 13.79) * 1.05 * 160, 2)
    assert (totals["valued"], totals["surface_m2"], totals["surface_members"]) == (3, 143, 2)
    assert [row["found"] for row in summary["rows"]] == [True, True, True, False]
    assert {c["category"]: c["count"] for c in summary["categories"]} == {"A/10": 1, "C/6": 2}


def test_lot_page_shows_every_member_with_totals(main_module, monkeypatch, tmp_path):
    from sister import database

    _lot_fixture(monkeypatch, tmp_path)
    data = [
        _member("RA_FG101_PT2_SUB62", "A/10", 1665.57, surface=131),
        _member("RA_FG101_PT2_SUB30", "C/6", 40.28, surface=12),
        _member("RA_FG101_PT229", "C/6", 13.79),
        {"id": "RA_FG101_PT2_SUB99", "unit": None, "properties": [], "files": [], "visura_surface": None},
    ]

    async def fake_lot(member_ids):
        assert list(member_ids) == list(_SUBS)
        return data

    monkeypatch.setattr(database, "get_lot_dossier_database_data", fake_lot)
    page = TestClient(main_module.app).get(f"/dossiers/{LOT_ID}")
    assert page.status_code == 200, page.text[:300]
    for member_id in _SUBS:
        assert f'href="/dossiers/{member_id}"' in page.text
    assert "Lotto di prova" in page.text
    assert "1.719,64" in page.text  # rendita totale
    assert "Nessuna visura di questa unità archiviata" in page.text  # the member nothing is stored about


def test_lot_page_answers_404_when_the_lot_is_not_defined(main_module, monkeypatch, tmp_path):
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", str(tmp_path))
    assert TestClient(main_module.app).get(f"/dossiers/{LOT_ID}").status_code == 404


def test_non_admin_sees_only_the_members_they_may_open(main_module, monkeypatch, tmp_path):
    from sister import database, web

    _lot_fixture(monkeypatch, tmp_path)
    seen = {}

    async def own_unit(_user):
        return _scope(document_ids={7}, units=[{"id": "RA_FG101_PT2_SUB30"}])

    async def fake_lot(member_ids):
        seen["members"] = list(member_ids)
        return [_member("RA_FG101_PT2_SUB30", "C/6", 40.28)]

    monkeypatch.setattr(web, "_dossier_scope", own_unit)
    monkeypatch.setattr(database, "get_lot_dossier_database_data", fake_lot)
    page = TestClient(main_module.app).get(f"/dossiers/{LOT_ID}")
    assert page.status_code == 200
    assert seen["members"] == ["RA_FG101_PT2_SUB30"]
    assert "RA_FG101_PT2_SUB62" not in page.text
    assert "solo le unità di cui hai acquistato i documenti (1 su 4)" in page.text

    async def no_unit(_user):
        return _scope()

    monkeypatch.setattr(web, "_dossier_scope", no_unit)
    assert TestClient(main_module.app).get(f"/dossiers/{LOT_ID}").status_code == 404


def test_lot_uses_member_assets_and_independent_views(main_module, monkeypatch, tmp_path):
    from sister import database, web

    members = _SUBS[:2]
    _lot_fixture(monkeypatch, tmp_path, members)
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_STORAGE", "offline")
    for number, member in enumerate(members):
        folder = tmp_path / member
        folder.mkdir()
        files = []
        for key, filename, category, mime in [
            ("report-pdf", "report.pdf", "report", "application/pdf"),
            ("floorplan-svg", "plan.svg", "plan", "image/svg+xml"),
            ("model-glb", "model.glb", "model", "model/gltf-binary"),
            ("viewer-html", "viewer.html", "model", "text/html"),
        ]:
            (folder / filename).write_text(member)
            files.append(
                dict(
                    id=key,
                    file=filename,
                    name="Report cambio d’uso" if category == "report" else filename,
                    category=category,
                    content_type=mime,
                )
            )
        check = {"commercial_components": [{"kind": "main", "gross_m2": 20 + number, "name": f"Vano {number}"}]}
        (folder / "manifest.json").write_text(json.dumps({"id": member, "files": files, "surface_check": check}))

    async def fake_lot(ids):
        return [_member(member, "C/6", 10, surface=22) for member in ids]

    monkeypatch.setattr(database, "get_lot_dossier_database_data", fake_lot)
    client = TestClient(main_module.app)
    selected = members[1].lower() + "-model-3d"
    page = client.get(f"/dossiers/{LOT_ID}?view={selected}")
    assert page.status_code == 200
    assert f'class="tab-pane fade show active" id="model-panel-{selected}"' in page.text
    for heading in (
        "Dati catastali",
        "Verifica della superficie",
        "Report cambio d’uso",
        "Planimetria catastale dell’unità",
        "Modello 3D",
        "File del fascicolo",
    ):
        assert heading in page.text
    for number, member in enumerate(members):
        assert f"Vano {number}" in page.text
        assert f"/dossiers/{member}/files/report-pdf?inline=true" in page.text
        assert f"/dossiers/{member}/files/floorplan-svg?inline=true" in page.text
        assert f'/dossiers/{member}/viewer"' in page.text
        assert f"/dossiers/{LOT_ID}?view={member.lower()}-model-3d" in page.text
    assert f"/dossiers/{LOT_ID}/files/" not in page.text

    async def restricted(_user):
        return _scope(document_ids={7}, units=[{"id": members[0]}])

    monkeypatch.setattr(web, "_dossier_scope", restricted)
    restricted_page = client.get(f"/dossiers/{LOT_ID}")
    assert restricted_page.status_code == 200
    for private in ("Report cambio d’uso", "Vano 0", "File del fascicolo", members[1], "Lotto di prova"):
        assert private not in restricted_page.text


def test_parcel_aggregates_all_subunits_and_keeps_parent_files(main_module, monkeypatch, tmp_path):
    from sister import database

    parcel = "RA_FG101_PT2"
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", str(tmp_path))
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_STORAGE", "offline")

    async def subunits(dossier_id, allowed):
        assert dossier_id == parcel and allowed is None
        return [_member(f"{parcel}_SUB{i}", "C/6", 20, surface=10, documents=0) for i in range(1, 64)], 0

    async def parent(dossier_id):
        assert dossier_id == parcel
        return _member(parcel, "C/6", 500, surface=150)

    monkeypatch.setattr(database, "get_parcel_subunits", subunits)
    monkeypatch.setattr(database, "get_unit_dossier_database_data", parent)
    page = TestClient(main_module.app).get(f"/dossiers/{parcel}")
    assert page.status_code == 200
    assert "Subalterni della particella" in page.text and "Totale della particella" in page.text
    assert "1.260,00" in page.text  # Only the 63 subalterni count.
    assert f"vi_att_{parcel}.p7m" in page.text
    assert f'href="/dossiers/{parcel}_SUB63"' in page.text
    assert "RA_FG101_PT229" not in page.text and "del lotto" not in page.text


def test_parcel_only_loads_visible_subunits(main_module, monkeypatch, tmp_path):
    from sister import database, web

    parcel = "RA_FG101_PT2"
    member = "H199_FG101_PT2_SUB30"
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", str(tmp_path))
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_STORAGE", "offline")

    async def restricted(_user):
        return _scope(document_ids={0}, units=[{"id": member}])

    async def subunits(dossier_id, allowed):
        assert dossier_id == parcel and allowed == {member}
        return [_member(member, "C/6", 10, documents=2)], 62

    async def forbidden(_dossier_id):
        raise AssertionError("Parent files are not accessible")

    monkeypatch.setattr(web, "_dossier_scope", restricted)
    monkeypatch.setattr(database, "get_parcel_subunits", subunits)
    monkeypatch.setattr(database, "get_unit_dossier_database_data", forbidden)
    page = TestClient(main_module.app).get(f"/dossiers/{parcel}")
    assert page.status_code == 200
    assert "1 su 63" in page.text and f'href="/dossiers/{member}"' in page.text
    assert page.text.count(f"vi_att_{member}.p7m") == 1
    assert "SUB62" not in page.text


def test_unit_secondary_plan_uses_current_dossier_for_all_links(main_module, monkeypatch, tmp_path):
    from sister import database

    dossier_id = "RA_FG101_PT2_SUB62"
    folder = tmp_path / dossier_id
    folder.mkdir()
    (folder / "finiture.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    plan = {
        "id": "floorplan-finiture-svg",
        "file": "finiture.svg",
        "name": "Finiture",
        "plan_view": "floorplan-finiture",
        "content_type": "image/svg+xml",
        "category": "plan",
    }
    (folder / "manifest.json").write_text(json.dumps({"id": dossier_id, "files": [plan]}))
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", str(tmp_path))
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_STORAGE", "offline")

    async def no_archive(_dossier_id):
        return None

    monkeypatch.setattr(database, "get_unit_dossier_database_data", no_archive)
    client = TestClient(main_module.app)
    page = client.get(f"/dossiers/{dossier_id}?view=floorplan-finiture")
    assert page.status_code == 200 and "/dossiers//files/" not in page.text
    url = f"/dossiers/{dossier_id}/files/floorplan-finiture-svg"
    assert f'src="{url}?inline=true"' in page.text
    assert f'href="{url}?inline=true"' in page.text
    assert f'href="{url}" download' in page.text
    svg = client.get(f"{url}?inline=true")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")


# --- lot surface table: one table, a part (sub. 30/31 = the depositi of sub. 62) counted once -----------------------


_SUB62_CHECK = {
    "commercial_components": [
        {"kind": "main", "name": "Vani principali", "gross_m2": 125.45, "net_m2": 107.51},
        {"kind": "accessory_communicating", "name": "Depositi", "gross_m2": 14.69},
        {"kind": "balcony", "name": "Loggia", "gross_m2": 6.14},
    ]
}
_PARTS = {
    sub: {"of": "RA_FG101_PT2_SUB62", "kind": "accessory_communicating", "label": "Depositi"}
    for sub in ("RA_FG101_PT2_SUB30", "RA_FG101_PT2_SUB31")
}


def _surface_members():
    return [
        _member("RA_FG101_PT2_SUB62", "A/10", 1665.57, surface=131),
        _member("RA_FG101_PT2_SUB63", "C/2", 25.56, surface=9),
        _member("RA_FG101_PT2_SUB30", "C/6", 40.28, surface=12),
        _member("RA_FG101_PT2_SUB31", "C/6", 40.28, surface=12),
    ]


def test_lot_parts_come_from_the_manifest_and_ignore_strangers(monkeypatch, tmp_path):
    from sister import unit_dossiers

    _lot_fixture(monkeypatch, tmp_path, members=["RA_FG101_PT2_SUB62", "RA_FG101_PT2_SUB30", "RA_FG101_PT229"])
    manifest = tmp_path / LOT_ID / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["parts"] = {
        "RA_FG101_PT2_SUB30": {"of": "RA_FG101_PT2_SUB62", "kind": "accessory_communicating", "label": "Depositi"},
        "RA_FG101_PT2_SUB31": {"of": "RA_FG101_PT2_SUB62", "kind": "accessory_communicating"},  # not a member
        "RA_FG101_PT229": {"of": "RA_FG101_PT2_SUB62", "kind": "no-such-kind"},
        "RA_FG101_PT2_SUB62": {"of": "RA_FG101_PT2_SUB62", "kind": "main"},
    }
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert unit_dossiers.lot_parts(LOT_ID) == {"RA_FG101_PT2_SUB30": _PARTS["RA_FG101_PT2_SUB30"]}


def test_lot_surface_table_counts_the_parts_once():
    from sister import unit_dossiers

    table = unit_dossiers.lot_surface_table(_surface_members(), _PARTS, {"RA_FG101_PT2_SUB62": _SUB62_CHECK})
    rows = table["rows"]
    # sub. 62, its two components (the depositi are not among them), then the parts and their shared component
    assert [(row["type"], row.get("label") or row["name"]) for row in rows] == [
        ("unit", "Sub. 62"),
        ("component", "Vani principali"),
        ("component", "Loggia"),
        ("unit", "Sub. 30"),
        ("unit", "Sub. 31"),
        ("shared", "Depositi"),
        ("unit", "Sub. 63"),
    ]
    sub62, sub30, shared = rows[0], rows[3], rows[5]
    assert sub62["plan_m2"] == 127.29 and sub62["visura_m2"] == 131.0
    assert round(sub62["difference_pct"], 1) == -2.8
    assert sub30["part_of"] == "Sub. 62" and sub30["part_label"] == "Depositi" and sub30["plan_m2"] is None
    # the depositi: 14,69 m² gross at 50%, against the two parts' own visura areas (12 + 12)
    assert (shared["measured_m2"], shared["weighted_m2"], shared["visura_m2"]) == (14.69, 7.34, 24.0)
    assert shared["parts"] == ["Sub. 30", "Sub. 31"] and round(shared["difference_pct"]) == -39
    totals = table["totals"]
    assert totals["plan_m2"] == 134.63  # 125,45 + 1,84 + 7,34: each component once
    assert (totals["visura_m2"], totals["visura_units"], totals["units"], totals["plan_units"]) == (164.0, 4, 4, 1)
    assert table["has_parts"]


def test_lot_surface_table_without_parts_or_plans_keeps_one_row_per_unit():
    from sister import unit_dossiers

    table = unit_dossiers.lot_surface_table(_surface_members()[:2], {}, {})
    assert [row["label"] for row in table["rows"]] == ["Sub. 62", "Sub. 63"]
    assert table["totals"]["plan_m2"] is None and table["totals"]["visura_m2"] == 140.0
    assert not table["has_parts"]


def _unit_with_parts(monkeypatch, tmp_path):
    unit_id = "RA_FG101_PT2_SUB62"
    folder = tmp_path / unit_id
    folder.mkdir()
    manifest = {
        "schema_version": 1,
        "id": unit_id,
        "title": "Unità di prova",
        "unit": {"municipality": "Ravenna", "sheet": "101", "parcel": "2", "subunit": "62"},
        "surface_check": _SUB62_CHECK,
        "parts": {**_PARTS, "RA_FG101_PT2_SUB99": {"of": "RA_FG101_PT2_SUB30", "kind": "accessory_communicating"}},
        "files": [],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("SISTER_UNIT_DOSSIERS_LOCAL_BASE", str(tmp_path))
    return unit_id


def test_unit_parts_only_list_this_units_own_parts(monkeypatch, tmp_path):
    from sister import unit_dossiers

    unit_id = _unit_with_parts(monkeypatch, tmp_path)
    assert unit_dossiers.unit_parts(unit_id) == _PARTS  # the entry whose parent is sub. 30 is not sub. 62's
    assert unit_dossiers.unit_parts("RA_FG101_PT2_SUB63") == {}


def test_unit_page_shows_its_parts_in_the_single_surface_table(main_module, monkeypatch, tmp_path):
    from sister import database

    unit_id = _unit_with_parts(monkeypatch, tmp_path)
    own = _member(unit_id, "A/10", 1665.57, surface=131)

    async def fake_unit(dossier_id):
        return {k: own[k] for k in ("unit", "properties", "files", "visura_surface")} if dossier_id == unit_id else None

    async def fake_parts(member_ids):
        assert list(member_ids) == list(_PARTS)
        return [_member(member, "C/6", 40.28, surface=12) for member in member_ids]

    monkeypatch.setattr(database, "get_unit_dossier_database_data", fake_unit)
    monkeypatch.setattr(database, "get_lot_dossier_database_data", fake_parts)
    page = TestClient(main_module.app).get(f"/dossiers/{unit_id}")
    assert page.status_code == 200, page.text[:300]
    assert page.text.count("Superficie commerciale da planimetria e superficie catastale della visura, per unità") == 1
    assert "depositi di Sub. 62" in page.text and "127,29 m²" in page.text and "155,00 m²" in page.text
    assert "Confronto con la visura" not in page.text  # the old second table is gone
