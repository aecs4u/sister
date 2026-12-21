"""Two-step audit of the single-step query forms.

1. portal → spec: every input of the saved SISTER form (tests/fixtures/portal_forms) has a parameter in
   ``sister.query_forms`` (and the spec names no input that the form lacks);
2. spec → CLI → web: every parameter is an option of ``sister query <command>`` and a parameter of the
   ``/forms`` page, which is generated from the same spec.
"""

import re

import pytest

from sister.query_forms import FIXTURE_DIR, LEGACY_FLAGS, QUERY_FORMS, normalize_query, param_names, portal_names

_IGNORED_TYPES = {"hidden", "submit", "reset", "button", "image"}


def portal_inputs(fixture: str) -> set[str]:
    """``name`` of every user-facing control of a saved portal form."""
    html = (FIXTURE_DIR / f"{fixture}.html").read_text(encoding="utf-8")
    names = set()
    for match in re.finditer(r"<(input|select|textarea)\b([^>]*)>", html):
        attrs = match.group(2)
        name = re.search(r'name="([^"]*)"', attrs)
        kind = re.search(r'type="([^"]*)"', attrs)
        if name and (kind.group(1) if kind else match.group(1)) not in _IGNORED_TYPES:
            names.add(name.group(1))
    return names


WITH_FORM = sorted(q for q, form in QUERY_FORMS.items() if form.fixture)


@pytest.mark.parametrize("query", WITH_FORM)
def test_every_portal_input_has_a_parameter(query):
    form = QUERY_FORMS[query]
    found = portal_inputs(form.fixture)
    covered = portal_names(query)
    assert found - covered == set(), f"{query}: portal inputs without a parameter: {sorted(found - covered)}"
    assert covered - found == set(), f"{query}: spec names inputs the portal form lacks: {sorted(covered - found)}"


@pytest.mark.parametrize("query", sorted(QUERY_FORMS))
def test_parameters_are_unique_and_snake_case(query):
    params = [fld.param for fld in QUERY_FORMS[query].fields]
    # the same parameter may drive two portal variants of one input (comuneCat | denomComune) but not two inputs
    portal_by_param: dict[str, set[str]] = {}
    for fld in QUERY_FORMS[query].fields:
        portal_by_param.setdefault(fld.param, set()).update(fld.portal_names)
    assert all(len(names) <= 1 for names in portal_by_param.values()), f"{query}: parameter reused for several inputs"
    assert len(params) == len(set(params))
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", p) for p in params)


def test_command_names_are_normalised():
    assert all(normalize_query(q) == q for q in QUERY_FORMS)
    assert param_names("search")[:2] == ["tipo_catasto", "comune"]


# --------------------------------------------------------------------------------------------------
# step 2a: spec -> CLI (every parameter is an option of the command and reaches the client call)
# --------------------------------------------------------------------------------------------------

_NOT_INPUTS = {
    "output",
    "wait",
    "dry_run",
    "force",
    "redownload",
    "deprecated_yes",
    "help",
    # hidden options that carry a deprecated flag (``query_forms.LEGACY_FLAGS``) are not form inputs
    *(f"legacy_{param}" for param in LEGACY_FLAGS),
}


def sample_value(query: str, param: str) -> str:
    """A value the query accepts for the parameter (a documented choice when it has a fixed list)."""
    for fld in QUERY_FORMS[query].fields:
        if fld.param == param and fld.choices and fld.kind in ("radio", "select"):
            return next(iter(fld.choices))
    return {
        "tipo_catasto": "F",
        "codice_fiscale": "RSSMRA85M01H501Z",
        "identificativo": "02471840997",
        "tipo_richiesta": "attualita",
        "vista": "analitica",
    }.get(param, f"v-{param}")


