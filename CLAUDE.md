# SISTER — Claude Code Instructions

## Project overview

SISTER is a FastAPI service + Typer CLI for automated cadastral data extraction from the Italian SISTER portal (Agenzia delle Entrate). It uses browser automation via `aecs4u-auth` for SPID/CIE authentication and Playwright for portal navigation.

## Architecture

- **`sister/`** — Python package (FastAPI app + CLI)
  - `main.py` — FastAPI app, lifespan, route registration
  - `routes.py` — Route handler functions
  - `services.py` — VisuraService (queue, worker, cache)
  - `browser.py` — BrowserManager: attaches to the SISTER session, dispatches the portal automations
  - `query_forms.py` — single definition of every single-step query (see "Single-step queries")
  - `form_config.py` — `/forms` groups (single-step params are generated from `query_forms.py`)
  - `models.py` — Pydantic input models, dataclasses, exceptions
  - `db_models.py` — SQLModel ORM table classes
  - `database.py` — Async SQLAlchemy engine, SQLModel sessions, cache functions
  - `utils.py` — SISTER portal browser automation (run_visura, run_visura_soggetto, etc.); `run_visura` is two-phase (see "Data extraction")
  - `result_parsers.py` — pure parsers for the composite portal cells (`RA/103`, `Proprieta' per 1/2`, name + birth data, `visImmSel`, owner radios)
  - `xml_ingest.py` — visura XML → typed document tables (`building_*`, `land_*`, `property_groups`, `ownership_mutations`, `property_owners`, …) + backfill
  - `cadastral_values.py` / `omi_quotes.py` / `land_registry_kpis.py` / `valuation_docs.py` — valore catastale (IMU base) and indicative OMI estimate
    on the subject-visura page, and the data behind `/valuation`. OMI quotes come from the local `omi` database (`public` schema;
    `OMI_POSTGRES_DSN`); OMI has no land quotes, so terreni get the cadastral value only. Details and gotchas: `docs/valuation.md`
  - `/persons` and `/companies` — one archive table (`templates/subject_index.html`, `static/js/subject_index.js`, `kind` = person|company).
    **The server does the work**: the HTML carries only aggregates (`database.subject_overview`: card totals + widest/max values per column,
    used to size the columns), `<route>/index.json` returns one page (`database.query_subject_profiles`: search `q`, column filters
    `f_<field>` with `>10`/`10-50` for numbers, sort, `page`/`size` ≤ 500, all SQL over the `p` CTE of `_subject_profile_ctes`; ETag → 304) and
    `<route>/index.csv` the whole filtered list. Tabulator runs in remote mode; sort, filters, search and ranking links live in the URL
    (`?q=&sort=&dir=&f_<field>=`, e.g. `?f_land=%3E5&sort=cadastral_value_share&dir=desc`), the shown columns are remembered per browser,
    under 768 px it renders cards (server-paged), ★ toggles `PUT <route>/<code>/favorite`. **Tags** (`subject_tag`, migration `20261127_subject_tags`)
    group subjects: private to their owner (favorites are also per user); only system-derived automatic tags are shared. Identity = casefolded `tag_key`, max 40 characters, 20 per subject.
    `tags` is a `text[]` column of the `p` CTE; the table filters with `?tag=<tag>` (`-` = no tag; also searched by `q`), the Tag column's chips set
    that filter, its pencil does `PUT <route>/<code>/tags` (`{"tags": [...]}` replaces the list; same editor on the profile page,
    `catasto/_subject_tags.html`), and "Gestisci i tag dei risultati" does `POST <route>/tags/bulk?<same query>` (`{"action","tag","expected"}`:
    every row the filter matches, all pages; 409 if the count changed, max 5000). `GET <route>/tags.json` lists the tags with counts; the CSV has a Tag
    column (` | `-separated). Automatic tags (PVP roles, owners of auctioned properties, politicians, companies unknown to the cadastre): `scripts/tag_subjects.py`, dry run by default, `docs/subject_tags.md`. When adding a column, add it to the `p` CTE,
    `SUBJECT_*_FIELDS`/`_SUBJECT_SORT_SQL`, `_profile_from_row`, the JS `defs`, and the CSV columns. Holdings and valori catastali (full and pro quota, IMU base) are stored in `subject_holding`
    (`database.refresh_subject_holdings`, refreshed by `save_response` for each subject search; `sister db backfill holdings` rebuilds all;
    `unvalued` = properties with no computable value, `unknown_share` = properties counted 1/1 for lack of a quota, `searched_at` = the search the
    figures come from; company totals sum every registry record sharing the P.IVA, so ANAS-like entities are inflated). A search by code returns no
    name: `subject_names.py` + `sister db backfill names` fill code-only subjects from the batch lists (`inputs/**/*.md`, backups
    included) and, if `OPENDATA_DATABASE_DSN` is set, from opendata managers/shareholders (fill-only, never overwrites a name)
  - `omi_zone_overview.py` — `/omi/valuation` zone overview: OMI quote history, variations, yield, successor hint, ISTAT/MEF/Eurostat
    context from the `omi` and `aecs4u-stats` databases (`docs/valuation.md`)
  - `pdf_typst.py` + `typst/visura.typ` + `GET /documents/<id>/pdf` — PDF of a visura (subject or property), typeset with **Typst** (`typst` package, no browser):
    `build_context` turns the page data (xml_parsed, `doc.view`, `subject_land_registry_kpis`, parcel geometries) into plain JSON, the template only reads
    `data.json`, so no visura text is ever Typst source. Browser print uses `static/css/pages/document_visura.css` (A4 landscape); the theme's blocked
    `onclick="window.print()"` is now `data-aecs4u-print` (theme.js) with a fallback in `sister_actions.js`. Page-level polish (labels, headings, dates, aria) is `static/js/document_visura.js`.
  - `client.py` — VisuraClient async HTTP client
  - `batch.py` — `query batch` engine: JSON/CSV/Markdown submission file → validated plan → runner with retries, journal and `--resume` (format: `docs/batch_format.md`, schema `docs/batch_submission.schema.json`)
  - `batch_markdown.py` — the Markdown form of the same file (`inputs/*.md`, `<!-- sister-batch-table -->` tables, legacy codici lists); read by `batch build-list|run-list|prune-list|convert-list` and `query batch` (`docs/batch_markdown_format.md`)
  - `mcp_server.py` — optional local MCP server over stdio; wraps `VisuraClient` and `query_forms.py`
  - `cli.py` — Typer CLI with query, db, and top-level commands
  - `building_kmz.py` + `building_overrides.json` — OSM footprints → 3D KMZ (extruded volumes, roads, optional gabled roofs);
    served by `/3d/kmz`, drawn by `/3d` (`templates/building.html`, `static/js/building_kmz_viewer.js` with self-hosted
    three.js; "Vista realistica" uses the procedural textures in `building_textures.js`). Verified facts (floors, roof ridges,
    facade palette) per OSM way go in the overrides file; the Google 3D tiles view needs `GOOGLE_MAPS_API_KEY` (see `.env.example`).
    Google Earth/Street View imagery is only looked at by eye, never traced or copied into the model.
