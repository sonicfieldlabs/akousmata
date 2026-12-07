# Changelog

## 0.10.3 — 2026-12-07

- Workspace binding reads Khipu's canonical names. The workspace id and
  generation come from `KHIPU_WORKSPACE_*`, with `TELAR_*` and
  `LISTENINGSTACK_*` still read; requests are admitted with `X-Khipu-*`,
  `X-Telar-*` or `X-Centaur-*` headers, and two spellings with different values
  are refused. Calls to other owners send both `X-Khipu-*` and `X-Centaur-*`.
- Built on `akousma` 0.11.2, whose store waits up to 30 seconds for a busy
  database. Superseded vendored wheels removed.
- Unit-tested; not runtime-qualified with a model.

## 0.10.2 — 2026-12-01

- Read-lock elimination: `relation_index.ensure()` and
  `research_proposals.ensure()` check schema readiness read-only before
  acquiring `BEGIN IMMEDIATE`, eliminating write-lock storms on read-only
  `open_store()` and `GET` requests. `_revision_index()` scans only rows where
  `revision_of IS NOT NULL`.
- Watcher cross-process safety and poison resilience: `watcher.run_once()`
  acquires a cross-process `fcntl.flock` lockfile (`.watcher.lock`) and an
  in-process run lock, writes `watcher-state.json` via unique `mkstemp` +
  `fsync` + `os.replace`, prevents duplicate threads after `stop()`, and
  dead-letters poison records while advancing the durable cursor.
- Security and server hardening: `GET /api/audio/{id}` restricts file serving
  to canonical objects inside `store.objects_dir` and passes `verify=False` to
  avoid full-file SHA-256 re-hashing on every byte-range slice; `GET /api/events`
  runs SQLite polls via `asyncio.to_thread` with a `(created_at, akousma_id)`
  keyset cursor so same-second records are never dropped; `POST /api/records/{id}/listen-again`
  closes SQLite before the up-to-240s Oída HTTP call and preserves source
  `location` and `audio_route`; `POST /api/records/{id}/forget` avoids running
  `reconcile_derivatives()` twice on `SpectralStore`; `list_records()` pushes
  `representation_record` exclusion into SQL before `LIMIT`/`OFFSET`.
- Bundles and acoustic index: `bundles.import_bundle()` commits non-1.9 imports
  in a single `BEGIN IMMEDIATE` transaction (rolling back cleanly on mid-bundle
  failure) and adds schema `1.9.0` adapter handling; `acoustic.Index` enables
  SQLite `WAL` mode and `busy_timeout=5000`, and `Service.query()` prunes and
  scans vectors once per sound query via `search_many()`.

## 0.10.1 — 2026-11-14

- The navigator opens a tab from its address, and the Runs tab one run:
  `/?tab=runs&run=<session id>`. An unknown tab or run leaves the page as it opens.

## 0.10.0 — 2026-11-04

- 0.10.0: runs and listening circuits, on akousma 0.11.0. `GET /api/runs` lists
  kept run memories; `GET /api/runs/{session}` returns one run's memory and every
  circuit step its records carry, in time order; `PUT /api/runs/{session}/memory`
  keeps a run's memory compare-and-set on the revision its writer read (a stale
  writer gets 409, an invalid memory 422; the workspace binding applies);
  `GET /api/circuits?source_key=` recalls every move made at one source across
  runs; `GET /api/records/{id}/circuit` returns one record's circuit and whether
  the records its moves name are available, forgotten or unavailable. A new Runs
  tab draws a run as cords (sources), knots shaped by layer (general, focused,
  corrective, sounding, recall, closing) and ties between sources, with the
  run's memory and a table of its moves.

## 0.8.3 to 0.9.1 — 2026-10-09 to 2026-10-13

- Package 0.8.3 with owner request admission and atomic validated settings.
- Enforced owner host and mutation-origin admission across the application,
  preserving workspace binding. Default access requires loopback clients;
  non-loopback startup requires explicit allowed hosts and bearer authentication.
  Forwarded authority headers are rejected and Uvicorn proxy interpretation is
  disabled.
- Validate settings before applying any part of a patch. Saves now serialize
  thread/process updates and atomically replace private files; malformed stored
  fields fall back safely while other valid fields survive. Invalid requests
  return diagnostics without echoing private input or non-finite values.
- Report keyless OpenAI-compatible endpoints as configured when a model is set,
  matching the existing completion adapter's local-provider support.
- Exclude private transaction directories, bundle receipts and settings staging
  files from repository-local Git candidates.

