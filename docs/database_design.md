# Flat, normalised database design

Status: the normalized schema is live in the `sister` database. Revision `20261203_schema_identity_flatness` adds
canonical subject/property identities, normalized holding provinces, and moves calculation result JSON to the archive.
Revision `20261204_billing_transaction_self_reference` adds the validated self-reference from wallet transactions to
their related transaction rows.
Revision `20261028_istat_municipalities` moves
municipality lookups to the shared ISTAT foreign table; its schema is configured by `DATABASE_ISTAT_SCHEMA` and
defaults to `DATABASE_SCHEMA` (`sister`). The application reads its `numeric_code` keys.

Files: `alembic/versions/20261024_flat_normalised.py` runs the SQL in `alembic/sql/20261024_flat_normalised/`
(`01_dedup` → `02_schema` → `03_load` → `04_validate` → `05_views` → `06_swap`; `07_down` is the downgrade).
ER diagram: `docs/schema_flat.svg` (regenerate with the command at the end).

## Rules

- **Flat**: one typed column per fact. No JSON or text blobs in the working schema, no EAV tree, no `x_json` copy of
  child rows, and no polymorphic "one of these three parents" columns. A 1:1 table is appropriate for a true subtype
  (such as `mortgage_inspection` for `document_extraction`) or to keep an archive payload outside the working schema.
- **Normalised**: every real-world thing exists once and is referenced by a typed key (ISTAT numeric code for
  municipalities; local keys for cadastral units, subjects, right kinds, and registry offices). Composite source text is split into typed columns: a share `1/2` is two
  integers, `R.Euro:1704,31` is a `numeric`, `dd/mm/yyyy` is a `date`, `RAVENNA (RA)` is a comune.
- **Integrity in the database**: local relations have foreign keys and indexes; natural keys are unique
  (`NULLS NOT DISTINCT` where a part may be missing). The shared ISTAT foreign table is the municipality authority;
  PostgreSQL cannot enforce foreign keys to it.
- **Raw payloads live elsewhere**: response JSON, the XML node tree, extraction JSON, calculation results and document
  text live in `sister_archive`. Billing provider metadata remains in its billing-owned tables because that package
  owns and evolves that contract; it is the documented JSON exception in the active schema.

## Identity registries and derived province lists

`subject_profile` is the parent identity for per-user favorites, notes, grants, purchases, and shared tags. Those
relations retain their own lifecycle and audit columns while sharing one typed `(subject_type, subject_code)` key.
`property_asset` is the canonical parent for per-user cadastral valuations, OMI selections, sizes and preferences.
Its version 1 typed cadastral fields use the same hash algorithm as the UI asset key. Existing hashes are retained as
version 0 unresolved identities because the original fields cannot be reconstructed from a one-way hash; the next
identity-bearing save resolves each row, and the application rejects any identity whose hash does not match.

`subject_holding_province` stores one province per row. The subject profile/archive query still returns a sorted,
comma-separated province string for compatibility, and derives the count from the child rows. `calculation_snapshot`
keeps searchable fingerprints and timestamps; the structured result is paired by the same composite key in
`sister_archive.calculation_snapshot_payload`.

`property` and `result_owner` use composite foreign keys so a result must belong to the same request as the row. When a
subject record is present, its subject key must match the row's subject key. The natural cadastral-unit key remains
SISTER-specific: the sibling domain package's `PropertyKey` omits cadastral type and section and is not interchangeable
without changing identity semantics.

## What was wrong