def variants(query: str) -> list[dict[str, str]]:
    """Self-consistent parameter sets that together cover every parameter of the query.

    Some inputs exist only in one mode of a radio (``requires``): a set mixing modes is rejected by ``validate_params``,
    so each variant picks one value per mode parameter and keeps only the inputs of those modes.
    """
    form = QUERY_FORMS[query]
    modes: dict[str, list[str]] = {}
    for fld in form.fields:
        if fld.requires and fld.requires[1] not in modes.setdefault(fld.requires[0], []):
            modes[fld.requires[0]].append(fld.requires[1])
    if not modes:
        return [{name: sample_value(query, name) for name in param_names(query)}]
    result = []
    for i in range(max(len(values) for values in modes.values())):
        chosen = {mode: values[i % len(values)] for mode, values in modes.items()}
        values: dict[str, str] = {}
        for fld in form.fields:
            if fld.param in values or (fld.requires and chosen.get(fld.requires[0]) != fld.requires[1]):
                continue
            values[fld.param] = chosen.get(fld.param, sample_value(query, fld.param))
        result.append(values)
    return result


_CLIENT_METHODS = (
    "search",
    "intestati",
    "soggetto",
    "persona_giuridica",
    "elenco_immobili",
    "generic_search",
    "mortgage_search_start",
    "ispezione_ipotecaria",
)


def _cli_command(query: str):
    import typer

    from sister.cli import app

    return typer.main.get_command(app).commands["query"].commands[query]


def _flatten(kwargs: dict) -> dict:
    flat = {k: v for k, v in kwargs.items() if k != "form_fields"}
    flat.update(kwargs.get("form_fields") or {})
    return flat


@pytest.mark.parametrize("query", sorted(QUERY_FORMS))
def test_every_parameter_is_a_cli_option(query):
    command = _cli_command(query)
    options = {p.name for p in command.params}
    missing = [p for p in param_names(query) if p not in options]
    assert not missing, f"sister query {query}: no option for {missing}"


@pytest.mark.parametrize("query", sorted(QUERY_FORMS))
def test_cli_options_reach_the_client(query, monkeypatch):
    from typer.testing import CliRunner

    from sister.cli import app
    from sister.client import VisuraClient

    sent: dict = {}

    def recorder(method):
        async def fake(self, **kwargs):
            sent.update(_flatten(kwargs))
            sent["_method"] = method
            return {"request_id": "x"}

        return fake

    for method in _CLIENT_METHODS:
        monkeypatch.setattr(VisuraClient, method, recorder(method))

    command = _cli_command(query)
    covered: set[str] = set()
    for values in variants(query):
        sent.clear()
        args = ["query", query]
        expected: dict[str, str] = {}
        for param in command.params:
            if param.name in _NOT_INPUTS or param.name not in values:
                continue
            flag = max(param.opts, key=len)
            if getattr(param, "is_bool_flag", False):
                args.append(flag)
                expected[param.name] = "true"
            else:
                args += [flag, values[param.name]]
                expected[param.name] = values[param.name]
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        not_sent = {k for k in expected if k not in sent}
        assert not not_sent, f"sister query {query}: options not passed on: {sorted(not_sent)}"
        covered |= set(expected)
    missing = {p.name for p in command.params} - _NOT_INPUTS - covered
    assert missing <= {
        p.name for p in command.params if p.name not in param_names(query)
    }, f"{query}: never tried: {sorted(missing)}"


# --------------------------------------------------------------------------------------------------
# step 2b: client -> API -> request (every parameter reaches the service request)
# --------------------------------------------------------------------------------------------------

_VALID = {
    "tipo_catasto": "F",
    "codice_fiscale": "RSSMRA85M01H501Z",
    "identificativo": "02471840997",
    "provincia": "Trieste",
}


@pytest.fixture()
def api(main_module, monkeypatch):
    import httpx

    from sister.client import VisuraClient
    from tests.test_client_contract import FakeService

    service = FakeService()
    monkeypatch.setattr(main_module, "visura_service", service)
    monkeypatch.setattr(main_module, "api_key", None, raising=False)
    client = VisuraClient(base_url="http://sister.test", timeout=5)
    client._get_client = lambda: httpx.AsyncClient(
        base_url=client.base_url, headers=client._headers(), transport=httpx.ASGITransport(app=main_module.app)
    )
    return client, service


@pytest.mark.parametrize("query", sorted(QUERY_FORMS))
async def test_every_parameter_reaches_the_service_request(query, api):
    client, service = api
    for values in variants(query):
        # the checkbox / choice parameters keep their documented values
        params = {k: ("true" if k in _bool_params(query) else v) for k, v in values.items()}
        service.submissions.clear()
        await _submit_and_check(client, service, query, params)