- **`tests/`** — pytest test suite
- **`alembic/`** — Database migrations
- **`data/`** — documenti, dossier e output generati
- **`docs/*.dot` / `*.svg`** — flowcharts of the query flows (`property_visura_workflow`, `person_search_workflow`); `docs/data_extraction.md` lists what each form returns and where it is stored
- **`scripts/`** — Start script + bulk query scripts
  - `query_recrowd_proponents.py` — bulk `/api/v1/visura/persona-giuridica` for all Recrowd proponents
  - `ade_login.py` — SISTER login in the shared Chrome (`--close` frees a stale session)
  - `build_dossier_graph.py` — owner ↔ property graph crawler (`docs/dossier_graph.md`)
  - `build_pdf_parseable_batch.py` / `run_pdf_parseable_batch.sh` — batch for PDFs without a parseable companion (`docs/pdf_parseable_batch.md`)

## Key commands

```bash
# Log in to SISTER first (CIE approval); the service only attaches to that session
uv run sister app login            # --close frees a stale session
# Start service
./scripts/start.sh

# Run tests
uv run python -m pytest

# CLI
uv run sister health
uv run sister query search -P Roma -C ROMA -F 100 -p 50 --wait
uv run sister query soggetto --cf CF_DI_ESEMPIO --wait
uv run sister workflow run --preset due-diligence -P Roma -C ROMA -F 100 -p 50
uv run sister db migrate
# Fill the structured tables from data already stored (responses JSON, XML documents); idempotent, writes to the app schema
uv run sister db backfill            # projections + xml; `xml --force --limit N` to redo some documents
# Optional local MCP server for LLM clients
uv sync --extra mcp
uv run sister-mcp
# Owner <-> property graph (resumable; see docs/dossier_graph.md)
uv run sister build dossier-graph --seed <CF|PIVA>
```

## MCP server