| Problem | Where | Size |
|---|---|---|
| Same place stored as several rows (`"PALERMO "`, `Palermo`, province `PA` vs `PALERMO`) | `cadastral_locations` | 4290 rows → 3266 units |
| Same real place spelled out again in 8 tables | `building_identifiers`, `land_parcels`, `ownership_mutations`, `related_parcels`, `mortgage_inspection_properties`, … | 8 tables |
| Ownership data in two shapes | `visura_owners` vs `property_owners`; the latter's inline text columns were 100 % blank | 6690 rows |
| Person data in three places | `cadastral_subjects`, `document_subjects` (all columns blank but `subject_id`), mortgage parties | |
| 1:1 tables with a three-way parent column | `building_classifications` / `_identifiers` / `_surfaces` | 1369 parents, each with exactly one of each |
| JSON/EAV copies of data that also exist as columns | `visura_responses.data`, `page_visits.*_json`, `document_xml_nodes`/`_attributes` (270k rows, 58 MB) | |
| Text where a type belongs | shares, dates (`dd/mm/yyyy`), incomes, consistency, planimetria, birth dates | most `text` amounts and dates |
| Dead columns | 50+ always-blank columns | |
| Mixed key types | `text` request ids next to `bigint`/`integer` | |
| 28 `enum_*` tables fed by triggers | accept any value, so they enforce nothing | |

## Deduplication (step 1)

Runs first, is idempotent, and logs every removed row in `dedup_audit.removed` (table, removed id, kept id, reason).
Foreign keys are repointed to the surviving row before anything is deleted.

| Table | Removed | Why |
|---|---|---|
| `cadastral_locations` | 604 | same place after trimming whitespace / folding case |
| `cadastral_subjects` | 10 | no fiscal code, same identity (or same name + birth date as a subject that has one) |
| `property_owners` | 5 | same subject and right twice in one mutation |
| `visura_documents` | 3 (+ their row trees) | same file under `/data/…` and `/mnt/mobile/data/…` (symlink) |

Left alone on purpose: repeated requests (history), the same owner in different responses, 79 groups of documents
with identical content (that is `sister documents normalize`, it deletes files), 4 mutation pairs that differ in
`reference_location_id`.

The load then merges more, by normalised key: 420 more units (province spelling), 9 rights, 2 owner rows, 13 geometry
cache rows. These are counted in `04_validate.sql`.

## The new model

```
sister.municipalities ◄── cadastral_unit ◄── request ──► request_result ──► result_owner ──► subject, ownership_right ──► right_kind
   ▲            ▲    ▲           ▲  ▲                           │
   │            │    └── property ┘  └── page_visit ──► form_element, error
   │            │
   │            ├── document ──► document_subject, document_address, document_extraction ──► mortgage_inspection ──► party ──► subject
   │            │       │                                                                                          └─► property ──► cadastral_unit
   │            │       ├── property_group ──► building_unit ──► building_unit_related_parcel
   │            │       ├── land_parcel ──► land_parcel_classification
   │            │       └── ownership_mutation ──► mutation_owner ──► subject, ownership_right
   ├── parcel_geometry_cache
   └── cadastral_parcel_coordinate
```