- After the bundled 0.8.2 wheel: private bundle import is restoration,
  not publication admission. Unknown consent and expired, future or unknown
  receiving claims stay in the restored record; the receiving store's forgetting
  ledger still refuses; receipts say `admission: private-restoration` and
  `grants_imported: false`. `python -m akousmata_app.server` now registers every
  route before it starts. The version still reads 0.8.2; the next wheel needs
  its own number.
- Reused the consent-aware pack pipeline with an explicit metadata allowlist.
  JSONL, wiki and previews share projections; unknown fields and unselected
  lineage cannot reappear. Exclusion details stay in the owner response, with
  a count stored outside the shareable archive.
- Added host-owned, field-scoped public grants bound to current source content,
  with revocation and consent rechecks. Imported metadata grants no authority.
- Added a separately mountable public router for projected records, filtered
  pagination and counts. Owner APIs remain local and private. Package and
  released akousma contract versions are unchanged.
- Fixed the calendar-season test to use a fixed creation date.

## 0.7.0 — Human and Machine Listening Accounts

- Added stable local human profiles with optional shared display names and
  private-by-default record identity metadata.
- Classified records from `auditum.listenings[].listener_type`, with exact
  listener-type and coarse human/agent/hybrid/plural-other/decision/legacy
  filters. Producer namespaces no longer stand in for listener identity.
- Added explicit human-record creation and additive revision endpoints. Only
  the locally owned, unique revision head is editable; machine listening and
  event cores remain immutable, while library curation stays a separate API.
- Added typed human-to-machine `response_to` links and verification-gated
  `same_source_as` links without manufacturing causal parentage.
- Made hearing self-attestation explicit. Notes and diary text can be stored
  without becoming evidence that a human heard an event.
- Raised the store floor to `akousma >= 0.7.0` / akousma spec v1.6 and bumped
  the application contract to `akousmata/v0.7`.

## 0.6.1 — Additive account integrity

- Raised the canonical store floor to `akousma >= 0.6.1`, which prevents
  silent replacement of listening/auditum accounts and requires fresh,
  existing revision targets.
- Kept navigator-owned metadata, consent, and kinship edits working under the
  protected store boundary.
- Expanded environment-file ignore coverage and exercised ear-swarm changes
  as additive revisions rather than in-place rewrites.

## 0.6.0 — Decisions, Absence, and Accountable Forgetting

- Added first-class akousma v1.5 / Earworm auditum v2 rendering across cards,
  details, graph nodes, deterministic wiki pages, and the accountability audit.
  Route and stop decisions remain attributable and show their reasons,
  authority, producer references, and receipts.
- Decision-only records are valid memories of a gate that closed before
  hearing. They render without audio or a listening count and are never
  mistaken for an empty or failed acoustic report.
- Forget now uses `earworm/forgetting-receipt/v1`, returns the content-free
  receipt to the caller, exposes a receipt index, and preserves Earworm's
  resurrection guard. Actor and reason are explicit; forgotten description,
  tags, location, and audio URI never enter the receipt.
- Plural listener counts no longer produce a false “ear swarm.” Only an
  explicit ensemble with influence edges, preserved permissions and
  disagreements, and a dissolution rule receives that name.
- Manual human memories and Listen again revisions now emit auditum v2 route
  decisions. Re-listening preserves Oída v0.3 temporal passes, provenance,
  route decisions, and honest absences; a pre-listening refusal cannot be
  converted into a listening revision.
- GERM is optional and unconfigured by default. Its controls and deep links
  appear only after a local URL is explicitly set.
- Contract `akousmata/v0.6`; store floor raised to `akousma >= 0.6.0`.

## 0.5.0 — The Accountable Library

- Added first-class akousma v1.4 auditum rendering: attributable listening
  routes, preserved disagreement, honest absence, scoped action authority and
  receipts, and revision lineage.
- Added `GET /api/audit/accountability`, card summaries, accountable and
  disagreement filters, health counts, wiki sections, and graph metadata.
- Manual human memories now declare an attributable auditum and explicitly
  record when raw audio was not retained.
- Changed “listen again” from mutation-in-place to a new `same_source_as`
  revision record. The earlier hearing remains intact.
- Kept legacy v1.x records valid and visibly named as legacy rather than
  treating missing newer fields as an error.
- Contract `akousmata/v0.5`; store floor raised to `akousma >= 0.5.0`.
- CI resolves the canonical Earworm/Python schema implementation from the exact
  v0.5.0 release tag, keeping the tested dependency boundary reproducible.

## 0.4.0 — Under Which Ethics