async def _submit_and_check(client, service, query, params):
    await client.submit(query, params)

    ((_, submitted),) = service.submissions
    request = submitted[0] if isinstance(submitted, list) else submitted
    if query == "ipotecaria-persona-fisica":
        received = {"provincia"} if getattr(request, "province", None) else set()
        if getattr(request, "fiscal_code", None):
            received.add("codice_fiscale")
        assert (
            set(params) - received == set()
        ), f"{query}: lost on the way to the service: {sorted(set(params) - received)}"
        return
    if hasattr(request, "params"):  # generic request: every input travels in params
        received = set(request.params) | {"provincia", "comune", "tipo_catasto"}
    else:
        names = getattr(request, "names", {})
        received = set(getattr(request, "form_fields", {}) or {}) | {
            p for p in params if getattr(request, names.get(p, p), None) not in (None, "")
        }
    assert set(params) - received == set(), f"{query}: lost on the way to the service: {sorted(set(params) - received)}"


def _bool_params(query: str) -> set[str]:
    return {fld.param for fld in QUERY_FORMS[query].fields if fld.kind == "checkbox"}


# --------------------------------------------------------------------------------------------------
# step 2c: CLI -> /forms (the page is generated from the CLI commands)
# --------------------------------------------------------------------------------------------------


def _single_step_endpoints():
    from sister.form_config import get_single_step_groups
    from sister.query_forms import command_for_path

    for group in get_single_step_groups():
        for endpoint in group.endpoints:
            command = command_for_path(endpoint.path)
            if command in QUERY_FORMS:
                yield group, endpoint, command


def test_web_forms_take_exactly_the_cli_options():
    seen = set()
    for group, endpoint, command in _single_step_endpoints():
        cli = {p.name for p in _cli_command(command).params} - _NOT_INPUTS
        web = {p.name for p in group.params if endpoint.id in p.endpoints}
        assert web == cli, f"/forms {group.id}/{endpoint.id} vs sister query {command}: {sorted(web ^ cli)}"
        assert set(param_names(command)) <= web
        seen.add(command)
    assert seen >= set(WITH_FORM)  # every query with a portal form has a web endpoint


def test_web_forms_page_renders_an_input_for_every_parameter(main_module):
    from fastapi.testclient import TestClient

    response = TestClient(main_module.app).get("/forms")
    assert response.status_code == 200
    html = response.text
    assert re.search(r'<form method="post" action="/forms" id="form-[^"]+" class="sister-form"', html)
    assert 'method="get" action="/forms"' not in html
    for group, endpoint, command in _single_step_endpoints():
        for param in group.params:
            if endpoint.id in param.endpoints:
                assert f'name="{param.name}"' in html, f"{group.id}: {param.name} not rendered"


def test_form_help_and_choice_labels_are_user_facing_italian():
    from sister.form_config import _web_param, get_single_step_groups, get_workflow_groups

    search = QUERY_FORMS["search"]
    richiedente = next(field for field in search.fields if field.param == "richiedente")
    assert "ADE_USERNAME" not in richiedente.help
    assert all("POST /" not in form.summary for form in QUERY_FORMS.values())

    catasto_field = next(field for field in search.fields if field.param == "tipo_catasto")
    catasto = _web_param(catasto_field, required=True, endpoint_id="search")
    assert ("E", "Entrambi (E)") in catasto.options

    identifier_field = next(field for field in search.fields if field.param == "identificativo_tipo")
    identifier = _web_param(identifier_field, required=False, endpoint_id="search")
    assert ("definitivo", "Definitivo") in identifier.options
    assert ("provvisorio", "Provvisorio") in identifier.options

    inspection = next(group for group in get_single_step_groups() if group.id == "ispezione-ipotecaria")
    search_type = next(param for param in inspection.params if param.name == "tipo_ricerca")
    assert search_type.options == [
        ("immobile", "Immobile"),
        ("persona_fisica", "Persona fisica"),
        ("persona_giuridica", "Persona giuridica"),
        ("nota", "Nota"),
    ]
    workflows = {group.id: group for group in get_workflow_groups()}
    property_options = next(
        param.options for param in workflows["wf-due-diligence"].params if param.name == "tipo_catasto"
    )
    entity_options = next(param.options for param in workflows["wf-portfolio"].params if param.name == "tipo_catasto")
    assert property_options[0] == ("", "Entrambi (T+F)")
    assert entity_options[0] == ("", "Entrambi (E)")