- Setup and client configuration: `docs/mcp_server.md`. The server is optional and uses local stdio; it does not start
  the browser or log in to SISTER. The API service and an authenticated portal session must already be running.
- Query discovery and validation come from `query_forms.py`; submissions go through `VisuraClient.submit`.
- Keep the `list_queries` → `preview_query` → explicit user confirmation → `submit_query` flow. Previews expire after
  15 minutes and are single-use. The normal submission path reuses an earlier answer when available; `force=true`
  bypasses that behavior and may incur another fee, so use it only when requested.
- `get_request` and `search_history` can return personal and property data. Treat their results as sensitive. CAPTCHA
  solving remains a human action in the active browser session.

## Development conventions

- Package manager: `uv` (not pip directly)
- Run commands with `uv run` prefix
- Tests: `../.venv/bin/python -m pytest -p no:logfire --continue-on-collection-errors` (`uv run` and the logfire plugin fail in this checkout); fixtures in `tests/fixtures/` (`portal_forms/` = saved SISTER forms, `single_step/` = anonymised results)
- Service default port: 8025
- Database: PostgreSQL configured with `SISTER_DATABASE_DSN_LOCALHOST` for development/local environments and `SISTER_DATABASE_DSN_NEON` for `ENVIRONMENT=production`/`prod`/`staging`; the service, batches and Alembic use the same selection.
- All internal imports use relative imports (e.g., `from .database import ...`)
- CLI entry point: `sister` (registered in pyproject.toml as `sister = "sister.cli:run"`)
- Auth config: `.env` file with `ADE_USERNAME`, `ADE_PASSWORD`, `ADE_AUTH_METHOD=cie`

## Portal session and running jobs

- The service **never logs in by itself**: it attaches to the SISTER session left open in the shared Chrome
  (`BROWSER_CDP_ENDPOINT`) by `sister app login`. One session per user ("Utente gia' in sessione" → `ade_login.py --close`);
  it expires after about 30 minutes and is lost when Chrome restarts. Details: `docs/portal_session.md`.
- `scripts/start.sh` runs uvicorn with `--reload` by default (edits to `*.py`/`*.html` restart the service). Reload watches every `*.py`
  (including `scripts/` and `tests/`) and can drop an in-flight request: use `scripts/start.sh --no-reload` for demos, batches and crawlers. A restart does
  **not** log out (CDP mode).
- **A SISTER session lasts ~30 minutes from the login, whatever the activity** (measured 2026-10-26: 29.6, 29.8 and 30.4 min;
  the keep-alive does not extend it). Run bulk work with `sister batch run-session --batch <dir> ...` right after the login:
  it checks the browser, starts the service, drops answered rows and wrong codici fiscali from the plans, proves the session with
  one real search, runs `query batch --resume --stop-at <deadline>` and stops the service. `sister batch progress <dir>...` shows the
  progress bar. The deadline is `--minutes` (26) after the login time `sister app login` records in `logs/sister_login.json`
  (or `--logged-in-at`, else now): no row starts after it, a row still running `--grace-seconds` (60) later is interrupted.
  `query batch` stops by itself at the first expired-session answer (never retried; the other rows stay pending) and exits 75.
  "Answered" is per kind of query (`sister/answered.py`): a search does not answer a `soggetto-documento`, a stored `vs_`
  document does not answer a search, Storica rows always stay; the plan is copied to `<dir>/backups/` before pruning.
- **The service never logs in by itself** (`SISTER_AUTO_RELOGIN=false`, `browser._ensure_authenticated`). aecs4u-auth's keep-alive
  marks a healthy session invalid whenever its province-menu test runs on a result page, and its answer to that was a recovery and then
  a CIE login in the user's tab, waiting for a phone approval nobody expected and blocking the worker. The check now tries the
  recovery navigation (back to the Visure page) and otherwise fails with "Sessione SISTER scaduta o non valida".
- `query batch --resume` does not resend a row whose answer was SISTER's own "NESSUNA CORRISPONDENZA" (`batch.FINAL_ERRORS`);
  a codice fiscale with a wrong check character (`sister/fiscal_code.py`) is answered by SISTER with a confirmation page and
  is reported the same way, never confirmed. A failed search keeps its page in `logs/errors/<request id>.html`.
- **A subject search must cover Fabbricati and Terreni (`tipo_catasto=E`).** The generic route `/api/v1/visura/{search_type}` used to default to `T`,
  so every `soggetto-immobili` of 2026-10-26/27 (335 subjects) listed only Terreni and a "nessuna corrispondenza" was not final (a subject with
  fabbricati only got it). Now `E` is the default for `soggetto-immobili`/`soggetto-documento`; `run_in_session.answered_codes` ignores answers
  with another `cadastre_type`, and `prune_plan` writes `tipo_catasto: E` into the plan rows. `run_in_session.py` shows a live bar
  (all plans, SISTER session time left, rows still possible; `batch_progress.Dashboard`).