| Legacy | New |
|---|---|
| `cadastral_locations`, `geographic_places` | `cadastral_unit` + `sister.municipalities` (province abbreviation, Belfiore code) |
| `cadastral_subjects`, `document_subjects`, mortgage party identity | `subject` (+ `document_subject`) |
| `ownership_right_catalog`, `ownership_rights` | `right_kind`, `ownership_right` (share as numerator/denominator, real dates) |
| `visura_requests` + `visura_responses` | `request` (response columns inline; `data` → `sister_archive.request_payload`) |
| `visura_results`, `visura_properties`, `visura_owners` | `request_result`, `property` (typed amounts), `result_owner` |
| `visura_documents` + `document_metadata` | `document` (relative `file_name`, `land_registry_office`), content → archive |
| `building_addresses`, `property_groups` | `document_address`, `property_group` |
| `building_units` + `building_current_states` + `building_classifications` + `building_identifiers` + `building_surfaces` | `building_unit` (`is_current` distinguishes the current state) |
| `related_parcels` | `building_unit_related_parcel` |
| `land_parcels`, `land_classifications` | `land_parcel`, `land_parcel_classification` |
| `ownership_mutations`, `property_owners` | `ownership_mutation` (always has a `document_id`), `mutation_owner` |
| `page_visits`, `_form_elements`, `_errors` | `page_visit` (no `*_json`), `page_visit_form_element`, `page_visit_error` |
| `activity_log` (jsonb) | `activity_log` + `activity_log_attribute` (one row per leaf), jsonb → archive |
| `document_structured_extractions` | `document_extraction` (jsonb → archive) |
| `mortgage_inspections` + `_liens` + `_titles` | `mortgage_inspection` (one row; `lien_*`, `title_*` columns) |
| `mortgage_inspection_units` + `_properties` | `mortgage_inspection_property` |
| `cadastral_map_geometry_cache` | `parcel_geometry_cache` keyed by `(feature_type, comune_id, section, sheet, parcel)`; `lookup_key` was the concatenation of those columns |
| — | `cadastral_parcel_coordinate` keyed by cadastral code, section, sheet and parcel; stores WGS84 points with source provenance (parcel geometry or an exact ANNCSU address match) |
| `document_xml_nodes`, `_attributes` | `sister_archive.document_xml_node`, `_attribute` |
| 28 `enum_*` tables + trigger | `CHECK`s for closed sets; lookup tables for `request_type` (display label and description, with `request_type_tag` categories), `document_type`, `cadastral_category`, `land_quality`, `activity_action`, mortgage vocabularies |
| `sister_owner_index`, `sister_property_index` (matviews), 13 views | not rebuilt; 7 flat views (below) |

Read views: `v_cadastral_unit`, `v_property`, `v_result_owner`, `v_property_owner` (one row per pair and link scope),
`v_document_cadastral_unit`, `v_cadastral_unit_index`, `v_visura_cadastral_polygon`. The jsonb context builders
(`v_sister_request_context`, `v_sister_document_context`, `v_sister_owner_property_links`) are gone: join the child tables.

## Judgement calls to review