def test_metric_card_uses_italian_thousands_and_non_heading_markup(main_module):
    template = main_module.app.state.theme_setup.templates.env.from_string(
        '{% from "_macros.html" import metric_card %}'
        '{{ metric_card("Richieste", 4012, "fa-list", "primary", "/results") }}'
    )
    html = template.render()

    assert ">4.012</div>" in html
    assert "<h3" not in html


def test_privacy_page_discloses_sister_mapping_data_and_controls(main_module):
    from fastapi.testclient import TestClient

    client = TestClient(main_module.app)
    response = client.get("/privacy")
    privacy_css = client.get("/static/css/pages/legal_privacy.css?v=20261031c")

    assert response.status_code == 200
    assert privacy_css.status_code == 200
    assert 'href="/static/css/pages/legal_privacy.css?v=20261031c"' in response.text
    assert '[data-bs-theme="dark"] .legal-page a:not(.btn)' in privacy_css.text
    assert "color: #a7c7ff !important;" in privacy_css.text
    assert '[data-bs-theme="dark"] .legal-page a.btn-outline-primary' in privacy_css.text
    assert '[data-bs-theme="dark"] .legal-page a.btn-outline-primary:focus-visible' in privacy_css.text
    assert "color: #fff !important;" in privacy_css.text
    assert ".back-to-top:focus-visible" in privacy_css.text
    assert "background-color: #1d4ed8 !important;" in privacy_css.text
    assert "OpenStreetMap Nominatim" in response.text
    assert "indirizzo, il comune e la provincia" in response.text
    assert "SISTER_GEOCODING=off" in response.text
    assert "OpenTopoMap" in response.text
    assert "Carica vista 3D Google" in response.text


def test_web_submit_goes_through_the_cli_client(main_module, monkeypatch):
    """/api/ui/<endpoint> submits with the same client code as the CLI (command + parameters)."""
    from fastapi.testclient import TestClient

    from sister.client import VisuraClient

    calls = []

    async def fake_submit(self, command, params, *, force=False):
        calls.append((command, dict(params), force))
        return {"request_id": "x", "status": "queued"}

    monkeypatch.setattr(VisuraClient, "submit", fake_submit)
    web = TestClient(main_module.app)
    body = {"provincia": "Ravenna", "comune": "RAVENNA", "foglio": "103", "categoria": "A%", "force": "true"}
    assert web.post("/api/ui/elenco-immobili", json=body).json()["request_id"] == "x"
    assert web.post("/api/ui/mappa", json={"provincia": "Ravenna", "intero_foglio": "true"}).status_code == 200
    assert calls[0] == (
        "elenco",
        {"provincia": "Ravenna", "comune": "RAVENNA", "foglio": "103", "categoria": "A%"},
        True,
    )
    assert calls[1][0] == "mappa" and calls[1][1]["intero_foglio"] == "true"


@pytest.mark.parametrize("query", sorted(QUERY_FORMS))
def test_mode_dependent_inputs_name_an_existing_mode(query):
    """``requires=(mode parameter, value)`` must point at a radio of the same form and one of its values."""
    by_param = {fld.param: fld for fld in QUERY_FORMS[query].fields}
    for fld in QUERY_FORMS[query].fields:
        if fld.requires:
            mode_param, mode_value = fld.requires
            assert mode_param in by_param, f"{query}.{fld.param}: mode parameter {mode_param} not in the form"
            assert by_param[mode_param].kind == "radio"
            assert mode_value in by_param[mode_param].choices, f"{query}.{fld.param}: {mode_value} not a choice"


