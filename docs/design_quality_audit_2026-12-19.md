# sister.aecs4u.com — Design & Quality Audit (2026-12-19)

**Scope.** Production site `https://sister.aecs4u.com`, reviewed live as a signed-in **non-admin user** (role "Utente")
and as an anonymous visitor. 63 URLs were swept (status, timing, size, HTML structure); 25 pages were reviewed visually
in light and dark mode; keyboard navigation, contrast, response headers, console and network were checked; findings were
traced to source where possible. No paid action, purchase, query submission or settings change was made.

**Limits.** The admin UI was not reviewed (403 for this account). Signed-in pages could not be rendered at phone width
(the Chrome window could not be narrowed), so mobile was checked on public pages in a 390 px Playwright viewport and
by reading the templates. Contrast figures are computed from rendered colours and should be spot-checked.

**Severity.** **P0** = blocks a core task or misleads users about security/data · **P1** = broken or clearly wrong
behaviour · **P2** = inconsistency or friction · **P3** = polish.

---

## 0. Executive summary

| # | Finding | Sev |
|---|---------|-----|
| 1 | **"Query", the first item in the main nav, is broken for every non-admin user**: `/forms` → HTTP 503 shown as raw JSON `{"detail":"Il listino delle query non è disponibile"}` | P0 |
| 2 | **Settings → Sicurezza shows invented sessions** ("Chrome on macOS – Rome", "iPhone 15 Pro – Last active 2 hours ago") with working-looking *Revoca / Disconnetti / Elimina account / Abilita 2FA* buttons | P0 |
| 3 | **OMI is not configured in production**: every valuation shows "Non stimabile: OMI non configurato (6)", and `/health` reports `degraded` | P1 |
| 4 | Non-admins get links to admin-only pages (`/dossiers`, `/results`) that end in 403, and the 403 page then draws a **signed-out** header ("Accedi") — *fixed, see §1.5* | P1 |
| 5 | Error handling only renders HTML for 401/403/404/500. Any 402/409/422/503 reaches the browser as raw JSON | P1 |
| 6 | Person profile page: **11 s cold, 2.2–3 s warm** server time, 249 KB of HTML for 8 properties | P1 |
| 7 | Language switch to "English" changes only the label: the UI stays in Italian, and the choice is lost on the next page | P1 |
| 8 | Contradictory data on the person profile (0 documents vs a linked `.p7m`; 7 vs 8 properties; map "5 of 6 parcels" vs archive "Mappe 0/6") | P1 |
| 9 | The CSP blocks Clerk bot protection on the login page (8 console errors per visit) | P1 |
| 10 | Broken Leaflet asset: `layers-2x.png` 404 → a blank white square on every map | P2 |
| 11 | The sign-in page has two email sign-in forms (Clerk, in English, plus the local form), three different logos and a "Sign up" link | P2 |
| 12 | Navigation gaps: no Dashboard (the "Dashboard" breadcrumb goes to `/documents`), Persone/Società not in the nav, the breadcrumb root is called Dashboard, Home or Documenti depending on the page | P2 |

What works well: strong security headers (HSTS preload, nonce CSP, XFO DENY, COOP/CORP, Permissions-Policy, nosniff);
a working skip link with a visible focus ring; one `<h1>` and `<main>` per page; no unlabelled inputs or images without
alt in the static sweep; no inline event handlers; gzip on assets, immutable caching for versioned vendor files; fast
lightweight pages (most < 100 ms server time, 15–45 KB HTML); consistent page header pattern (icon + H1 + subtitle +
action buttons); a careful dark theme; clear empty states with a next step on Favorites, Fascicoli and Notifiche.

---

## 1. Functional defects

### 1.1 P0 — "Query" (`/forms`) is unusable for non-admins
- **Seen:** clicking *Query* in the top nav shows a bare JSON document (Chrome "Pretty print" view) with
  `{"detail":"Il listino delle query non è disponibile"}`, HTTP 503.