1. **Comuni.** Provinces appear as codes and names (`PA`/`PALERMO`); names map to codes, `NAZIONALE` (an office level) is
   not a province. A name seen with exactly one province gets it where the source left it blank. Belfiore codes come
   from the data; where several names claim a code, and for codes the data never names, `sister.municipalities` decides
   (used only if the shared table exists; ISTAT spellings are converted to the portal's: `FORLÌ` → `FORLI'`). A comune seen
   under an old and a new province (Monza MI/MB) is one row under the province that holds its code. Result: 295 comuni,
   294 with a code (`OLBA (SV)` is the exception). Provinces that ISTAT now lists differently (MI→MB, SS→OT) keep the
   province the portal reported.
2. **Shares are reduced**: `1000/1000` → `1/1`, `500/1000` → `1/2`; this merged 9 rights.
3. **Categories** `A02` and `A/2: ABITAZIONI…` are one code `A/2` (with description in `cadastral_category`); classes
   lose leading zeros (`01` → `1`) and have no lookup (open vocabulary).
4. **Dropped as redundant or never populated**: `property_owners` inline text, `land_parcels`/`building_identifiers`/
   `related_parcels` inline location text, `ownership_mutations.ref_*` text (the code lives on `comune`),
   `visura_requests.cost_*`, `visura_properties.province`/`municipality`, mortgage `*_original`, `raw_*`, text interest rate,
   and the derived counts `unit_count`/`party_*_count`. Header fields that the XML defines are kept even where every
   current row is empty or constant (`requester`, `registry_view_type`, `service_type`, `liquidation_units`, historical
   areas, `mutation_date`), so a document that fills them is not silently truncated. Originals remain in `sister_legacy`
   and `sister_archive`.
   `ownership_mutation.is_current` replaces the `mutation_index = 'current'` marker (602 rows) now that the index is an integer.
5. **Mortgage parties become `subject` rows** (3 new subjects; matched by fiscal code first).
6. **Timestamps**: `requested_at` is read as Europe/Rome local time; 21 date-only values become midnight.
7. **Document paths** are stored as `file_name` only; the documents directory is configuration, not data.
8. **`subject.name`** keeps the portal's display name; `last_name`/`first_name` stay optional because the source lacks
   them for 182 persons.
9. **Search matviews** were not rebuilt (`sister_property_index` took over 10 minutes to refresh); rebuild over the new views if wanted.

## Application alignment

The application models map municipality data to `sister.municipalities` by default; projection, XML ingestion, result queries,
document views, and map-cache writes all use ISTAT `numeric_code` values. Tests build an isolated copy of the shared
municipality rows in a throwaway schema.

## Shared municipality reference

SISTER stores `sister.municipalities.numeric_code` in the existing `comune_id` columns and joins to the shared foreign
table. PostgreSQL does not support foreign keys referencing foreign tables, so these integer columns are indexed but
not constrained to that relation. Foreign and historical birthplaces that have no current ISTAT row are retained in
`subject.birth_municipality_text` and `subject.birth_province_code`. The previous local dimension is retained as
`comune_pre_istat` only so the migration can be downgraded; application queries do not use it.

## Other shared reference data

The mapped `sister.municipalities`, `sister.provinces`, and `sister.regions` are already foreign tables, so there is no
local municipality or region lookup table to replace. `territory_province` is the one direct local duplicate: its 110
province codes and names match `sister.provinces`. Keep it as the local foreign-key target for courts, Conservatoria
offices, and cadastral office listings; PostgreSQL cannot enforce those foreign keys against the foreign table. The old
`comune_pre_istat` table is a rollback snapshot, not an active lookup. `court_municipality`,
`conservatoria_municipality`, `request_province`, and `subject_holding_province` hold office coverage or SISTER result
data, not reusable ISTAT dimensions.

SISTER has no local OMI quote or OMI reference tables to replace. OMI quote reads use the separate `omi` database
(`omi.zone_municipality`, `omi.zone_version`, `omi.quotation_fact`, and its reference tables). The local
`property_omi_selection`, `property_omi_override`, `manual_property_valuation`, and `property_valuation_preference`
tables contain per-user choices or values; they are not copies of OMI source data. Mapping OMI tables through FDW could
be considered if SISTER needs cross-database SQL joins, but it would not replace these user-owned tables.

## Saved valuation cases

Revision `20261215_valuation_case_workflow` adds user-owned `valuation_case` rows, normalized cadastral assets and
rights (`valuation_case_asset`, `valuation_case_asset_right`), and append-only scenario headers
(`valuation_case_scenario`). Each scenario's JSON snapshot is kept in `sister_archive.valuation_case_scenario_payload`;
the typed tables support account-scoped filtering and the archive keeps the evidence used by a report together. The
snapshot currently contains cadastral identity/facts and visura rights only. OMI quotes, manual asking-price records,
and transaction comparables are excluded until their storage, export, and report-use rights are established.

The source document FK is `ON DELETE SET NULL`; its ID and source label remain in the archived scenario snapshot for
provenance. User ownership is keyed by the stable auth identity used by existing per-user valuation preferences. The
case tables are app-owned and do not belong in `aecs4u-domain`; scenario payloads follow the `sister_archive` pattern
used for other large or immutable source evidence. The migration is part of the checkout but has not been applied to a
database as part of this implementation.

The billing wallet transaction table has a real self-reference: `related_transaction_id` identifies another row in
`billing_transactions`. Migration `20261204_billing_transaction_self_reference` enforces it. Purchase and coupon
`wallet_tx_id` columns remain soft references because the configured wallet backend may be PostgreSQL, Redis, or
in-memory storage; a PostgreSQL foreign key would reject valid IDs from the other backends.

## Databases that ran the first variant (including live)

The first variant of `20261024_flat_normalised` was applied to the live database on 2026-10-23. Auditing every lossy
conversion afterwards found two defects: the 602 `mutation_index = 'current'` markers became NULL, and XML header fields that
the visura schema defines (`requester`, `registry_view_type`, `service_type`, `liquidation_units`, historical areas,
`mutation_date`) were dropped as "dead" because every current row was empty or constant. The corrected SQL fixes both for
fresh runs, and `04_validate.sql` now fails if a Belfiore code, an index cast or a marker is lost. (A third suspected defect,
units losing their comune, was checked and does not exist.) Databases that already ran the first variant take
`20261026_flat_normalised_fixes`, which restores both from `sister_legacy` (ids were preserved), ensures the durable request
job table exists on databases already stamped at the earlier revision, and is idempotent. It was checked by reproducing the
first variant on a copy, applying the fix, and comparing it with a database built from the corrected
migration: same columns, mutations, document headers, 3266 units with the same comune codes, same row counts. It was applied to
the live database on 2026-10-23 after a `pg_dump` and `alembic stamp --purge 20261024_flat_normalised` (the live stamp named a
revision that is not in the tree).

The swap and the downgrade now move only the relations named in the migration, so tables added by other migrations
(`sister_request_jobs`, …) stay in `sister`.

## Applying it

1. Back up: `pg_dump -Fc sister > sister_pre_flat.dump` (step 1 deletes rows; downgrade does not restore them).
2. Stop writers (service, batches), then `alembic upgrade head`. It is one transaction: any failed check in
   `04_validate.sql` rolls everything back.
3. The previous layout is in `sister_legacy`. `alembic downgrade -1` swaps it back (rows written after the upgrade are lost).
4. When nothing reads `sister_legacy` any more: `DROP SCHEMA sister_legacy CASCADE`.

Verified on a `pg_dump` copy (about 12 s): 73 reconciliation checks (row counts, NULL-parity of every link, totals of
income/area/file size), upgrade → downgrade → upgrade, and an audit of the result (no JSON columns, a primary key
and an indexed foreign key everywhere, 59 foreign keys). `20261030_request_jobs_fk` adds two more (`sister_request_jobs` → `request`,
`request_type`). Tables left without relations on purpose: `sezioni_extraction_jobs` (standalone job store), `parcel_geometry_cache`
(keyed by ISTAT `comune_id`, a foreign table), `comune_pre_istat` (rollback snapshot), `alembic_version`, `spatial_ref_sys`.

## Local schema cleanup (2026-11-10)

The localhost `sister` database also contained an abandoned `empty` schema from the
older import layout: 16 tables, all with zero rows, and eight sequences. Its
cadastral and feedback tables had no application schema mapping or incoming
cross-schema dependencies; some still referenced `sister_legacy` tables. The
`sezioni_extraction_jobs` table duplicated the active `sister` job store. No
localhost foreign-table mapping referenced `empty`.

[`drop_unused_local_schema.sql`](../scripts/one_off/drop_unused_local_schema.sql)
removes only those named tables and sequences. It locks the tables before checking
that they are empty and uses `RESTRICT` throughout. Unexpected relations,
populated tables, or external dependencies abort the transaction. Run it using
the `psql --single-transaction` command in the script header, after a full backup.
The script is idempotent when `empty` is already absent.

The cleanup was rehearsed with rollback, including a populated-table refusal
check, then committed and checked again. All 146 retained tables/materialized
views kept their exact row counts (2,010,735 rows total); retained relation OIDs,
ACLs, 742 constraints, and all 33 view/materialized-view definitions were unchanged.
The archive, legacy, audit, energy export, and cadastral-sales support schemas
remain available for their existing consumers and history.

The private, Git-ignored full backup is
`backup_original/schema_consolidation_20261110/sister_before.dump`; the same
directory contains its archive listing and before/after catalog/count inventories.
To recover only the removed schema on this database:

```bash
pg_restore -w -h 127.0.0.1 -U postgres -d sister --exit-on-error \
  --schema=empty backup_original/schema_consolidation_20261110/sister_before.dump
```

## Regenerate the diagram

```bash
psql "$DSN" -At -f docs/schema_flat.sql > docs/schema_flat.dot && dot -Tsvg docs/schema_flat.dot -o docs/schema_flat.svg
```