- **"Tipo richiesta" (Attualità / Storica)** of the subject forms is `tipo_richiesta` (`attualita`|`storica`, default the portal's Attualità), set by
  `utils._select_tipo_richiesta`, which raises if the form lacks the control; `sister batch build-list --tipo-richiesta storica` puts it in a plan.
- Speed: the time of a search is SISTER's own answer (~1.2 s per page, 4-6 pages). Measured 2026-10-26: no gain from blocking/caching
  static files (`SISTER_CACHE_STATIC`, off) nor from waiting for `load` instead of `networkidle` (`SISTER_FAST_NAV`, off: more errors);
  `SISTER_PAGE_LOG_FAST` (on) skips the HTML/screenshot of every step, `SISTER_ACTION_TIMEOUT_SECONDS` (15) shortens a failing row.
  Waiting: `GET /visura/{id}?wait=N` (≤ 30 s) holds the poll until the answer is stored and the client uses it (`VISURA_LONG_POLL`,
  25; 0 = fixed `VISURA_POLL_INTERVAL` polls, which made a ~7 s search show after 10 s). The worker pauses
  `SISTER_REQUEST_PAUSE_SECONDS` (2, was hard-coded) between portal requests: lower it only after a real run.
- Operational endpoints need `X-API-Key` when `API_KEY` is set (CLI: `VISURA_API_KEY`).
- Web UI routes (including `/`, `/profile`) **fail closed** (`sister/web.py::_require_auth`): browsers are redirected to `/auth/login?next=…`,
  other clients get 401. Only an explicit `REQUIRE_AUTHENTICATION=false` (dev) lets anonymous requests through; `.env` is `true`
  and `tests/conftest.py` sets the switch for the suite. Local logins: `local_users.txt` (outside the repo).
- **Templates must not use inline event handlers** (`onclick="..."`): the CSP blocks them (`script-src` needs the per-request nonce,
  no `'unsafe-inline'`). Use `data-click|change|input|dragover|dragleave|drop="fn.path"` (+ `data-args='[...]'`, see
  `static/js/sister_actions.js`) and put `nonce="{{ csp_nonce }}"` on every inline `<script>` (macros take it as a parameter).
  Fonts and all JS/CSS libraries are self-hosted (`sister/static/vendor/`); do not add CDN URLs (CSP `connect-src`/`script-src` are `'self'`).
- Hardening: CSRF for cookie-authenticated browser requests (`sister/csrf.py`, token derived from the auth cookie; the
  `csrf_token`/`csrf_input()` template helpers and `static/js/sister_csrf.js` add it), per-path rate limits (`/auth/*` 20/min,
  rest 600/min, per socket peer), nonce-based CSP outside `/docs` (`sister/security.py`), opt-in admin gating via
  `ADMIN_USERS` (Browser Control, imports, rescans), hashed passwords in `local_users.txt` (`sister app hash-password`).
  Sign-in/out/password-help pages are SISTER's own (`sister/auth_pages.py`), mounted before the package's.
- Core front-end assets are self-hosted in `sister/static/vendor/` (official Bootstrap 5.3.2, Font Awesome 6.5.0,
  Tabulator 6.3.1, Chart.js 4.4.4 — do not use crowdaction's trimmed CSS copies; fonts are local too). Map views request
  tiles from OpenStreetMap, Esri and OpenTopoMap; the Google 3D map is loaded only after the visitor chooses it. Subject
  map fallbacks may geocode unmapped parcel addresses in the background; `/3d` address searches run on form submission
  or when opening an address-specific link. Results are cached server-side; geocoding can be disabled with
  `SISTER_GEOCODING=off`.
- `OPENDATA_API_URL` (workflow storage, separate service) is called with a 1 s connect / 4 s total timeout and a 30 s circuit
  breaker (`web._opendata_get`); when it is down `/workflows` shows a notice instead of stalling.
- Environment: keep `httpx` below 1.0 (`pyproject.toml` pins `<1`; 1.0 pre-releases have no `AsyncClient` and break `VisuraClient`).
  Test baseline 2026-10-11 (`/opt/venv/.aecs4u_venv/bin/python -m pytest -p no:logfire --continue-on-collection-errors`):
  863 passed, 52 failed, 4 collection errors (825 passed with the same 52/4 on 2026-10-10). DB tests run on a throwaway local schema (`tests/pg_isolation.py`: `fresh_db` fixture; skipped
  without a local PostgreSQL; never touches the app schema). All remaining failures/errors are roadmap features absent from `sister/`:
  browser dispatch (12), client contract (5), ontology (3), workflows (3), request jobs (9), section-extraction jobs (16),
  `no_match` result status (4), and 4 test files importing missing helpers (`find_best_option_matches`, `_run_with_network_json`, `_request_job_outcome`).
- `/dossiers` is open to every signed-in user with per-user contents (`web._dossier_scope`): admins see all; others see the unit
  dossiers of documents they purchased (only those documents + their own Drive files; shared cloud/local files stay admin-only) and
  query-response dossiers about a granted subject or a parcel of their documents. Detail/file routes answer 404 outside the scope;
  the 3D viewer routes stay admin-only.
- **Prices live only in the database** (table `price`, model `db_models.Price`, module `sister/prices.py`, migration
  `20261219_price_list`). One row per product: `document`, `subject:person|company`, `query:<api path>` (paid queries: OpenAPI
  equivalent in `base_eur` + `uplift_pct`, 22 = VAT, credits at 100 per euro), `ade:<kind>` (AdE fees; `measured_on` older than
  30 days makes a mortgage quote refuse, `ade_tariff.measured_rate`). Nothing else may carry a price: no `SISTER_*_PRICE_*` /
  `*_CREDITS` environment variable, no euro amount in a template (`tests/test_price_list.py` guards both), no OpenData lookup
  (OpenData's `/api/pricing` prices OpenData's own API). Rows load at startup and every 60 s into an in-process snapshot so the
  synchronous readers (`purchases_billing`, templates) never wait on the database; before the first load there is no price and
  the paid action stays unavailable. Edit with `sister db prices` / `sister db price-set` (live within a minute); the page
  `/prices` renders the list (supplier cost and margin for admins only). Stripe's own price object must match the `amount_eur`
  of its row: the row's `stripe_price_id` is what is charged, `amount_eur` only what is shown. Tests set a list with
  `tests/price_fixtures.use_prices`.
- The interactive API docs (`/docs`, `/redoc`, `/openapi.json`) require sign-in like the web UI (`main._docs_auth`); `/health` stays public.
- Saved results are kept in the database indefinitely. `RESPONSE_TTL_SECONDS` (6 h) only governs the in-memory cache; deleting
  database rows is opt-in via `DB_RETENTION_SECONDS` (default 0 = never). (It used to reuse the cache TTL, which silently purged
  jobs/responses older than 6 h every minute.) After switching the selected SISTER database DSN to an empty database, rebuild jobs/responses from
  `outputs/` with the admin "Importa output" button on `/results`; it is idempotent.
- Logins: `LOCAL_USERS_FILE` (in `.env`) points at `local_users.sister.txt` — hashed, mode 600, git-ignored (`local_users*.txt`). Regenerate or add users with `sister app hash-password <user>`; plain entries still work but log a warning.
- Static files: SISTER's own `/static` assets revalidate via ETag (no long cache); only versioned `aecs4u-theme` assets are immutable.
  Presentation formatting (dates, money, enum labels) lives in `sister/display.py` as Jinja filters.
- **`/persons/<cf>` and `/companies/<piva>` are one "Visura Soggetto" page** (`catasto/entity.html` → local `catasto/visura_soggetto_archive.html`,
  groups per comune with the Fabbricati/Terreni tables). The saved soggetto query (*elenco immobili*, `web._subject_query_profile`) is the
  top-level source: `web._subject_tree_with_elenco` adds its units as groups ("da elenco", one per comune and F/T) to whatever a stored
  visura lists, and the visura wins for the units it has (classamento, owners, ownership timelines, KPIs/OMI are computed on the
  visura's own tree). Mappe: the map shows every parcel of the elenco; visure, planimetrie, ispezioni and owners per parcel are the
  "Documenti per particella" section (`subject_hub.documented_parcels`, only parcels with something archived). Without a visura the
  page is the elenco alone (`_render_query_only_subject`). Elenco groups are split like a visura's, by comune, F/T and the subject's
  right and share, and carry a synthetic `IntestazioneGruppo`, so the valuation (valore catastale, quota/diritto) runs on them
  (OMI estimates need parcel positions: only for the visura's own buildings). The groups are `<details>` accordions
  (`visura_global_filter.js` opens/hides them with the filter). The archive summary (`subject_hub.summary`: coverage cards, provinces,
  what is still to request, other searches) replaces the theme's stat cards. `/persons|/companies/<code>/pdf[?document=]` is the PDF of
  that very page (`as_pdf` in `_web_subject_profile`), the PDF button is always injected by `catasto/entity.html`.
- **Parcel map** (`land_registry` `document_parcel_map.js`): the installed package (0.1.4, root-owned) lacks the no-outline fix and
  marker clustering, so `main.py` serves SISTER's copy from `sister/static/land_registry/` at the package URLs; the source is
  `../land-registry` (copy it over after editing; drop the override when a release has both). The hub map looks every parcel up in
  chunks in a background task (`web._hub_parcel_map`, first chunk 40 parcels, each finished chunk is published at once and served as increments
  `?after=N` by long poll; the script draws them as they arrive, `applyData`), data at `/<persons|companies>/<code>/parcel-map.json?k=<key>` (rebuilt from the saved search when the key is gone, e.g. after a restart). View and layers sit in the URL
  (`?map=lat,lng,zoom&layers=l-sheets,…`).
- **Shared templates live in `aecs4u-theme`** (`catasto/forms|results|ispezione_ipotecaria|omi_valuation|visura_*.html` (`omi_valuation` = `/omi/valuation`, built from `components/omi_zone_overview.html`), `components/{hero,nested,timeline,
  table_filter,kpi_card,related_links}.html`); they extend `base_template`, which `main.py` sets to SISTER's `_base.html` (sidebar). Sister
  keeps only SISTER-specific pages. Edit those in `../aecs4u-theme`, then bump the theme in `uv.lock`; SISTER's `display.py` filters are
  required by `catasto/ispezione_ipotecaria.html`.
- UI audit and its fixes: `docs/ui_audit_2026-10-09.md` (§1b = what changed / what is left, mostly in the aecs4u-auth/theme packages).
- Each query sets its SISTER office through `_set_office` (NAZIONALE for persons/companies, the province for
  property queries) and verifies it; a multi-step flow calls it again to change level.

## Known issues

- `query mappa` (EM): Different form layout, submit button selector doesn't match
- `query ispezioni` / `ispezioni-cartacee`: navigation works, result extraction is unverified (ISP returns 0 rows)
- Mandatory form inputs the portal enforces: `sezione` (comuni with sezioni, e.g. Ravenna) for export-mappa/originali,
  `particella` for elaborato, `tipo-nota` for nota; `elenco` needs a second limitation (handled by category groups)
- PostgreSQL migration in progress: SQLModel stores datetimes as timezone-aware UTC (naive values are rejected);
  `visura_properties` / `cadastral_subjects` inserts currently fail with null `id` (does not block results)
- Tests: `tests/test_client_contract.py` (workflow/`reuse_cached`/`request_documents`), `test_browser_dispatch.py`,
  `test_ontology.py` and the DB-backed suites fail or error for features/fixtures not present yet (baseline 2026-10-06: 595 passed, 21 failed, 83 errors)
- Browser automation tests are deprioritized — do not suggest adding them

## CAPTCHA

The SISTER CAPTCHA (`input[name='inCaptchaChars']`) appears only on the document-request form (Tipo di visura →
Inoltra): `/Visure/vimm/InoltraRichiestaVis.do`, `/Visure/vimm/TipoVisura.do`, `/Visure/vpf/TipoVisura.do`. Not seen on
login, navigation, search or result pages; no saved evidence for ispezioni, mappa, originali, fiduciali, nota, partita,
indirizzo or ipotecaria. It is never automated: `_wait_for_captcha` raises `CaptchaRequired`, polling reports
`needs_human`. Details and limits: `docs/captcha_pages.md`.

## Single-step queries

Defined once in `sister/query_forms.py` (portal input → parameter, submit metadata); the CLI commands,
CLI batch, `/forms` and the generic API route are generated from it and submit through
`VisuraClient.submit`. To add a query or an input, edit that table (see `docs/query_forms.md`); do not hand-write
CLI options or web params. `uv run python -m pytest tests/test_query_forms.py` checks the spec against the
saved portal forms in `tests/fixtures/portal_forms/`. `QueryForm.documents` (`optional` = `search`/`intestati` unless `richiedi_documenti=false`, `always` =
`visura-storica`, `soggetto-documento`) marks the queries that request documents (CAPTCHA by hand, repeats may be charged): the CLI help and
`--dry-run`, and the MCP `list_queries` (`requests_documents`) show it. `validate_params` also rejects values the portal does not know
(`tipo_catasto`, `tipo_richiesta`, `vista`) and an input whose mode (`requires`) is explicitly set to another value.

## Data extraction (two phases)

- `run_visura` (`search` / `intestati`) reads **all HTML first** (immobili list, then the Intestati page of every immobile,
  `_read_immobili_intestati`: no CAPTCHA, the list stays valid after *Indietro*) and **requests documents second**
  (`_request_visura_documents`: the *Tipo di visura* form is the only CAPTCHA page, and SISTER forgets the list after each
  *Inoltra*). `richiedi_documenti=false` (CLI `--richiedi-documenti false`) stops after phase 1. One *Visura per Soggetto* per immobile,
  never the same codice fiscale twice per run; a CAPTCHA nobody solves ends as `needs_human` with `documents_pending`.
  A request is `requested` only when the portal says so (`_confirm_request_submitted`: page "Attesa" + "Richiesta inoltrata"; the
  CAPTCHA field disappearing is not proof): otherwise it is `unconfirmed` with a reason, listed in `documents_unconfirmed`.
- **Few page visits per query** (`utils._open_search_form`, `_OFFICE_APPLIED`): the applied office is remembered per tab and the
  left menu (`Persona fisica` / `Persona giuridica`) is on every page of a flow, so a query starts from the page the previous one
  ended on (menu link → form → *Ricerca* → [omonimo] → *Immobili*), not from SceltaServizio + Cambia Ufficio. A different office,
  a dead page (`login.jsp`, `sessione_scaduta`) or a form that does not show falls back to the full path. A subject with several
  provinces goes *Indietro* to the province table for the next one (`run_soggetto_immobili`, `open_list(from_list=True)`) instead of
  repeating the whole search. A `no match` answer costs two loads. The per-request session check of `aecs4u-auth` opens SceltaServizio,
  so `browser._ensure_authenticated` trusts a good check for `SESSION_RECHECK_SECONDS` (120, 0 = every request) while the tab is on a
  live SISTER page. Measured 2026-10-26: 4-7 s for a no-match, ~7 s with properties (was 11 s / 13-22 s). Verify changes with a real run.
  **Batch runs: set `SESSION_RECHECK_SECONDS=1500`** (in `.env` since 2026-11-07). At 120 s the package check opened SceltaServizio about
  every two minutes and the next row took the full path (Cambia Ufficio → Applica → menu link), which failed in 4 of 9 starts on 2026-11-07
  (15 s timeout, then a retry: +20-60 s; normal rows take ~8 s, that run did ~4 rows/min). When the menu link bounces back to SceltaServizio,
  `_wait_for_search_form` now presses it once more at once instead of waiting 15 s (unit-tested with a fake page, **not yet seen on a live run**).
- `save_response` projects the JSON into the tables via `database._project_response`: owners are tied to *their* property
  through `result_id` (the owner↔property views join on it), composite cells are split with `result_parsers`, terreni use the
  portal's `ha/are/ca` and `Reddito dominicale/agrario` columns, each row keeps its own catasto. Downloaded XML also fills the
  typed tables (`xml_ingest.ingest_visura_xml`, called from `_persist_flattened_xml`). Details: `docs/data_extraction.md`.
- **Only the `.p7m` is stored; its XML is never extracted next to it.** The signed content is read in memory
  (`utils._p7m_payload`, used by `_parse_visura_xml`, the document page, `missing_pairs`, `xml_ingest._complete_content`).
  Older runs left `<stem>.xml` and a bare `<stem>` per `.p7m`, and the folder imports indexed them as extra documents;
  `sister documents cleanup-xml` removes them (dry run by default, verifies each file against the payload, backs up first).
- **Every stored document includes its ISO request date** (`vs_att_<CF>_CE_2026-10-06.p7m`: the date, never the time;
  `utils._unique_document_stem`). A same-day repeat adds the practice id after it (`_2026-10-06_T265733_2026`). A PDF and a
  P7M are separate requests and can carry different dates, so pair them with `utils._document_key(stem)` (the stem without
  the date), never the exact stem. Existing files were renamed with `sister documents rename-date` (plan + DB
  backup in `<data>/backups/`, `--revert <plan.json>` undoes it). `.meta` files are never renamed.
  `sister documents normalize` re-derives names from content (office/comune/`al` date of a subject visura, `sto`/`ter` of
  a property visura), then collapses same-day repeats with the same content (quarantine folder + DB rows, dry run by default)
  and lists the names that still cover different contents. After removing files by hand run
  `sister documents reconcile` (dry run by default): it drops the rows/aliases of a deleted `.p7m` only when a
  surviving file has the same XML as the row, never a row that has extraction results its equivalent lacks.
- **`query batch` never re-sends a submitted row on `--resume`** (it re-polls the journaled request ids; a repeat can be paid twice) and
  validates the whole file before sending. After changing `query_forms.py` or `batch.py` models regenerate the schema:
  `sister query batch-schema -o docs/batch_submission.schema.json` (`tests/test_batch.py` fails on drift).
- **`sister query ...` / `query batch` do not silently re-run an answered query** (the service reuses an identical request only
  for `RESPONSE_TTL_SECONDS`, 6 h): with `?reuse_previous=true` it returns the previous answer marked `stale`, and the CLI asks
  "Download it again?" (default no; `--yes` downloads, `--no` reuses, without a terminal the answer is no; `--force` = `--yes`).
- **When a query's flow changes, regenerate its flowchart**: `cd docs && dot -Tsvg <name>.dot -o <name>.svg` (edit the `.dot`).
  `property_visura_workflow` covers `search`/`intestati`, `person_search_workflow` the persona-fisica flow; the per-preset SVGs in
  `sister/static/images/workflows/` follow the `aecs4u_workflow` step lists.
- Schema: `20261010_xml_typed_columns` adds the 7 link columns that `visura_xml_models.py` defined but no migration created
  (`land_parcels.location_id`, `ownership_mutations.reference_location_id`, `property_owners.subject_id/right_id`, …); before it every
  typed XML insert failed on a migrated database and only `document_xml_nodes` was kept. A model column added without a migration
  is invisible to the throwaway test schema (built from the models), so **add the Alembic revision together with the model change**
  and bump `DATABASE_REVISION` only after `alembic upgrade head` has run. Still open: the catasto comune code (`visImmSel`, XML
  `CodiceComune`) has no column in `visura_properties`; `feedback_*` drift comes from `aecs4u-domain` 0.17.0.
- The document page (`/documents/<id>`) renders `doc.view` from `sister/visura_view.py` (current state, history by period,
  ownership acts newest first) through `catasto/visura_story.html` (aecs4u-theme); the generic `xml_parsed` dict is only used for the
  "Dati completi" dump and as fallback. `IndiceMutazione` runs oldest→newest in Terreni and newest→oldest in Fabbricati.
- Browser flow changes in `utils.py` cannot be exercised without a live SISTER session; verify them with a real run
  (`search ... --richiedi-documenti false` first: no CAPTCHA).

## Multi-step due-diligence workflows

See `docs/document_due_diligence_batch.md` for document-derived property jobs and natural-person portfolio jobs, launch order, and paid-step gates. The `portfolio` workflow performs subject lookup, property expansion, ownership-history expansion, timeline, and risk steps; `portfolio_ipotecaria` is a separately gated paid step. A workflow run reuses identical free query submissions and reports cache hits; paid inspections and document downloads are excluded, and `force=true` bypasses reuse. Owner expansion is capped by `min(max_fanout, max_owners)`. Query steps return captured `page_visits` with structured results for normal response persistence. The Richieste step exposes metadata and IDs for rows with a `Salva` link, but omits session-bound download URLs; document downloading remains a separate action.

## Persona giuridica queries

Companies must use `POST /api/v1/visura/persona-giuridica` with `{"identificativo": "<vat_number>", "tipo_catasto": "E"}` — **not** `/api/v1/visura/soggetto` (persona fisica). The SISTER portal has separate forms for natural persons vs legal entities. A code usually has **many registry records** (SISTER lists them first): the query opens every record and appends all the
properties into one result (`omonimi`, `omonimo*` on each row, `incompleta`/`omonimo_prossimo` when it stopped early; `run-list` continues
it, see `docs/data_extraction.md`).

## Recrowd integration

- DB: configure `RECROWD_DATABASE_DSN` with the Recrowd PostgreSQL connection for this script.
- 97 proponents with VAT numbers; VAT comes from `COALESCE(recrowd_proponent_company_details.vat_code, recrowd_proponents.vat_number)`
- Bulk query: `uv run python scripts/one_off/query_recrowd_proponents.py` — queries all 97 sequentially, saves progress to `outputs/recrowd_soggetto_<timestamp>.json`

## Code style

- Line length: 120 (configured in ruff/black)
- Python 3.12+ (`pyproject.toml`)
- Async throughout (psycopg, async SQLAlchemy, asyncio)
- CLI commands use `asyncio.run()` to call async client methods
- f-string log calls avoided in favor of `logger.info("msg: %s", var)` style