- **Cause:** `_query_access_error` ([sister/web.py:18133](../sister/web.py#L18133)) returns 503 because the production
  price list has no `/visura*` entries. It also returns 503 when the wallet backend is `none` or `SISTER_LINK_SECRET`/`SECRET_KEY` is missing.
- **Impact:** the paid product, and the main reason to use the app, is unreachable. Every "invia una query" /
  "vai alle Query" link (Persone header, the subject archive's "Ancora da richiedere") leads to the same dead end.
- **Fix:** (a) configure the price list in production. (b) Render an HTML page in place of the JSON (see 1.4) that explains
  the problem in plain words ("Le query non sono ancora disponibili per il tuo account — contatta l'assistenza") and offers a way out.
  (c) Hide or disable the nav item, with a tooltip, while `_query_access_error` is set. (d) Add a startup check that logs or
  alerts when the price list is empty in production.
- **Resolution (2026-12-19, not yet deployed):** prices now live only in SISTER's own database (table `price`, migration
  `20261219_price_list`, `sister db prices|price-set`, page `/prices`). The six Sister queries are seeded at the OpenAPI
  equivalent + 22 %: `/visura/soggetto`, `/soggetto-immobili`, `/persona-giuridica`, `/soggetto-documento` € 2,318 (232 credits),
  `/visura` and `/visura/intestati` € 1,2078 (121 credits). Sister no longer asks OpenData for prices, so the OpenData outage
  below cannot make Query unavailable. Unpriced queries (`visura-storica`, `elenco-immobili`, maps, ispezioni, ipotecarie)
  stay unavailable to non-admins until a row is added. AdE fees measured on 2026-11-11 are now 38 days old and make mortgage
  quotes refuse (`mortgage_request_tariff_stale`) until re-measured: `sister db price-set ade:note --amount ... --measured-on ...`.
- **Production check (2026-12-19, read-only):** two faults, both outside the code above.
  1. The live `sister-service` has no `OPENDATA_API_URL`, so Sister asks `http://localhost:8024/api/pricing` and gets no
     answer. `.cloudrun.yml` now sets `https://opendata.aecs4u.com` (local change, not deployed).
  2. OpenData's own `GET https://opendata.aecs4u.com/api/pricing` answers 503 "A database error occurred". On the Neon
     project `opendata` (branch `production`), the live schema is `public`, whose Alembic revision is `20260607_refresh`:
     the 27 later OpenData migrations were never applied there. `public.openapi_pricing_tiers` therefore lacks
     `customer_cost_eur`, `customer_credits` and `is_active` (migration `20260907_consolidate_endpoint_pricing`), and the
     handler's query fails with `column "is_active" does not exist` (reproduced by hand). A schema `opendata` at
     `20261023_company_endpoints` has those columns, but it is a one-off copy from 2026-11-18 that the service does not
     write to (its `users`, `refresh_tokens` and `companies` are behind `public`), so pointing the handler at it is not a fix.
  - **Dry run (2026-12-19, Neon branch `dryrun-migrations-2026-12-19`):** `alembic upgrade head` fails at the first revision
    (`relation "company_full" does not exist`): `public` already has `companies`, so the schema was changed outside Alembic
    and its recorded revision (`20260607_refresh`) is stale. The 27 migrations cannot simply be run; production `public`
    was evidently built from the models, not from Alembic.
  - **Drift against the models (checked column by column on the branch):** only 8 tables are missing
    (`ref_cadastral_categories`, `ref_cadastral_groups`, `ref_mortgage_right_types`, `ref_property_natures`,
    `risk_company_top_negative_records`, `risk_patrimoniale_procedures`, `risk_patrimoniale_procedure_parties`,
    `risk_patrimoniale_procedure_party_roles`) plus 9 columns (`id` of 7 `ref_*` lookups, `ref_condition_states.is_active`,
    and the four pricing columns, now added). No migration creates them. OpenData logged no missing-relation errors in the
    last 7 days, so nothing visible depends on them yet. (An earlier version of this note listed billing columns; those
    came from the stale `opendata` schema copy, which the service does not use, and are not needed by the models.)
  - **Fix:** (a) DONE 2026-12-19: the four pricing columns were added to `public.openapi_pricing_tiers` on production
    (additive); `/api/pricing` now answers 200 with 401 rows; (b) no catalogue row is a Sister path (`/visura` or `/visura/...`; the
    existing ones are `/visura_catastale`) and no row has a customer price, so add at least `POST /visura/query` (Sister's
    shared fallback) with the price the business sets; (c) decide how to reconcile the rest (create the 8 tables and 9 columns, then stamp `alembic_version` at head).

### 1.2 P0 — Mock content in Settings looks real
- **Seen (`/settings#security`):** "Sessione corrente – Chrome on macOS – Rome, Italy" (the audit ran on Linux), "App mobile – iPhone
  15 Pro – Last active 2 hours ago" with a *Revoca* button, *Disconnetti tutte le altre sessioni*, 2FA (app/SMS) *Abilita*,
  and a red *Elimina account*.
- **Source:** hard-coded in the theme, [aecs4u-theme/…/account/settings.html:240-253](../../aecs4u-theme/aecs4u_theme/templates/account/settings.html#L240-L253).
- **Other placeholder tabs:** *Fatturazione* ("Dettagli del piano non disponibili"; all 4 buttons → `/dashboard/billing`
  = **404**), *Impostazioni API* ("Vai alle chiavi API" → `/dashboard/api-keys` = **404**), *Utilizzo e limiti*
  ("non ancora disponibili"), *Connessioni* (empty), *Personalizzazione* ("non ancora abilitata"). *Privacy e dati* offers a
  "Profilo pubblico" toggle although no public profile exists, and has **"Analisi utilizzo" on by default** (under GDPR,
  analytics consent must be opt-in).
- **Impact:** a user who sees an unknown iPhone session will think the account is compromised. Buttons that do nothing, or 404,
  on a security page destroy trust.
- **Fix:** take out every tab and control that has no backend. Take sessions from Clerk (`/v1/me/sessions`) or remove the card.
  Drop the SMS 2FA unless it exists. Turn analytics off by default. Point billing at the real wallet (`/profile` has the voucher redeem form).
- **Also:** `/settings` uses a different layout: **the main nav (Query, Documenti…) disappears**, the title format becomes
  "Impostazioni | Sister", and the footer changes (Legale/Supporto columns). It reads as a different product.

### 1.3 P1 — OMI valuations disabled in production
- Every OMI figure on a profile reads "Non stimabile: **OMI non configurato** (6); Categoria senza tipologia OMI (1)";
  the "Valore OMI fabbricati" card shows "Non disponibile". `/health` → `{"status":"degraded"}`.
- This leaks a server configuration state ("non configurato") into user-facing copy and removes a headline feature
  (`/valuation` explains the OMI estimate at length).
- **Production check (2026-12-19):** the service had no `OMI_POSTGRES_DSN`. The secret `REALESTATES_OMI_POSTGRES_DSN_PROD`
  exists (one enabled version) but only the default compute account could read it. On 2026-12-19 `sister-runtime@apps-aecs4u`
  was granted `secretAccessor` on it and `.cloudrun.yml` maps it to `OMI_POSTGRES_DSN` (not deployed). Not verified: that the
  DSN points to the `omi` database with the `public` quote tables, and that Cloud Run can reach it.
- **Fix:** deploy with `OMI_POSTGRES_DSN`, then check a profile and `/health`. Until then, use user-facing wording ("Stima OMI temporaneamente non disponibile")
  and hide the OMI cards rather than repeating the reason six times.

### 1.4 P1 — Error pages
- [sister/main.py:438-482](../sister/main.py#L438-L482) renders `error.html` only for 401/403/404/500. A browser gets
  raw JSON for **503** (`/forms`), **402** (insufficient credits), **409** (tag bulk conflict), **422** and **405**.
- **The 403 page draws a signed-out header** (an "Accedi" button, no nav) while the user is signed in: `_require_admin`
  raises before `request.state.user` is set, and nothing in `sister/` sets it, so `error.html` gets `user=None`.
- The 403 page's secondary button "Risultati" links to `/results`, which is **also 403** for this user.
- **Fix:** render HTML for every 4xx/5xx when the client accepts HTML. Resolve the user in the handler (re-read the
  auth cookie) so the header stays correct. Point the secondary action at `/documents`.

### 1.5 P1 — Links to admin-only pages shown to non-admins
`/dossiers`, `/results`, `/workflows`, `/admin*` and `/browser` return 403 `{"detail":"Admin role required"}`, yet non-admins see:
- the "Dossier" button in the Documents header ([templates/documents.html:47](../sister/templates/documents.html#L47));
- "i dossier in Dossier" in the glossary ([glossary.html:204](../sister/templates/glossary.html#L204));
- the Dossier breadcrumb on unit dossiers ([unit_dossier.html:12](../sister/templates/unit_dossier.html#L12));
- "Risultati" on the 403 page.

Wrap them in `{% if can_admin(user) %}`. The detail string is also in English ("Admin role required"), unlike the rest of the UI.

**Status (fixed 2026-12-19, not yet deployed):** `/dossiers` is now meant for every signed-in user, with per-user contents
(`web._dossier_scope`). Admins see everything as before. Other users see the unit dossiers of documents they purchased
(only those documents, plus their own Google Drive files; the shared cloud and local files of a dossier stay admin-only), and the
query-response dossiers about a subject granted to them or a parcel of one of their documents. Detail, raw-JSON and file
routes apply the same rule and answer 404 otherwise; the 3D viewer routes stay admin-only. `/results` links are hidden from non-admins, the 403 page's second
button now goes to Documenti, and `_require_auth` keeps the user on `request.state`, so error pages show the signed-in header.

### 1.6 P1 — The language switch does nothing
`?lang=en` sets the switcher label to "English", but all content stays Italian, and the next page shows "Italiano" again
(the choice is not saved). Either translate the UI and save the choice (cookie/profile), or remove the switcher.
The Clerk widget meanwhile is English-only (§3.1), so in practice the app is mixed-language.

### 1.7 P1 — Clerk bot protection blocked by CSP (login)
Every load of `/auth/login` logs 8 errors: `connect-src` rejects
`https://1-…-p.client.protect.clerk.com:{8443,18443,2082,992}/…/probe`. `*.protect.clerk.com` covers only one subdomain
level and no non-standard ports. Add `https://*.client.protect.clerk.com:*` (or the specific ports), or turn off
Clerk Protect if it is not wanted. Also note `img-src` lists `https://img.clerk.com` twice and the `/persons/index.json`
CSP has duplicate `'self' 'unsafe-inline'` in `style-src` plus `cdnjs.cloudflare.com`: the CSP is assembled differently
per path, which makes it harder to reason about.

### 1.8 P2 — Broken / dead links
| Link | Result |
|------|--------|
| `static/vendor/leaflet/images/layers-2x.png` (every map) | **404** → the layer-switch control is an empty white square |
| Settings → Fatturazione (4 buttons) → `/dashboard/billing` | 404 |
| Settings → API → `/dashboard/api-keys` | 404 |
| About → "Sito AECS4U" → `https://aecs4u.com/` | **TLS handshake fails** on the apex domain. *Fixed:* the link now points to `https://www.aecs4u.com` (valid certificate, HTTP 200) |
| `/sitemap.xml`, `/config` | 404 (JSON) |

### 1.9 P2 — `/documents/purchased` is reachable directly
Opening it with no payment context still says "Pagamento ricevuto. Grazie…" and highlights *Documenti* in the nav.
Show it only with a valid checkout session id, otherwise redirect to `/documents`.

---

## 2. Data presentation and consistency (person profile `/persons/<cf>`)

The subject page is the richest screen and the one with the most problems:

1. **Contradictions inside one page**
   - "Tutti i documenti del soggetto: *Nessun documento collegato… 0 documenti logici*", while "Variazioni di proprietà" links
     the archived file `vi_sto_AG_FG19_PT36_SUB9_…p7m`.
   - Header: **8 immobili**. "Variazioni di proprietà": **7 immobili**.
   - Map: "Trovate **5 di 6** particelle con geometria". Archive card "Mappe": **0/6** "documenti o geometrie in cache".
   - The map header names one comune ("LAMPEDUSA E LINOSA (AG)") for a subject with properties in AG and PA.
2. **Number formatting is inconsistent:** "671.893 €" (summary) vs "€ 671.893" (cards) vs "Valore pro quota (milioni €) 5"
   on the list (precision lost; 5 = 4.5–5.5 M). Use one `display.py` money filter everywhere, with the symbol on the same side.
3. **Raw portal strings:** "Proprieta' · quota 1/1" (apostrophe for the accent; should be *Proprietà*); comune names
   in UPPER CASE in groups but Title Case in the history ("LAMPEDUSA E LINOSA" / "Lampedusa e Linosa"); "Reddito agricolo
   (agrario)" in one card and "Reddito agrario" in another.
4. **Repeated, ambiguous group headings:** H2 "LAMPEDUSA E LINOSA E431" ×3 and "PALERMO G273 F" ×2 (split by share). Screen
   reader users get identical headings. Put the distinguishing share or foglio in the heading text, e.g. "Palermo · Fg 30 · quota 1/2".
5. **Error reasons as content:** "Non stimabile: OMI non configurato (6); Valore di mercato del terreno non disponibile: OMI non
   pubblica quotazioni per i terreni (1); Categoria senza tipologia OMI (1)" is repeated in four places. Say it once, in a
   footnote under the valuation block.
6. **Density:** a valuation grid of 10 cells, of which 4 say "Nessuno/a intestato/a al soggetto". Hide rights the subject does not
   hold and show them on demand.
7. **Map popup** stays open over the map while you scroll (sticky map). Close it when the panel scrolls, or open
   popups only on click.
8. **"Social" share button on a personal cadastral report**: the share title contains the codice fiscale
   ("Report completo del soggetto CNNC…"). Sharing personal data on social networks invites misuse. Remove it, or
   limit it to "Copia link" with a warning that the link needs sign-in.
9. **Breadcrumb** says "Documenti / Visura Soggetto" even when you came from *Persone*.

### Persons / Companies list (`/persons/`, `/companies/`)
- **Not in the nav** for non-admins: a user granted 28 subjects only finds them through deep links, while *Documenti*
  says "0 documenti disponibili — Non hai ancora documenti disponibili. Contatta l'amministratore…". Add "Soggetti" (or
  Persone/Società) to the top nav, and make the Documents empty state point to it when subjects exist.
- Filter toolbar layout: the tag select wraps alone onto a second row; "Gestisci i tag dei risultati", "Colonne" and "Come leggere le
  colonne" use native `<details>` triangles (▶), unlike the chevrons used elsewhere.
- The table header does not stick on scroll (28 rows already lose context). The horizontal scrollbar sits *above* the
  header. Column filter placeholders are cut off ("es. >" in *Età*).
- The *Codice fiscale* header and cells use a different (monospace) font and sit higher than the other headers; names use a different
  sans than the body (looks like Arial against Inter).
- The "Apri per codice fiscale" placeholder `RSSMRA80A01H501U` looks like a filled-in value (dark grey, monospace).
  Use a lighter placeholder or "es. RSSMRA80A01H501U".
- Stat cards: a red ⚠ for "Con formalità attive: 0" and a red € for a value draw alarm without cause; use neutral icons
  and keep red for non-zero risk.
- **Tags are shared by every signed-in user** (by design, see CLAUDE.md), and any user can bulk-tag. With several customers
  this leaks one user's labels (e.g. "debitore", "politico") to others and lets anyone change them. Scope tags per user or per
  organisation, or limit editing to admins.

---

## 3. Visual design and consistency

### 3.1 Brand and identity
- The product name is written **"Sister"** (navbar, footer, `© 2026 Sister`), **"SISTER"** (titles, login H1), and the
  Clerk card says **"Sign in to AECS4U"**. Page titles use three patterns: `SISTER - X`, `X | Sister`, `X — SISTER`.
- **Three logos** on the sign-in page: the cube logo (navbar), a house-and-gavel (auction) icon (hero), and a small version of the
  same inside the Clerk card. The landing hero uses Font Awesome `fa-landmark` (a government building).
- **Naming risk:** the service is called exactly like the Agenzia delle Entrate portal ("SISTER"), the landing page reads
  "SISTER — Estrazione automatica… dal portale SISTER dell'Agenzia delle Entrate", and its hero is a government-building
  icon. Users may take it for an official AdE service. Use a distinct product name/logo and add a visible "non affiliato
  all'Agenzia delle Entrate" line on the landing, login and about pages.

### 3.2 Layout systems
Three page widths and two shells are in use:
| Pattern | Pages |
|---|---|
| Full width (1500 px) | Documenti, Persone, Preferiti, Fascicoli, Valutazione, Guida, profile |
| Narrow centred column (~720 px) | Notifiche, Contatti, Pagamento ricevuto, Informazioni |
| Left-aligned card with an empty right half | Profilo |
| Separate shell (no main nav, different footer) | Impostazioni, Accesso |

The footer is centred on a narrower grid than the page content (left edge at ~310 px while the content starts at ~34 px),
has only three links (no Termini, Contatti, Guida), and its single "SISTER" column leaves the right half empty. The
auth/settings footer has a different structure (Legale / Supporto).

### 3.3 Breadcrumbs and navigation
- Root label: "Dashboard" (Documenti, Persone, Preferiti…), "Home" (Notifiche, Contatti, 3D, Pagamento), "Valutazioni"
  (Fascicoli), "Documenti" (profiles); none on Profilo, Impostazioni, OMI, Planimetria.
- "Dashboard" points to `/` → 302 → `/documents`, so on the Documents page the breadcrumb links to itself, and the
  "← Dashboard" buttons on Valutazione/Guida/Fascicoli go to Documents. Either build a real dashboard or rename to "Documenti".
- Nav item "Fascicoli" vs page title "I miei fascicoli di valutazione" vs breadcrumb "Valutazioni".
- `aria-current="page"` is set on four nav items but not on *Metodo di valutazione* and *Guida*
  ([_base.html:27-28](../sister/templates/_base.html#L27-L28)).
- **Orphan pages** (not linked from the nav): `/persons/`, `/companies/`, `/omi/valuation`, `/3d`, `/floor-plan`, `/property-3d`,
  `/glossary`, `/cheatsheet`, `/help`, `/landing`.
- **Mobile nav:** the non-admin top nav is a `flex-wrap` row of six buttons with no collapse/hamburger
  ([_base.html:19-29](../sister/templates/_base.html#L19-L29)). Below ~1100 px it wraps onto several lines inside the header.
  Use a Bootstrap `navbar-expand-lg` + offcanvas.

### 3.4 Components
- **Buttons:** at least five primary styles: flat blue (Cerca), blue→purple gradient (Riscatta crediti, Accedi con email),
  near-black gradient (Clerk Continue), outline (Esplora documenti), and the Favorites empty-state button stretched to full width.
  The *Riscatta crediti* button is as wide as its input (50/50 split). Keep it intrinsic width.
- **Radio buttons touch their labels** on `/property-3d` ("Tipo di sorgente"): no gap, and the control sits below the
  text baseline.
- **File inputs** are unstyled native controls ("Choose file / No file chosen" in the browser language) on `/floor-plan` and
  `/property-3d`, next to Italian labels.
- Category accordions on Documents use bold text, not headings (only H1 and the footer H2 exist), so screen-reader
  users cannot jump between categories. Make the category titles `<h2>`.
- Empty Documents page: six empty category accordions, each "Nessun documento in questa categoria", fill two
  screens. Collapse them all into one empty state when the total is 0.

### 3.5 Copy
- Internal jargon on user pages: "nel formato richiesto dal workflow **Ocular**" (`/floor-plan`), "Mappe 0/6 documenti o
  geometrie **in cache**", "0 **record/file DB**", "OMI **non configurato**", "da elenco".
- `/about` addresses developers ("API REST… FastAPI", "CLI — `sister` con oltre 10 tipi di query", "Repository
  GitHub" → the public repo `github.com/aecs4u/sister`). Decide whether the end-user About page should advertise the CLI and
  source code.
- Long explanatory paragraphs (Fascicoli info banner, Valori personalizzati, map legend: 9 lines) — trim them or move them behind
  "Come funziona".

---

## 4. Accessibility (WCAG 2.2 AA)

| Check | Result |
|---|---|
| Skip link | ✅ "Vai al contenuto principale", visible on focus |
| Focus indicator | ✅ 4 px focus ring on nav links/buttons |
| `lang` | ✅ `it` (but see §1.6: claims `en` content does not exist) |
| One H1 / main landmark | ✅ every page; ❌ `/valuation/cases` and `/settings/google-drive` have **two `<main>`**, the latter also a duplicate `id="main-content"` |
| Form labels / img alt | ✅ none missing in the static sweep |
| Heading semantics | ❌ Documents categories are not headings; ❌ repeated identical H2s on the profile; ❌ headings contain raw whitespace/newlines (`"BAGHERIA\n      A546\n      T"`) |
| Contrast, light mode | ✅ text mostly OK |
| Contrast, dark mode | ❌ primary-blue links and outline buttons at **3.4:1** ("Aggiungi ai risultati", "Solo le principali", "Tutte le colonne", brand "Sister"); need ≥ 4.5:1. Lighten `--bs-primary` for dark mode (e.g. `#6ea8fe`) |
| Target size (2.5.8) | ⚠ footer/legal links on the login page are under 24 px high on mobile; Leaflet zoom controls are 26 px |
| Map | ⚠ no text equivalent for the map beyond the legend paragraph; the "1 particella senza una posizione attendibile" list is the only non-visual route — good, keep it |
| Colour as meaning | ⚠ F/T pills (dark circles with one letter) carry no text alternative or tooltip |

---

## 5. Performance

| Page | Server/TTFB | HTML | Notes |
|---|---|---|---|
| `/documents` | 190–290 ms | 45 KB | 32 requests, 35 KB transferred |
| `/persons/` | 280 ms | 31 KB | table data via `index.json` |
| `/valuation`, `/guide`, static pages | 65–75 ms | 15–47 KB | ✅ |
| **`/persons/<cf>` (8 properties)** | **11.0 s cold**, 2.2–2.4 s warm | **249 KB** | 2 874 DOM nodes, 66 requests |
| `/persons/<cf>` (35 properties) | 3.0 s warm | 85 KB | |

- The profile is rendered in one server pass that computes valuations, history, holdings and the document inventory.
  Stream or lazy-load the heavy sections (Variazioni di proprietà, Tutti i documenti, Valori personalizzati), as the parcel
  map already does, and cache the per-subject computation (ETag on the saved search timestamp).
- The 249 KB page for 8 properties against 85 KB for 35 suggests the stored historical visura is inlined. Check that
  `doc.view` / timelines are not duplicated per group.
- **Deploy of 2026-12-19 (revision 00024):** `/persons/` and `/companies/` answered 500 after 53 s. The template called
  `it_money()` as a function (only the filter exists); the 53 s were the logger formatting every local variable of every
  frame (`tracebacks_show_locals=True`, 5000+ log lines, with personal and property data). Fixed: filter syntax, locals
  opt-in via `SISTER_TRACEBACK_LOCALS`, `tests/test_production_regressions.py`. `/health` was a permanent 503 on the
  web-only deployment; it now reports the database (200 `ok` / 503 `unavailable`).
- **Production stability (Cloud Run, 7 days to 2026-12-19):** no out-of-memory kill. Hourly p99 memory peaked at 45 % of
  the 512 MiB limit; at most 2 instances. The only failure was revision `sister-service-00018-sq9` (2026-12-18 19:49 UTC),
  which never started: `init_db` refused a database at `20261218_user_google_drive_oauth` when the image expected
  `20261216_mortgage_summary` (an older image deployed after a newer one had migrated). The next revisions (00019–00022)
  are healthy. Deploy images in commit order; the exact-match check is what made the old image stop instead of running
  against an unknown schema.
- Assets: gzip ✅; vendor files `immutable` ✅; SISTER's own JS/CSS are `no-cache` + ETag (one revalidation round-trip each
  per page, ~20 files). They already carry `?v=` stamps, so they could be `immutable` too.

---

## 6. Security and privacy observations (non-exhaustive)

- ✅ HSTS (1 y, preload), CSP with per-request nonce, `frame-ancestors`, XFO DENY, COOP/CORP same-origin, Referrer-Policy,
  Permissions-Policy, `nosniff`; anonymous requests to app routes and JSON endpoints redirect to login; `robots.txt` disallows all;
  `security.txt` present.
- ✅ The Persons archive is scoped to the subjects granted to the user (`get_subject_access_codes`).
- ⚠ `/health` is public and reports `degraded`, which tells anyone the deployment is partially broken. Return only
  `ok`/`503` publicly and keep component detail for authenticated callers.
- ⚠ `/landing` is public, while `/` sends anonymous users to the login page and `robots.txt` blocks indexing, so the
  landing page is unreachable for its audience. Decide whether it is a marketing page (link it from login, allow indexing) or remove it.
- ⚠ The login page offers **"Sign up"** (Clerk), but access to data needs an admin grant. New accounts land on an empty app with a
  broken Query page. Either turn off sign-up or design the onboarding (§1.1).
- ⚠ No cookie notice appears although `cookie-consent.js` loads and Clerk sets cookies. Check whether only strictly necessary
  cookies are set; if analytics are used (Settings says "Analisi utilizzo" is on), consent is required first.
- ⚠ "Social" share and "Invia email" on personal reports (§2.8). "Esporta con nomi" on Documents exports personal names.
  Add an export confirmation and an audit entry.
- ⚠ Shared subject tags across users (§2, Persons list).

---

## 7. Sign-in page (`/auth/login`)

- Two complete email sign-in paths on one page: Clerk's "Email address → Continue" card and, under "oppure accedi con
  email", the local "Email o nome utente / Password" form. Users cannot tell which one to use. Keep one (or put local
  login behind an "Accesso amministratore" link).
- Clerk card in English ("Sign in to AECS4U", "Welcome back!", "Continue with Google", "Don't have an account? Sign up") inside an
  Italian page. Set `localization: itIT` and the app name.
- Card-in-card: the Clerk card (with its own shadow) sits inside a bordered card.
- The header's "Accedi" button is shown on the sign-in page itself.
- "Termini di servizio" and "Privacy Policy" are black text without underline (not recognisable as links); "Privacy
  Policy" is English.
- ✅ Local form has `autocomplete="username"` / `current-password`, a password reveal button and "Password dimenticata?".
- Mobile (390 px): no horizontal overflow ✅.

## 8. Public landing (`/landing`, 390 px)
Renders cleanly on mobile, but: the hero illustration is just one large Font Awesome icon in a tinted box; the "Tipi di
ricerca" grid lists **"CLI"** as a search type; "Inizia" and "Accedi alla dashboard" go to login (no dashboard exists);
"Documentazione API" is promoted to anonymous visitors though `/docs` requires sign-in.

---

## 9. Prioritised fix list

**This week (P0/P1)**
1. Migrate OpenData's production `public` schema (pricing columns, §1.1), set `OPENDATA_API_URL` on Sister, configure the `/visura*` prices, and render `/forms` failures as a friendly HTML page; hide *Query* when unavailable.
2. Remove the mock sessions, SMS 2FA, placeholder Billing/Usage/API/Connections tabs and the "Profilo pubblico" toggle from Settings; analytics off by default; keep the main nav on Settings.
3. Deploy the `OMI_POSTGRES_DSN` mapping (secret access granted 2026-12-19) and verify; reword "OMI non configurato".
4. HTML error pages for every status; keep the signed-in header on 403/404; hide admin-only links (`/dossiers`, `/results`) from non-admins.
5. Fix the CSP for Clerk Protect; add the missing Leaflet `layers*.png` images (copy `images/` next to `leaflet.css`).
6. Fix or remove the English switch.
7. Profile performance: lazy-load the heavy sections and cache the subject computation.

**Next (P2)**
8. Reconcile the profile counts (documents, properties, map coverage) and use one money format; *Proprietà* with the accent; Title Case comuni.
9. Add *Soggetti* to the nav; point the empty Documents state at it; one breadcrumb root.
10. One sign-in path, Clerk in Italian, one logo; distinct product naming and an "unofficial" disclaimer.
11. Responsive top nav (collapse/offcanvas); sticky table header on Persone.
12. Dark-mode primary colour ≥ 4.5:1; make Documents categories headings; fix the duplicate `<main>`/IDs.

**Later (P3)**
13. One page-width system and footer; button style tokens; styled file inputs; radio spacing.
14. Cut the jargon and the long explanatory paragraphs; separate developer content (/about, landing "CLI").
15. Cache-bust SISTER's own static files as `immutable`; link to `www.aecs4u.com` (done); restrict `/health` detail.

---

### Appendix A — Route sweep (signed in as non-admin)

| Status | Route | Note |
|---|---|---|
| 302→200 | `/`, `/dashboard`, `/files` | all land on `/documents` |
| 200 | `/documents`, `/favorites`, `/valuation/cases`, `/valuation`, `/guide`, `/profile`, `/settings`, `/notifications`, `/contact`, `/persons/`, `/companies/`, `/about`, `/glossary`, `/cheatsheet`, `/help`, `/landing`, `/privacy`, `/terms`, `/3d`, `/omi/valuation`, `/documents/purchased`, `/floor-plan`, `/property-3d`, `/settings/google-drive`, `/docs`, `/redoc` | `/redoc` has no H1/main |
| **503 JSON** | `/forms` | §1.1 |
| 403 JSON/HTML | `/dossiers`, `/results`, `/workflows`, `/admin`, `/admin/*`, `/browser` | §1.5 |
| 404 | `/config`, `/sitemap.xml`, `/dashboard/billing`, `/dashboard/api-keys`, unknown paths | |
| 404 HTML (full page) | `/persons/<unknown cf>` | renders the archive page with a 404 status, which is fine but took 677 ms |
| 200 public | `/health` (`degraded`), `/robots.txt` (`Disallow: /`), `/.well-known/security.txt` | |

### Appendix B — Method
In-page DOM audit script (headings, landmarks, labels, duplicate IDs, contrast, target size, overflow, timings),
a same-origin `fetch` sweep of 63 URLs with DOMParser analysis, visual review in Chrome (light/dark), Playwright at 390 px for
public pages, `curl` for headers/compression/TLS, console and network logs, and source tracing in `sister/` and `aecs4u-theme`.