- **Covenant rendering (spec v1.3)**: records made under a listening covenant
  (AKOÚŌ v0.7's sovereignty layer) show it in a new detail section — the
  covenant's name, contract, lineage (`extends`), the rules that acted, what
  was withheld (counted and attributed to its rule, never described), and how
  many commitments the covenant carries. The block is producer-owned: the
  navigator renders and filters by it, never edits it.
- **Covenant filtering**: `GET /api/records?covenant=<id>` and a library
  filter chip — "everything listened under this covenant" is one click from
  any record; cards carry `covenant_id` and a ☖ marker.
- Withholding is displayed as honest absence, kept visually distinct from
  `undetermined`; unknown top-level fields continue to render in "more
  details" (the covenant block itself is now a known field).
- Exports: the covenant block travels — it contains identity, counts, and
  rule names by construction, never withheld content or the covenant's text.
- Contract `akousmata/v0.4`; store floor raised to `py-akousma >= 0.4.0`;
  29 hermetic tests.

## 0.3.0 — The Listening Map

- **Map view**: a hand-rolled Web-Mercator canvas (no map library) plotting
  where listenings happened — embedded Natural Earth 110m coastlines by
  default, pan/zoom/cluster/click-through to the library, and an **opt-in**
  OSM street-tile layer (off by default; the only remote call the UI can
  make, and it says so).
- **Geolocation (spec v1.2)**: records carry an optional consent-scoped
  `location {lat, lon, accuracy_m, altitude_m, label, source, captured_at}`.
  Manual memories and diary entries can attach it ("use my location" or
  typed coordinates); any record can be geotagged, corrected, or cleared
  from its new "place" section — location is listener-annotatable.
- **Capture rendering (spec v1.2)**: the `capture` block (direction
  past/future/live · window seconds · trigger) shows in the detail pane;
  the capturing app's account is displayed, never edited here.
- **Open records (spec v1.2)**: unknown top-level fields are preserved and
  rendered in a "more details" section instead of being invisible.
- **Privacy**: export packs strip `location` unconditionally — where someone
  listens is as sensitive as what they heard.
- **Performance**: kin-by-resemblance now scores against a cached corpus
  (invalidated on any store write) instead of re-parsing every record per
  detail open; the SSE change feed holds one store connection per subscriber
  instead of reconnecting every poll; `store.tags()` and `created_at`
  ordering ride the new py-akousma 0.3 fast paths.
- New endpoint `GET /api/map`; record cards gain `has_location`; store floor
  raised to `py-akousma >= 0.3.0`; 28 hermetic tests.

## 0.2.0 — Living with the Library

- **Constellations**: saved, ordered selections of memories playable as
  soundwalks; a forgotten member stays visible as honest absence.
- **Timeline of listening**: day/month/season/year buckets plus weekday and
  hour recurrence (season labels are meteorological conventions, not
  ecological claims).
- **Kin-search**: accountable resemblance per record from shared tags,
  description tokens, duration, stored DSP features, and already-computed
  local embeddings — every score carries its basis; no remote embedder is
  ever called.
- **Listening diary**: daily digests written into the wiki's diary layer.
- **Consent audit + export packs**: a consent overview, per-record consent
  updates, and sanitized exports (owned/licensed/public-domain only; local
  paths and secret keys stripped).
- **Listen-again**: send any record back through the Oída gateway
  (`oida/gateway/v0.2`) and file the fresh hearing as a new navigator-owned
  listening entry beside the old one.
- **Durable watcher**: persisted tie-safe cursor (via py-akousma
  `changed_since(after_id=…)`), offline-created records reconciled, diary
  digests refreshed, scheduled lint, live-editable intervals.
- Store floor raised to `py-akousma >= 0.2.2`; test suite grown to 25
  hermetic tests.

## 0.1.0 — The Listening Navigator (initial release)

- Local-first FastAPI app + vanilla static UI (oída's aesthetic) over the
  shared akousmata store: library with filters (app/origin/tag/text/time),
  audio playback, tag/note/summary editing, typed kinship editing, manual
  human listening events (heard-live or file, content-addressed), and forget
  with honest absence.
- Graph view: lineage (solid) + kinship (dashed) over the whole library or a
  memory's neighborhood.
- Wiki layer (llm-wiki pattern forked into sonic memories): deterministic
  record/tag pages, persistent topic pages, index.md catalog, log.md
  journal, ingest/rebuild/lint operations with store integrity via
  py-akousma verify().
- Auto-research sessions: deterministic traversal reports without any LLM;
  bounded BYOK research loops (OpenAI-compatible, Anthropic, or a local CLI
  agent via stdin) that file topic pages back into the wiki. SSE progress.
- Germ handoff links (sound / prompt / lineage) and a realtime store watch
  (SSE) so memories written by oída or germ appear as they happen.
- Requires earworm/packages/py-akousma >= 0.2.1 (tags, changed_since,
  forget).