def test_web_proxies_send_the_api_key(main_module, monkeypatch):
    """The page's poll/proxy calls to the service's own API carry X-API-Key (otherwise they get 401)."""
    import httpx
    from fastapi.testclient import TestClient

    seen = []

    class _Resp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"status": "completed"}

    async def fake_get(self, url, **kwargs):
        seen.append(("GET", url, kwargs.get("headers")))
        return _Resp()

    async def fake_post(self, url, **kwargs):
        seen.append(("POST", url, kwargs.get("headers")))
        return _Resp()

    monkeypatch.setenv("API_KEY", "secret-key")
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    web = TestClient(main_module.app)
    assert web.get("/api/ui/visura/req_F_x").status_code == 200
    assert web.post("/api/ui/ipotecaria-stato-not-a-query", json={}).status_code == 200
    assert all(headers == {"X-API-Key": "secret-key"} for _, _, headers in seen), seen
    assert len(seen) == 2


# --------------------------------------------------------------------------------------------------
# validate_params: allowed values and modes
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, params",
    [
        ("soggetto-immobili", {"codice_fiscale": "02471840997", "tipo_catasto": "X"}),
        ("soggetto-documento", {"codice_fiscale": "02471840997", "tipo_richiesta": "ieri"}),
        ("soggetto-documento", {"codice_fiscale": "02471840997", "vista": "completa"}),
        (
            "visura-storica",
            {"provincia": "Roma", "comune": "ROMA", "foglio": "1", "particella": "2", "tipo_catasto": "Z"},
        ),
    ],
)
def test_values_the_portal_does_not_know_are_rejected(command, params):
    from sister.query_forms import validate_params

    with pytest.raises(ValueError, match="valore non valido"):
        validate_params(command, params)


def test_an_input_of_another_mode_is_rejected_only_when_the_mode_is_explicit():
    from sister.query_forms import validate_params

    where = {"provincia": "Roma", "comune": "ROMA", "foglio": "1"}
    validate_params("mappa", {**where, "foglio_storico": "1"})  # mode left out: its default decides, as before
    validate_params("mappa", {**where, "foglio_storico": "1", "tipo_richiesta": "storica"})
    with pytest.raises(ValueError, match="foglio_storico.*tipo_richiesta=storica"):
        validate_params("mappa", {**where, "foglio_storico": "1", "tipo_richiesta": "attualita"})
    with pytest.raises(ValueError, match="tipo_denuncia"):
        validate_params(
            "search",
            {**where, "particella": "2", "tipo_denuncia": "protocollo", "identificativo_tipo": "definitivo"},
        )


def test_queries_that_request_documents_are_marked():
    from sister.query_forms import documents_note

    assert {c: f.documents for c, f in QUERY_FORMS.items() if f.documents in {"optional", "always"}} == {
        "search": "optional",
        "intestati": "optional",
        "visura-storica": "always",
        "soggetto-documento": "always",
    }
    assert QUERY_FORMS["ipotecaria-persona-fisica"].documents == ""
    assert "CAPTCHA" in documents_note(QUERY_FORMS["soggetto-documento"])
    assert documents_note(QUERY_FORMS["soggetto"]) == ""


def test_paid_inspections_have_fixed_search_types():
    paid = {name: form for name, form in QUERY_FORMS.items() if form.paid}

    assert set(paid) == {"ipotecaria-immobile", "ipotecaria-azienda", "ipotecaria-nota"}
    assert {name: form.fixed_params["tipo_ricerca"] for name, form in paid.items()} == {
        "ipotecaria-immobile": "immobile",
        "ipotecaria-azienda": "persona_giuridica",
        "ipotecaria-nota": "nota",
    }


def test_cli_dry_run_and_help_warn_about_document_requests():
    from typer.testing import CliRunner

    from sister.cli import app

    runner = CliRunner()
    dry = runner.invoke(app, ["query", "soggetto-documento", "--cf", "02471840997", "--dry-run"])
    assert dry.exit_code == 0 and "CAPTCHA" in dry.output
    search = ["query", "search", "-P", "Roma", "-C", "ROMA", "-F", "1", "-p", "2", "--dry-run"]
    assert "CAPTCHA" in runner.invoke(app, search).output
    assert "CAPTCHA" not in runner.invoke(app, [*search, "--richiedi-documenti", "false"]).output
    assert "CAPTCHA" in runner.invoke(app, ["query", "intestati", "--help"]).output
    assert "CAPTCHA" not in runner.invoke(app, ["query", "soggetto", "--help"]).output
