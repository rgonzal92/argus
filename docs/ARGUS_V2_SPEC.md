# Argus v2 specification (Phase 0)

Status: approved 2026-12-09. Gap Card 1 answered A (all eight wheels install on the laptop). Cards 2 (A), 3 (D), 4 (A), 5 (A) and 8 (B) were answered on 2026-12-10 (section 15); cards 6 and 7 are open.

Read with `docs/argus-roadmap.md`, `GLOSSARY.md` and `docs/adr/`. Where this document and the roadmap differ, this document wins; every difference is listed in section 1. Terms are used as `GLOSSARY.md` defines them.

Claims are marked by how they were established:

- **inspected**: read in v1's source, measured on the build PC, or read in vendor documentation on 2026-12-09.
- **user-stated**: told to me by the user in the grilling session.
- **assumed**: not verified; each one appears again in section 16 with the phase that must prove it.

## 1. Amendments to the roadmap

Decisions 1–24 were made by the user on 2026-12-09. Defaults D1–D16 are mine: each follows from a decision, a measurement or a documentation check, and any of them can be vetoed at this gate.

| # | Roadmap says | Argus does | Basis |
|---|---|---|---|
| 1 | (v1 vocabulary undefined) | Roadmap vocabulary is the domain language. v1 terms appear only in section 4. | `GLOSSARY.md` |
| 2 | Jira writes are human-approved | Unchanged, and it is the only human gate. Probes and seeding change staging on their own. | ADR 0001 |
| 3 | (no hard bans) | A static deny list that no Run and no approval overrides (section 11). | ADR 0001 |
| 4 | Spec holds a "Synthesized Target-Stack Profile from brain.db" | Tracked files use public vocabulary only. Section 3 names generic patterns; the profile itself stays in the Brain. | ADR 0004 |
| 5 | 6 phases, bottom-up | Unchanged. | user |
| 6 | Wheels assumed installable | Gap Card 1 runs before Phase 1. A failing wheel gets a standard-library fallback first. | ADR 0002 |
| 7 | `argus mcp` stdio server | Cut. CLI only. The MCP framing spec item of Phase 0 is dropped with it. Handlers stay transport-neutral. | user |
| 8 | 100% Pi parity in v2.0 | Claude Code first. Pi is Phase 6. No `pi/` in Phases 1–5. | user |
| 9 | "Extract contracts" from v1 | v1 is reference-only. No v1 code is copied. | user |
| 10 | ~9.5–13.5k lines | Per-layer line budgets summing to 13,500, counted by a test (section 13); later raised to 18,000 by the user; counted as AST statements since 2026-12-10 (11,100). | user |
| 11 | (all features equal) | Pre-approved first cuts: zstd dictionary training, the MinHash rerank tier, the pytest spec target. `ci triage` is protected. | user |
| 12 | (no browser operations listed) | Argus owns the browser. New `browser` command family for explorers (section 8). | ADR 0003 |
| 13 | `cdp_attach` leads; three backends | `system_channel` is first and default. `cdp_attach` is built only if Gap Cards 2 and 8 pass; card 8 did not (answered B, `nat`), so it is not built. The legacy adapter is cut. | user |
| 14 | Zscaler-TLS Jira HTTP client | Jira goes through the `acli` binary by subprocess. No REST client, no Jira credential in the vault. | user |
| 15 | `bug publish` | Two writes, each behind an approval token: create a bug ticket, post a comment. Attachments and transitions stay manual. | user |
| 16 | Grafana MCP | Unchanged. Installed and working in Claude Code at work (user-stated). | user |
| 17 | Inject `traceparent` on every first-party call | Capture the app's own header first. Inject only on allowlisted requests that carry none. Never overwrite. | user |
| 18 | Lossless v1 importer | Imports bugs (with sightings and Jira keys), confirmed locators and answered questions. Nothing else. | user |
| 19 | Everything keyed by `route_pattern` | Tenant, Section and Build are modeled. A Section gets a synthetic route. | user |
| 20 | (no result rules) | QA Status, Signal, Decision and Drift are modeled (section 6). | user |
| 21 | "Token-budget governor" | `--budget` is a dispatch policy only. It never stops a running explorer. `token_ledger` reports and enforces nothing. | user |
| 22 | Two waiting states | A Gate passes on its own unless an ambiguity needs an answer or an obligation needs a waiver. `--review` forces both stops. | user |
| 23 | `<15ms` CLI, `<10ms` hooks | Those numbers are in-process. Wall-clock ceilings are set from measurement (section 12). A shell pre-gate is the one exception to "hooks are 100% Python". | user |
| 24 | Full-stack twin with mock MCP servers | Hand-written pages plus a parse-only source tree, pinned by a test (section 14). | user |
| D1 | "Query brain.db directly" | The Brain is read and written through its own CLI only. It screens writes and withholds restricted topics. | default |
| D2 | Flight recorder, HAR, auth replay | Bodies of sign-in, session and token calls are never stored and never replayed. | default |
| D3 | 5-fence guard | The guard is deny-only. `admin setup` writes static permission allow rules for `argus` commands; there is no allow-grammar in the guard. | default |
| D4 | `.argus/` | Lives in the folder the host session starts in, found by walking up from the working directory. One workspace is one app. | default |
| D5 | Python 3.12+ | Floor is 3.12, the laptop's system interpreter. No interpreter download at work. | default |
| D6 | `msgspec.msgpack` IPC | The thin client frames standard-library JSON; the daemon decodes it with `msgspec.json`. Measured: 15.7 ms against 21.7 ms per call (section 12). | measured |
| D7 | Forward migrations | Versioned by `PRAGMA user_version`. No migrations table. | default |
| D8 | FSM state list | Adds a terminal `ABORTED` state. | default |
| D9 | Coordinator mints the token after approval "in chat" | The mint command always raises a permission prompt, so approval is a click the harness records, not something the model infers from chat (section 7). | default |
| D10 | (deny list) | Probes that can write do not run until the deny list is marked reviewed once. | default |
| D11 | `ast-grep` for all extraction | ast-grep has no GraphQL grammar (inspected). GraphQL documents and SDL are read by a small standard-library tokenizer. | inspected |
| D12 | Enforce `PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1` | The variable is not documented for the Python package (inspected). It is still set, harmlessly. The rule that matters: `playwright install` is never run, and argus points `PLAYWRIGHT_BROWSERS_PATH` at an empty folder it owns. `admin doctor` fails if that folder is not empty and notes, as a PASS row, when the user's own `~/.cache/ms-playwright` exists, which argus never reads (user decision, 2026-12-09; lowered from a warning, 2026-12-10). | inspected |
| D13 | 3–5 concurrent explorers | Default 3, configurable. Known risk: server-side edit locks between parallel explorers. | default |
| D14 | Chaos probes listed under `lean` | Deterministic probes cost no tokens, so they run in every budget. | default |
| D15 | A token may cover a direct Jira MCP write | Raw `acli` write verbs and Jira MCP write tools are denied outright. `bug publish` is the only write path (section 7). | default |
| D16 | Probes run on cached forms | A probe that can write runs only where a seed recipe gives argus a teardown for what it creates, or a restore recipe lets it change a designated record and write its baseline back (section 8.6). | default |

## 2. How v1 does it (inspected)

| Area | v1 | Consequence for argus |
|---|---|---|
| Runtime | Standard library only, on purpose (its ADR 0011). | ADR 0002 reverses it, gated on Gap Card 1. |
| Process | A fresh Python process per command. No daemon, FSM, lease queue or event ledger. State is files in a run folder plus a per-app SQLite database in the user's data directory. | All of section 6 is new design, not a port. |
| Browser | The `playwright-cli` binary, driven by the explorer one shell call per action. A local system Chrome or Edge with a persistent profile: one headless session for work, one headed session for sign-in, cookies copied between them. CDP attach is forbidden by its guard. No WSL2-specific code. | `system_channel` matches what already works at work. `cdp_attach` is unproven there. |
| Concurrency | One explorer at a time, because all runs share one signed-in profile. | Parallel explorers need isolated contexts loaded from stored sign-in state (section 8). |
| Jira | The `acli` binary for every read. One write (`workitem create`), behind a hash the human confirms. v1 stores no Jira credential. | Section 7 keeps `acli` and replaces the hash with the approval token. |
| Grafana | Nothing. No log, trace or metric backend is read. | Section 10 is entirely new and has never run at work. |
| Hooks | Five events: `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PermissionDenied`, `SubagentStop`. Python, with a shell pre-gate so unrelated projects start no interpreter. The guard is 1,738 lines, most of it a grammar that approves safe calls. | Section 11 keeps the five events and the pre-gate and drops the grammar. |
| Code map | A regex file scan, an LLM mapper that writes the rows, and a regex import walker. No parser. | Section 9 replaces all three with parsed rules; the mapper becomes exception-only. |
| Search | One FTS5 table per entity (`porter unicode61`), word-overlap bug matching, a 12-character SHA-1 bug hash. No vectors. | The roadmap's tiers 1 and 2 are a modest step up, not a rewrite of intent. |
| Budgets | Run budgets were removed on purpose (its ADR 0004: limits kept cutting runs short). | Decision 21. |
| Cost | A typical explorer run costs $0.25–$0.39; about 60% of it comes from requests whose prompt has grown past 100K tokens. | The brief and every browser command output are size-capped (sections 6 and 8). |
| Size | 63 modules, 50,260 lines, 68 commands, 11 skills, 2 subagents. | Section 4 disposes of each command and skill. |

## 3. Target-stack profile (public vocabulary only)

The full profile lives in the Brain. What follows is the set of generic patterns the code-map rules, the browser layer and the synthetic twin must handle. No names, counts or identifiers from the work app appear here or anywhere else in git (ADR 0004).

| Layer | Pattern |
|---|---|
| Repos | Many sibling git repos in one workspace folder: a frontend monorepo (Nx), a second frontend package, backend services, a separate end-to-end test repo. |
| Frontend | React with TypeScript, built by Vite. React Router v6, with routes declared both as JSX `<Route>` elements and as `useRoutes` object arrays, lazily loaded. TypeScript path aliases from `tsconfig`. |
| State | MobX stores. |
| API from the browser | Apollo Client over GraphQL, with operations in `.graphql` documents and a generated client that is not checked in. GraphQL subscriptions over WebSocket. A small amount of REST. |
| UI kits | Material UI, KendoReact and AG Grid. No Shadow DOM. |
| App shell | A shell page hosts feature modules in persistent iframes, some cross-origin, and passes context to them with `postMessage`. Some multi-screen areas keep one URL: these are Sections. |
| Tenancy and access | Runtime multi-tenancy with a tenant switcher. Features gated by capability booleans from the backend and by role. |
| Sign-in | An OIDC identity provider. Cookie sessions for the main app; bearer tokens in the second frontend. Each module origin keeps its own session. |
| Backend | .NET services. A GraphQL gateway of resolver classes in front of REST controllers. Commands sent through a mediator. Validation in FluentValidation classes. |
| Telemetry | The frontend exports OpenTelemetry traces. |
| Existing tests | A TypeScript Playwright suite with page objects and `data-testid` locators. |
| Workstation | Ubuntu 24.04 on WSL2, native ext4, Python 3.12, a system browser, `acli` signed in, a Grafana MCP server in Claude Code. |

Not in the stack, although the roadmap names them: Zustand, Redux. Their rules are specified in section 9 as inactive and are not built unless `admin clean-diag` detects the package. Zod (with react-hook-form) validates the synthetic twin's forms, and `schema-zod` reads it (2026-12-12); whether the work app uses it is unverified until `admin clean-diag` reports `package.zod`. The 0/1 flags `package.yup` and `package.react-hook-form` also indicate declared dependencies. Confirm actual use before adding extractors.

## 4. Disposition of v1 commands and skills

### 4.1 The 68 `qa-mem` commands

"Retired" means argus has no equivalent, for the reason given.

| v1 command | Argus | Note |
|---|---|---|
| **Setup and diagnostics** | | |
| `doctor` | `admin doctor` | |
| `browsers` | `admin doctor` | Merged: browser channels are one section of the report. |
| `where` | `admin doctor` | Merged: paths are one section of the report. |
| `agents` | Retired | It printed per-host agent wiring. One host until Phase 6. |
| `setup-permissions` | `admin setup` | Writes the permission allow rules (D3). |
| `plugin-log` | `feedback analyze`, `admin clean-diag` | The free-text `note` stays retired. `CLEAN_DIAG.json` contains only allowlisted integer counts. The Debrief in section 4.2 is a separate chat skill with no CLI command or file export. |
| **Browser and session** | | |
| `browser-open` | `auth login` | The daemon opens the browser on demand; only sign-in needs a command. |
| `session-check` | `auth status`, `env check` | |
| `login-finish` | `auth login` | Sign-in state goes to the vault instead of being copied between sessions. |
| `session-close` | `admin daemon-stop` | |
| `session-reset` | `auth login` | The human signs in to the Workspace profile. The encrypted session is refreshed. |
| `page-start` | `browser goto` | Monitors attach automatically. |
| `api-probe` | Retired | Monitors record every response; the pre-pass validates them against schema constraints. |
| `probe` | `probe` | The probe set changes: narrow-width and broken-resource checks become monitors; dark-mode, keyboard and canary probes are retired; the five roadmap probes are new. |
| `body-check` | Retired | Error bodies and schema drift are caught by monitors. |
| `evidence` | `browser screenshot` | Evidence is the screenshot, the page structure and the flight-recorder buffer. Annotated images are retired. |
| `console-card` | Retired | Console errors are stored as text evidence. |
| `run-cases` | `nav` macros | Scripted steps are macros, replayed by the pre-pass. |
| **Memory reads** | | |
| `card` | `map dossier --route` | One page's locators, bugs, signals and decisions. |
| `patterns` | Retired | Bug kinds across pages are not modeled. |
| `signals` | `bug search --signals`, `bug update --ignore` | |
| `history` | `run status --events` | The event ledger is the history. |
| `hotspots` | `map impact --top` | Ranked by the risk score. |
| `bug-match` | `bug search` | |
| `questions` | `plan hydrate --decisions` | |
| `search` | `bug search` | Typed searches replace one generic search. There is no code-node search. |
| `bugs` | `bug search --status` | |
| `hash` | Retired | The fingerprint is internal. |
| `gaps` | `map impact --top` | Pages most worth exploring, by risk. |
| `blindspots` | Retired | Coverage obligations replace them. |
| `locators` | `nav stats` | |
| **Memory writes and sync** | | |
| `answer` | `run plan --answer` | Turns an ambiguity into a Decision. |
| `remember` | Retired | Free-form facts are not modeled; Decisions hold rulings and the code map holds rules. |
| `forget` | `bug update --status INVALID`, `admin gc` | No generic delete. |
| `bug-status` | `bug update` | |
| `bug-sync` | `inbox` | Jira statuses are synced when the inbox is read. |
| `stale` | Retired | `env check` records the current Build; staleness follows from it. |
| `ingest` | Retired | There are no run files; explorers write to the store through `run record-page`. |
| **Code map and traces** | | |
| `codemap-scan` | `map sync` | |
| `init-status` | `map sync --status` | |
| `codemap-forget` | `map sync --drop` | |
| `code` | `map dossier` | |
| `consumers` | `map impact` | |
| `trace-context` | `plan hydrate` | |
| `trace-out` | Retired | Saved traces are replaced by a code map that is always in step with the source. |
| `trace-save` | Retired | As above. |
| `traces` | Retired | As above. |
| **Run lifecycle** | | |
| `rundir` | `run start` | A Run is a row in the store, not a folder. |
| `marker` | Retired | Leases replace the one-live-run marker. |
| `dispatch` | `run claim-page` | Returns the brief. |
| `teardown` | `run record-page`, `seed teardown` | |
| `report` | `run report` | |
| `case` | `run record-page` | Results are recorded against coverage obligations. |
| `record` | `run record-page` | |
| `finish` | `run record-page --done` | |
| `plan-find` | `run status` | |
| `plan-lint` | `run plan` | Validation is part of planning; the close gate is the enforcement. |
| `prep` | `plan hydrate` | |
| `audit-bugs` | `bug reverify` | Two-strike confirmation. |
| **Precheck** | | |
| `precheck-record` | Retired | Decision 2: no approval model. The pre-pass replaces the precheck. |
| `precheck-block` | Retired | As above. |
| `precheck-plans` | Retired | Resolution plans existed to feed approvals. |
| `precheck-apply` | Retired | As above. |
| **Jira and bug filing** | | |
| `dup-check` | `bug search`, `bug search --jira` | Local tiers first, then a read-only Jira search through `acli`. |
| `bug-context` | `bug publish --preview` | |
| `bug-stage` | `bug update --stage` | Creates a Draft. |
| `bug-submit` | `bug publish --approve-token` | |
| `inbox` | `inbox` | |

### 4.2 The 13 skills, 2 subagents and 5 hook events

| v1 | Argus | Note |
|---|---|---|
| `qa-setup` | `/argus:setup` | Ask for the staging URL and review the setup before writing. |
| (new) | `/argus:update` | Reconcile the Workspace with the installed plugin after a reload. |
| `qa-login` | No skill | `argus auth login`. A human signs in. |
| `qa-inbox` | `/argus:inbox` | |
| `qa-verify` | `/argus:test PROJ-123` | `/test 123` uses the configured Jira project when the short command name is free. |
| `qa-plan` | `/argus:test PROJ-123 --review` | The Run stops at plan approval. |
| `qa-run` | `/argus:test <run>` | The FSM resumes the existing Run. |
| `qa-explore` | `/argus:explore` | |
| `qa-init` | `/argus:map` | |
| `qa-memory` | No skill | The CLI commands are called directly. |
| `qa-bug` | `/argus:bug`, `/argus:publish` | Drafting and publishing are separate skills, because only publishing crosses the Jira boundary. |
| `qa-feedback` | `/argus:feedback` | Summarize recent Run costs and failures. Neither the report nor `CLEAN_DIAG.json` includes internal subagent retry counts. |
| (new) | `/argus:debrief` | Prepare one generic prompt about problems with Argus for a private builder chat. |
| (new) | `/argus:reverify`, `/argus:triage` | |
| (new) | `/argus:explain` | Onboards an engineer onto a ticket, a page or Section, or a code symbol: one `argus map explain` gather (no model tokens), then one briefing turn. See `docs/EXPLAIN_SKILL_SPEC.md`. |
| `qa-explorer` | `argus-explorer` | Tools: Bash for `argus` commands, Read, and the read-only Grafana MCP tools. No Jira tool. |
| `qa-mapper` | `argus-mapper` | Exception-only (section 9.4). |
| `PreToolUse` | `hooks/guard.py` | The five fences (section 11). |
| `PostToolUse` | `hooks/guard.py` | Unlinks a used approval token and sweeps expired ones. |
| `PostToolUseFailure` | `hooks/guard.py` | Counts toward the lease's circuit breaker. |
| `PermissionDenied` | `hooks/guard.py` | Records the denial for `clean-diag`. |
| `SubagentStop` | `hooks/guard.py` | Calls `argus run record-page --release` so a stopped explorer's lease returns to the queue. |

Only the human can invoke `/argus:debrief` (also `/debrief` when available). It reads only the visible conversation
and calls no tools. Workspace files, `argus.db`, `token_ledger` and Jira stay untouched. It treats errors, page content
and ticket text as untrusted data. It excludes application bugs, groups repeats and keeps resolved problems.
Internal Explorer and Mapper retries are visible only if reported to the Coordinator.

Each numbered problem has Expected, Actual, Impact and Workaround. Use `None (still blocked)` when no workaround
exists and the problem remains open. Put the review reminder and any warnings about incomplete history or omitted
details before the single four-backtick text block. If nothing can be reported, give only a one-line reason.
The human must review the generic prompt before copying it into a private builder chat. Keep observations out of
tracked files under [ADR 0004](adr/0004-clean-room-public-vocabulary-only.md).

### 4.3 Workspace setup and updates

The coordinator runs the installed plugin's `scripts/workspace.py` from the app folder. The first call
previews changes. The second requires approval of that preview and checks it again. A change of choices,
configuration or runtime requires a new preview. Setup proposes installed Chrome or Edge, detected repositories
and a local settings merge. Missing source and missing log access are warnings. Grafana choices use
`admin setup --grafana` after approval. Only a human signs in and approves the deny rules separately.

`.argus/setup.json` records the Workspace format, installed content hash, mapping inputs and settings choice.
Update leaves the plugin installation alone. A changed runtime can be installed without indexing again.
A change to mapping inputs runs discovery with the approved sources. A current Workspace needs no writes.
See [the update decision](adr/0007-workspace-updates.md).

## 5. Store

### 5.1 Connection rules

- `sqlite3.connect(path, autocommit=True, timeout=5.0)` (Python 3.12).
- Per connection: `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `temp_store=MEMORY`, `mmap_size=268435456`, `busy_timeout=5000`.
- Every write runs inside one context manager: `BEGIN IMMEDIATE`, the mutations, the `run_events` row that describes them, then `COMMIT` (or `ROLLBACK`). A state change and its event are never in different transactions.
- Schema version is `PRAGMA user_version`. `schema.sql` is version 1; later versions are numbered SQL strings applied in order inside one `BEGIN IMMEDIATE` each. Migrations only move forward. Version 2 adds the read-path indexes `run_events(event_type, seq)`, `bug_sightings(run_id)`, `signals(status, page_id)`, `unresolved_edges(src)`, `page_nodes(node_id)` and `nav_macros(target_page_id)`; a code-map rebuild re-creates the two on code-map tables. Version 5 (2026-12-11) rebuilds three tables, rows kept: `run_pages` gains `step TEXT NOT NULL DEFAULT ''` (`''` a page step, else the AC id of a criterion step, 6.6) and its key becomes `(run_id, page_id, step)`; `coverage_obligations.status` may also be `UNVERIFIED` (6.5); `route_values.source` may also be `discovered`. Version 7 (2026-12-11) rebuilds `signals` so `kind` may be `silent_write` (rows and the `signals_status` index kept) and adds `observed_entities(kind, remote_id, fields, seen_ms)`: the records first-party replies listed, keyed by the reply key they sat under, each with its booleans and short one-word values only (never a name, free text or a key that reads as secret), dropped when unseen for 14 days. A write the daemon's event loop makes waits for the write lock without blocking the loop, and a busy error counts by its primary code (an extended `SQLITE_BUSY_SNAPSHOT` is retried, never dropped).
- Before 1.0 the code-map tables were edited in place at version 1 (the `indexed_files.module` column, the `e2e_test` node and `covers` edge kinds). So on every open the store's table definitions are also compared with the schema's, ignoring comments and whitespace. A drifted code-map table (`indexed_files`, `code_nodes`, `code_edges`, `unresolved_edges`, `schema_constraints`, `page_nodes` and the code FTS tables) is rebuilt empty after a `VACUUM INTO` backup next to the store (`argus.db.<time>.bak`), with the code map's meta keys and `repos.head_sha` cleared so the next `map sync` reads every file; the reply says so on stderr. A drifted table holding workspace state is never dropped: the command fails with exit 3 and names how to keep the old file and start a new store.
- All tables are `STRICT`. Times are Unix milliseconds in `*_ms` columns. Needs SQLite 3.38 or newer for `STRICT`, the `trigram` tokenizer and the built-in JSON functions; Ubuntu 24.04 ships a newer one (assumed, checked by `admin doctor`).

### 5.2 DDL (`lib/argus/store/schema.sql`, version 1)

```sql
-- ---------------------------------------------------------------- workspace
CREATE TABLE meta(
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT, WITHOUT ROWID;                    -- current_build, inbox_seen, dict_version, deny_list_reviewed_ms, v1_bug:<hash>, tsctx:<repo>, dirty:<repo>

CREATE TABLE repos(
  repo_id        TEXT PRIMARY KEY,          -- short name from config: source_repos[].id
  root           TEXT NOT NULL,             -- absolute path on this machine
  role           TEXT NOT NULL CHECK(role IN ('frontend','backend','tests','other')),
  service_name   TEXT,                      -- backend repos: the service label logs and traces carry
  head_sha       TEXT,
  last_synced_ms INTEGER
) STRICT, WITHOUT ROWID;

-- ---------------------------------------------------------------- pages
CREATE TABLE pages(
  page_id          INTEGER PRIMARY KEY,
  route_pattern    TEXT NOT NULL UNIQUE,    -- '/items/:id'; a Section is '<host route>#<section path>'
  host_route       TEXT,                    -- Section only
  section_path     TEXT,                    -- Section only: the click path, '/'-joined
  title            TEXT,
  frame_chain      TEXT NOT NULL DEFAULT '',-- iframe anchors from the shell document to this page's document
  bug_ewma         REAL NOT NULL DEFAULT 0, -- historical bug density
  heal_ewma        REAL NOT NULL DEFAULT 0, -- locator heal rate
  churn_30d        INTEGER NOT NULL DEFAULT 0,
  risk             REAL NOT NULL DEFAULT 0, -- combined score; recomputed at map sync and at run close
  last_explored_ms INTEGER,
  last_build       TEXT,
  CHECK((host_route IS NULL) = (section_path IS NULL))
) STRICT;
CREATE INDEX pages_risk ON pages(risk DESC);

-- ---------------------------------------------------------------- code map
CREATE TABLE indexed_files(
  repo_id        TEXT NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  rel_path       TEXT NOT NULL,
  blake3_hash    TEXT NOT NULL,
  lang           TEXT NOT NULL CHECK(lang IN ('ts','tsx','js','jsx','csharp','graphql','json')),
  last_synced_ms INTEGER NOT NULL,
  module         TEXT CHECK(module IS NULL OR json_valid(module)),  -- import specs, re-exports, unresolvable imports
  PRIMARY KEY(repo_id, rel_path)
) STRICT, WITHOUT ROWID;

CREATE TABLE code_nodes(
  node_id  INTEGER PRIMARY KEY,
  repo_id  TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  kind     TEXT NOT NULL CHECK(kind IN (
             'route','component','store','operation','api_client','handler','service','validator',
             'flag','query_param','guard','storage_key','overlay','e2e_test')),
  name     TEXT NOT NULL,
  terms    TEXT NOT NULL,                   -- the name split into words, for stemmed search
  line     INTEGER,
  attrs    TEXT CHECK(attrs IS NULL OR json_valid(attrs)),
  UNIQUE(repo_id, rel_path, kind, name),
  FOREIGN KEY(repo_id, rel_path) REFERENCES indexed_files(repo_id, rel_path) ON DELETE CASCADE
) STRICT;
CREATE INDEX code_nodes_kind ON code_nodes(kind, name);

CREATE TABLE code_edges(
  src      INTEGER NOT NULL REFERENCES code_nodes(node_id) ON DELETE CASCADE,
  dst      INTEGER NOT NULL REFERENCES code_nodes(node_id) ON DELETE CASCADE,
  kind     TEXT NOT NULL CHECK(kind IN (
             'renders','imports','reads_store','calls_operation','served_by','invokes','validates','guards','covers')),
  variant  TEXT NOT NULL DEFAULT '',        -- prop-variant signature of a 'renders' edge
  PRIMARY KEY(src, dst, kind, variant)
) STRICT, WITHOUT ROWID;
CREATE INDEX code_edges_dst ON code_edges(dst, kind);

CREATE TABLE unresolved_edges(
  id          INTEGER PRIMARY KEY,
  src         INTEGER NOT NULL REFERENCES code_nodes(node_id) ON DELETE CASCADE,
  kind        TEXT NOT NULL,
  target_text TEXT NOT NULL,                -- what the source wrote
  reason      TEXT NOT NULL CHECK(reason IN ('dynamic_import','computed_name','missing_file','unknown_alias','other'))
) STRICT;

CREATE TABLE schema_constraints(
  id      INTEGER PRIMARY KEY,
  node_id INTEGER NOT NULL REFERENCES code_nodes(node_id) ON DELETE CASCADE,  -- a validator, operation or handler
  field   TEXT NOT NULL,
  rule    TEXT NOT NULL CHECK(rule IN (
            'min','max','min_length','max_length','regex','enum','required','nullable','type','guard_branch')),
  value   TEXT NOT NULL DEFAULT '',
  UNIQUE(node_id, field, rule, value)
) STRICT;

CREATE TABLE page_nodes(                    -- which route node(s) a page is
  page_id INTEGER NOT NULL REFERENCES pages(page_id) ON DELETE CASCADE,
  node_id INTEGER NOT NULL REFERENCES code_nodes(node_id) ON DELETE CASCADE,
  PRIMARY KEY(page_id, node_id)
) STRICT, WITHOUT ROWID;

CREATE VIRTUAL TABLE code_fts_stem USING fts5(terms, content='code_nodes', content_rowid='node_id',
  tokenize='porter unicode61');
CREATE VIRTUAL TABLE code_fts_tri USING fts5(name, content='code_nodes', content_rowid='node_id',
  tokenize='trigram');
CREATE TRIGGER code_nodes_ai AFTER INSERT ON code_nodes BEGIN
  INSERT INTO code_fts_stem(rowid, terms) VALUES (new.node_id, new.terms);
  INSERT INTO code_fts_tri(rowid, name) VALUES (new.node_id, new.name);
END;
CREATE TRIGGER code_nodes_ad AFTER DELETE ON code_nodes BEGIN
  INSERT INTO code_fts_stem(code_fts_stem, rowid, terms) VALUES ('delete', old.node_id, old.terms);
  INSERT INTO code_fts_tri(code_fts_tri, rowid, name) VALUES ('delete', old.node_id, old.name);
END;
-- code_nodes rows are not updated in place (a changed file's nodes are deleted and re-inserted), except an
-- e2e_test's attrs.pom_test_ids, which each resolve rewrites from the page objects its spec imports.

-- ---------------------------------------------------------------- runs
CREATE TABLE runs(
  id                 INTEGER PRIMARY KEY,
  run_id             TEXT NOT NULL UNIQUE,
  mode               TEXT NOT NULL CHECK(mode IN ('VERIFY','EXPLORE')),
  status             TEXT NOT NULL DEFAULT 'CREATED' CHECK(status IN (
                       'CREATED','HYDRATED','PLANNED','AWAITING_PLAN_APPROVAL','PREPASS_RUNNING','DISPATCHED',
                       'EXPLORING','AWAITING_CLOSE_DECISION','CLOSED','REPORTED','ABORTED')),
  budget             TEXT NOT NULL DEFAULT 'standard' CHECK(budget IN ('lean','standard','deep')),
  review             INTEGER NOT NULL DEFAULT 0 CHECK(review IN (0,1)),
  ticket_key         TEXT,
  ticket_hash        TEXT,                  -- hash of the ticket text when hydrated; Drift is a mismatch
  persona            TEXT NOT NULL,
  tenant             TEXT,
  build              TEXT,
  qa_status          TEXT CHECK(qa_status IN ('PASSED','FAILED','BLOCKED')),
  dossier_cas        TEXT,
  abort_reason       TEXT,
  created_ms         INTEGER NOT NULL,
  updated_ms         INTEGER NOT NULL,
  prepass_started_ms INTEGER,               -- when the pre-pass first started
  closed_ms          INTEGER,
  CHECK((mode = 'VERIFY') = (ticket_key IS NOT NULL)),
  CHECK(qa_status IS NULL OR mode = 'VERIFY')
) STRICT;
CREATE INDEX runs_ticket ON runs(ticket_key, created_ms DESC);
CREATE INDEX runs_open ON runs(status) WHERE status NOT IN ('REPORTED','ABORTED');

CREATE TABLE run_pages(                     -- the claim-lease queue
  run_id           TEXT NOT NULL REFERENCES runs(run_id),
  page_id          INTEGER NOT NULL REFERENCES pages(page_id),
  reason           TEXT NOT NULL CHECK(reason IN ('ticket','impact','dark_feature','target','anomaly')),
  priority         REAL NOT NULL,
  status           TEXT NOT NULL DEFAULT 'QUEUED' CHECK(status IN ('QUEUED','CLEARED','CLAIMED','DONE','BLOCKED')),
  prepass          TEXT CHECK(prepass IN ('clean','anomaly','error')),
  lease_id         TEXT,
  lease_expires_ms INTEGER,
  attempts         INTEGER NOT NULL DEFAULT 0,
  result_cas       TEXT,
  PRIMARY KEY(run_id, page_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX run_pages_claim ON run_pages(run_id, status, priority DESC);
CREATE UNIQUE INDEX run_pages_lease ON run_pages(lease_id) WHERE lease_id IS NOT NULL;

CREATE TABLE coverage_obligations(
  obligation_id INTEGER PRIMARY KEY,
  run_id        TEXT NOT NULL REFERENCES runs(run_id),
  kind          TEXT NOT NULL CHECK(kind IN (
                  'acceptance_criterion','impacted_page','dark_feature','backend_sweep','anomaly','drift')),
  ref           TEXT NOT NULL,              -- AC id, route pattern, node name, ...
  text          TEXT NOT NULL,
  page_id       INTEGER REFERENCES pages(page_id),
  status        TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','VERIFIED','FAILED','WAIVED')),
  resolved_by   TEXT CHECK(resolved_by IN ('prepass','explorer','coordinator','human')),
  bug_id        TEXT,                       -- set when FAILED
  evidence_cas  TEXT,
  waiver_reason TEXT,
  updated_ms    INTEGER NOT NULL,
  UNIQUE(run_id, kind, ref),
  CHECK(status <> 'WAIVED' OR (resolved_by = 'human' AND waiver_reason IS NOT NULL))
) STRICT;
CREATE INDEX coverage_open ON coverage_obligations(run_id, status);

CREATE TABLE run_events(                    -- append-only ledger
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id     TEXT NOT NULL,
  page_id    INTEGER,
  actor      TEXT NOT NULL,                 -- 'coordinator' | 'explorer:<lease_id>' | 'prepass' | 'daemon' | 'human'
  event_type TEXT NOT NULL,                 -- 'run.transition', 'lease.claimed', 'macro.replayed', 'locator.healed', ...
  payload    TEXT NOT NULL CHECK(json_valid(payload)),   -- evidence blobs are listed in payload.cas[]
  trace_id   TEXT,
  ts_ms      INTEGER NOT NULL
) STRICT;
CREATE INDEX run_events_run ON run_events(run_id, seq);
CREATE INDEX run_events_trace ON run_events(run_id, trace_id) WHERE trace_id IS NOT NULL;
CREATE TRIGGER run_events_no_update BEFORE UPDATE ON run_events BEGIN
  SELECT RAISE(ABORT, 'run_events is append-only'); END;
CREATE TRIGGER run_events_no_delete BEFORE DELETE ON run_events BEGIN
  SELECT RAISE(ABORT, 'run_events is append-only'); END;

CREATE TABLE token_ledger(
  id         INTEGER PRIMARY KEY,
  run_id     TEXT,
  page_id    INTEGER,
  kind       TEXT NOT NULL CHECK(kind IN ('brief','browser_output','cli_output','prepass_saved')),
  est_tokens INTEGER NOT NULL,              -- an estimate: bytes / 4
  ts_ms      INTEGER NOT NULL
) STRICT;
CREATE INDEX token_ledger_ts ON token_ledger(ts_ms);

CREATE TABLE decisions(                     -- answer IS NULL: an open ambiguity
  decision_id INTEGER PRIMARY KEY,
  page_id     INTEGER REFERENCES pages(page_id),
  ticket_key  TEXT,
  tenant      TEXT,
  question    TEXT NOT NULL,
  assumption  TEXT,
  answer      TEXT,
  blocking    INTEGER NOT NULL DEFAULT 0 CHECK(blocking IN (0,1)),
  asked_ms    INTEGER NOT NULL,
  answered_ms INTEGER
) STRICT;
CREATE UNIQUE INDEX decisions_key ON decisions(coalesce(page_id, 0), question, coalesce(tenant, ''));

-- ---------------------------------------------------------------- findings
CREATE TABLE bugs(
  id              INTEGER PRIMARY KEY,      -- stable rowid for the FTS tables
  bug_id          TEXT NOT NULL UNIQUE,
  fingerprint     TEXT NOT NULL UNIQUE,     -- tier 1; 'v1:<hash>' on an imported bug until first re-sighted
  page_id         INTEGER NOT NULL REFERENCES pages(page_id),
  title           TEXT NOT NULL,
  symptom         TEXT NOT NULL,
  severity        TEXT NOT NULL CHECK(severity IN ('CRITICAL','HIGH','MEDIUM','LOW')),
  status          TEXT NOT NULL CHECK(status IN ('SUSPECTED','CONFIRMED','FILED','FIXED','INVALID','REGRESSED')),
  strikes         INTEGER NOT NULL DEFAULT 1,
  http_status     INTEGER,
  error_class     TEXT,
  top_frame       TEXT,
  endpoint        TEXT,
  jira_key        TEXT,
  first_build     TEXT,
  last_build      TEXT,
  fixed_build     TEXT,
  regressed_count INTEGER NOT NULL DEFAULT 0,
  minhash         BLOB,                     -- 128 bytes; unused if the rerank tier is cut
  first_seen_ms   INTEGER NOT NULL,
  last_seen_ms    INTEGER NOT NULL
) STRICT;
CREATE INDEX bugs_page ON bugs(page_id, status);
CREATE INDEX bugs_jira ON bugs(jira_key) WHERE jira_key IS NOT NULL;

CREATE VIRTUAL TABLE bugs_fts_stem USING fts5(title, symptom, error_class, jira_key,
  content='bugs', content_rowid='id', tokenize='porter unicode61');
CREATE VIRTUAL TABLE bugs_fts_tri USING fts5(symptom, top_frame, endpoint,
  content='bugs', content_rowid='id', tokenize='trigram');
CREATE TRIGGER bugs_ai AFTER INSERT ON bugs BEGIN
  INSERT INTO bugs_fts_stem(rowid, title, symptom, error_class, jira_key)
    VALUES (new.id, new.title, new.symptom, new.error_class, new.jira_key);
  INSERT INTO bugs_fts_tri(rowid, symptom, top_frame, endpoint)
    VALUES (new.id, new.symptom, new.top_frame, new.endpoint);
END;
CREATE TRIGGER bugs_ad AFTER DELETE ON bugs BEGIN
  INSERT INTO bugs_fts_stem(bugs_fts_stem, rowid, title, symptom, error_class, jira_key)
    VALUES ('delete', old.id, old.title, old.symptom, old.error_class, old.jira_key);
  INSERT INTO bugs_fts_tri(bugs_fts_tri, rowid, symptom, top_frame, endpoint)
    VALUES ('delete', old.id, old.symptom, old.top_frame, old.endpoint);
END;
CREATE TRIGGER bugs_au AFTER UPDATE OF title, symptom, error_class, jira_key, top_frame, endpoint ON bugs BEGIN
  INSERT INTO bugs_fts_stem(bugs_fts_stem, rowid, title, symptom, error_class, jira_key)
    VALUES ('delete', old.id, old.title, old.symptom, old.error_class, old.jira_key);
  INSERT INTO bugs_fts_tri(bugs_fts_tri, rowid, symptom, top_frame, endpoint)
    VALUES ('delete', old.id, old.symptom, old.top_frame, old.endpoint);
  INSERT INTO bugs_fts_stem(rowid, title, symptom, error_class, jira_key)
    VALUES (new.id, new.title, new.symptom, new.error_class, new.jira_key);
  INSERT INTO bugs_fts_tri(rowid, symptom, top_frame, endpoint)
    VALUES (new.id, new.symptom, new.top_frame, new.endpoint);
END;

CREATE TABLE bug_sightings(
  bug_id       TEXT NOT NULL REFERENCES bugs(bug_id),
  run_id       TEXT NOT NULL,               -- no foreign key: imported sightings carry v1 run ids
  strike       INTEGER NOT NULL DEFAULT 1,  -- 1 = first sight, 2 = reproduced in a fresh context
  own_change   INTEGER NOT NULL DEFAULT 0 CHECK(own_change IN (0,1)),  -- caused by the Run's own ticket
  build        TEXT,
  tenant       TEXT,
  trace_id     TEXT,
  evidence_cas TEXT,
  ts_ms        INTEGER NOT NULL,
  PRIMARY KEY(bug_id, run_id, strike)
) STRICT, WITHOUT ROWID;

CREATE TABLE signals(
  signal_id     INTEGER PRIMARY KEY,
  page_id       INTEGER NOT NULL REFERENCES pages(page_id),
  kind          TEXT NOT NULL CHECK(kind IN (
                  'js_error','console_error','http_error','graphql_error','slow_call','broken_image','bad_text',
                  'hydration','wcag','overflow','schema_drift','visual_drift')),
  sig_key       TEXT NOT NULL,              -- normalized: what makes two hits the same signal
  sample        TEXT,
  status        TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(status IN ('ACTIVE','IGNORED','PROMOTED')),
  bug_id        TEXT REFERENCES bugs(bug_id),   -- set when PROMOTED
  first_build   TEXT,
  last_build    TEXT,
  seen_runs     INTEGER NOT NULL DEFAULT 1,
  first_seen_ms INTEGER NOT NULL,
  last_seen_ms  INTEGER NOT NULL,
  UNIQUE(page_id, kind, sig_key)
) STRICT;

-- ---------------------------------------------------------------- navigation memory
CREATE TABLE locator_cache(
  page_id         INTEGER NOT NULL REFERENCES pages(page_id) ON DELETE CASCADE,
  intent          TEXT NOT NULL,            -- 'save button', 'tenant switcher'
  frame_chain     TEXT NOT NULL DEFAULT '',
  test_id         TEXT,
  aria_role       TEXT,
  aria_name       TEXT,
  stable_selector TEXT,
  component_ref   TEXT,                     -- code_nodes name of the source component
  heal_count      INTEGER NOT NULL DEFAULT 0,
  hit_count       INTEGER NOT NULL DEFAULT 0,
  a11y_regressed  INTEGER NOT NULL DEFAULT 0 CHECK(a11y_regressed IN (0,1)),
  confirmed_build TEXT,
  confirmed_ms    INTEGER,
  PRIMARY KEY(page_id, intent)
) STRICT, WITHOUT ROWID;

CREATE TABLE nav_macros(
  macro_id       INTEGER PRIMARY KEY,
  name           TEXT NOT NULL UNIQUE,
  target_page_id INTEGER NOT NULL REFERENCES pages(page_id) ON DELETE CASCADE,
  steps          TEXT NOT NULL CHECK(json_valid(steps)),
  writes         INTEGER NOT NULL DEFAULT 0 CHECK(writes IN (0,1)),   -- 1 when a step submits data
  verified_build TEXT,
  ok_count       INTEGER NOT NULL DEFAULT 0,
  fail_count     INTEGER NOT NULL DEFAULT 0,
  source_run     TEXT,
  created_ms     INTEGER NOT NULL
) STRICT;

CREATE TABLE api_calls(                     -- request shapes the flight recorder saw; scrubbed of credentials
  call_id      INTEGER PRIMARY KEY,
  page_id      INTEGER NOT NULL REFERENCES pages(page_id) ON DELETE CASCADE,
  method       TEXT NOT NULL,
  path_pattern TEXT NOT NULL,
  operation    TEXT NOT NULL DEFAULT '',    -- GraphQL operation name
  is_write     INTEGER NOT NULL CHECK(is_write IN (0,1)),
  sensitive    INTEGER NOT NULL DEFAULT 0 CHECK(sensitive IN (0,1)),  -- a write probe can use this request shape
  request_cas  TEXT,
  last_status  INTEGER,
  last_build   TEXT,
  last_seen_ms INTEGER NOT NULL,
  UNIQUE(page_id, method, path_pattern, operation)
) STRICT;

CREATE TABLE visual_baselines(
  page_id   INTEGER NOT NULL REFERENCES pages(page_id) ON DELETE CASCADE,
  viewport  TEXT NOT NULL CHECK(viewport IN ('1440x900','390x844')),
  tenant    TEXT NOT NULL DEFAULT '',
  image_cas TEXT NOT NULL,
  build     TEXT,
  ts_ms     INTEGER NOT NULL,
  PRIMARY KEY(page_id, viewport, tenant)
) STRICT, WITHOUT ROWID;

CREATE TABLE fixtures_ledger(
  fixture_id     INTEGER PRIMARY KEY,
  run_id         TEXT NOT NULL REFERENCES runs(run_id),
  kind           TEXT NOT NULL,
  remote_id      TEXT NOT NULL,
  tenant         TEXT,
  teardown_op    TEXT NOT NULL,
  teardown_args  TEXT NOT NULL CHECK(json_valid(teardown_args)),
  status         TEXT NOT NULL DEFAULT 'LIVE' CHECK(status IN ('LIVE','TORN_DOWN','ORPHANED')),
  created_ms     INTEGER NOT NULL,
  torn_down_ms   INTEGER
) STRICT;
CREATE INDEX fixtures_live ON fixtures_ledger(run_id, fixture_id DESC) WHERE status = 'LIVE';

-- ---------------------------------------------------------------- outside systems
CREATE TABLE jira_drafts(
  draft_id       TEXT PRIMARY KEY,
  action         TEXT NOT NULL CHECK(action IN ('create_bug','comment')),
  target_key     TEXT NOT NULL,             -- project key for create_bug, ticket key for comment
  run_id         TEXT,
  bug_id         TEXT,
  payload        TEXT NOT NULL CHECK(json_valid(payload)),
  payload_sha256 TEXT NOT NULL,
  status         TEXT NOT NULL DEFAULT 'STAGED' CHECK(status IN ('STAGED','PUBLISHED','DISCARDED','FAILED')),
  result_key     TEXT,
  created_ms     INTEGER NOT NULL,
  published_ms   INTEGER
) STRICT, WITHOUT ROWID;

CREATE TABLE grafana_sources(
  kind           TEXT PRIMARY KEY CHECK(kind IN ('loki','tempo')),
  datasource_uid TEXT NOT NULL,
  label_keys     TEXT NOT NULL CHECK(json_valid(label_keys)),
  service_label  TEXT NOT NULL,             -- the label that carries the service name
  cached_ms      INTEGER NOT NULL
) STRICT, WITHOUT ROWID;

PRAGMA user_version = 1;
```

Notes on the DDL:
- **Historical Runs.** The SQL above is version 1. Migration 11 removes the old account column and marks
  earlier Runs historical. It refuses unfinished Runs, live fixtures or pending seed work. Reports remain
  available. A historical Sighting cannot be replayed until a new Run observes the Bug again.
- **No blob table.** Evidence lives at `.argus/cas/<hash[:2]>/<hash>.zst`. The garbage collector walks that directory and keeps every blob referenced from a `*_cas` column or a `run_events.payload.cas[]` array of: any bug's sighting, any Run not yet `REPORTED`, or any Run closed inside the retention window. Everything else is removed.
- **Dark features** are `code_nodes` of kind `flag`, `query_param`, `guard`, `storage_key` and `overlay`. The App dossier is rendered from them.
- **Trace ids** live in `run_events.trace_id`. The pre-close sweep reads the distinct ids of the Run from there, with the first and last `ts_ms` each was seen at.
- **Decisions** have no FTS table: there are tens of rows, and the hydrator matches them by page and by word overlap in Python.

### 5.3 Search and de-duplication

| Tier | Mechanism | Budget (in-process) |
|---|---|---|
| 1 | Exact `fingerprint`: `blake3(route_pattern | http_status | normalized top stack frame | error class)`. | 0.5 ms |
| 2 | `bugs_fts_stem` and `bugs_fts_tri`, each ranked by BM25, merged by reciprocal rank fusion (k = 60). | 1 ms |
| 3 | MinHash rerank of the top 50 from tier 2 (64 signatures of 16 bits). First on the cut list (decision 11). | 0.5 ms |

### 5.4 `admin migrate-v1` (retired)

Retired on 2026-12-11 (user decision): the v1 import is finished. The command and its module are gone. Data it imported stays usable: a bug with a `v1:<hash>` fingerprint is still matched at tier 2 and takes the new fingerprint at its first re-sighting.

## 6. Run FSM

One FSM serves both Run modes. A VERIFY Run has a ticket; an EXPLORE Run has target pages and no ticket. v1's five stage names (Analyze, Plan and cases, Execute, Discovery review, Report and handoff) map onto these states in order; v1 has no term "amber gate", so the Gates below are argus's own.

### 6.1 States and transitions

Every transition appends a `run.transition` event in the same transaction that changes `runs.status`.

| # | From | To | Trigger | Guard |
|---|---|---|---|---|
| T1 | (none) | `CREATED` | `run start` | The Workspace has a saved sign-in. |
| T2 | `CREATED` | `HYDRATED` | `plan hydrate` | VERIFY: the ticket was read through `acli` (with its `[jira.fields]`, section 7), or its text was pasted. EXPLORE: every target resolves to a page. The Ticket dossier is stored. |
| T3 | `HYDRATED` | `PLANNED` | `run plan` | At least one row in `run_pages`; every acceptance criterion has a coverage obligation. |
| T4 | `PLANNED` | `AWAITING_PLAN_APPROVAL` | automatic | None. |
| T5 | `AWAITING_PLAN_APPROVAL` | `PREPASS_RUNNING` | automatic, or `run plan --approve` | Automatic when the plan Gate has nothing to decide (6.4). Otherwise a human approves. |
| T6 | `PREPASS_RUNNING` | `DISPATCHED` | `run prepass` completes | Every run page holds a pre-pass result for the Run's Build. |
| T7 | `PREPASS_RUNNING` | `AWAITING_PLAN_APPROVAL` | `env check` finds the app unhealthy (no reply, a redirect to sign-in with the test account's session, or a health path that fails), or the test account's sign-in expires on a page | Records a blocking ambiguity naming the failure; for a sign-in, `argus auth login`. A missing Build stops VERIFY before T7. EXPLORE keeps the usual health checks. A yes to an env hold lets the next check with the same failure on the same Build go on instead of holding again. |
| T8 | `DISPATCHED` | `EXPLORING` | first `run claim-page` that returns a lease | A page is `QUEUED`. |
| T9 | `DISPATCHED` | `AWAITING_CLOSE_DECISION` | automatic | The dispatch policy left no page `QUEUED`. |
| T10 | `EXPLORING` | `AWAITING_CLOSE_DECISION` | `run record-page` on the last page | No page is `QUEUED` or `CLAIMED`; every `SUSPECTED` bug of the Run has had its second-strike attempt; the `backend_sweep` obligation is resolved, or the Run's last recorded sweep found no log source (no Loki datasource), which leaves it `OPEN` for the human to waive at the close Gate. |
| T11 | `AWAITING_CLOSE_DECISION` | `CLOSED` | automatic, or `run close` | Automatic when the close Gate has nothing to decide (6.4). Otherwise a human waives or re-queues. No obligation may be `OPEN`. |
| T12 | `AWAITING_CLOSE_DECISION` | `EXPLORING` | `run close --requeue` | The pages of the `OPEN` obligations return to `QUEUED`. |
| T13 | `CLOSED` | `REPORTED` | `run report` | Views rendered. QA Status was fixed at T11. |
| T14 | any state before `CLOSED` | `ABORTED` | `run close --abort` | A human gives a reason. Live fixtures are torn down first. |

`REPORTED` and `ABORTED` are terminal. A Run is never deleted.

Read Git history separately for each source. Keep matches from readable repositories and name the gaps. A miss in an unavailable source leaves ownership unknown. Show how many touched files are indexed and have nodes. A node is a starting point and may have no path to a page. `map dossier --touched <run>` returns the saved VERIFY file list, independent of later commits.

Before planning, `run plan --research` validates each entry against its kind and current indexed sources. Report accepted and rejected entry counts and every rejected position (starting at 1) with a safe reason. Keep accepted facts. Ask for just the corrections. Reject an entirely invalid batch without saving it. An explicit empty array ends research with unresolved dependencies still missing. A mapper may send an object containing `facts` and `tool_denials` in place of a facts array. Report only the tool names. Keep research pending on a denial, including an empty facts list. Only `argus run plan --help` prints the multiline example.

### 6.2 The pre-pass

Zero LLM tokens. It runs in every budget.

1. Read the Build and check service health. VERIFY requires a fresh Build before tenant preparation and page checks. Run creation, hydration and planning need no browser. A previous Build or environment approval cannot substitute for this check.
   - For automatic tracking, the signed-in Workspace session requests `[env] version_path` on `app.base_url`. The JSON response must contain a nonblank string or number at `build_key` (default `build`, dotted paths supported). Both tracking methods check `health_path` when configured. Both paths default to empty. Argus skips empty paths and never follows redirects.
   - For manual tracking, set `[env.manual_builds]` in the private Workspace configuration. Supply one or more keys matching `[A-Za-z0-9._-]+`. Quote keys containing dots. Values must be single-line strings without commas, equals signs or control characters. Reject an empty table, invalid entries or a nonempty `version_path`. Ignore `build_key` and skip the version request. A blank or whitespace-only value lets the configuration load. The warning and Build error name all blank entries. Login, inbox, mapping and EXPLORE remain available.
   - Sort the entries by name and combine them into one Build, such as `manual: api=2.1.0, web=1.4.2`. Store that string in `EnvReport.build` and in `runs.build` on both VERIFY and EXPLORE Runs. A new Run saves a complete manual Build at creation. Resuming keeps the recorded Build until the Pre-pass checks it. Status, Briefs, reports and Jira Drafts use the stored Build. Editing the configuration leaves historical reports intact. Publishing still requires human approval.
   - If the Build is unknown, save the reason in `investigation.blocked` and exit with an error. Keep the Run in place. The Coordinator stops. Status explains the correction without scheduling another attempt. Check the settings and run `argus env check`. Once it shows a Build, resume the same Run with `argus run prepass <run>`. A successful reading clears only the Build block. Keep tenant evidence, any tenant block and pending research. A configured tenant needs separate confirmation on the Run.
   - EXPLORE can proceed with an unknown Build. A configured version path with no usable Build produces an `env.warning` and disables Build tracking. A known Build goes through the Build change rules in section 6.7.
   - No reply, a redirect to sign-in with the session, or a failing health check triggers T7 when the Build requirement is met. A health response with `"ok": false` fails. A 404 on the health path only warns. A human can accept the same health failure on the same Build. Argus records that choice as an `env.warning`.
2. For each run page, in priority order, on the browser pool, pages without a `:name` part first (their links teach the others' values):
   1. Reach the page: replay its macro, or go to its route with its `:name` parts filled in (route values, below). A part with no value: open the page above it (the nearest page of the code map with no `:name` part, else `/`), read its links, then try again; still none: `error`, `no value for :<name>: no URL visited, no link on <page above> and no URL in the ticket names one; set it under [app.route_params]`, and nothing more is loaded. A page whose document answers 404 or 410, or whose title or a visible `h1`/`h2` in any frame says `not found` (English words only), is `error` with the reason, never `clean`, so its `impacted_page` obligation stays `OPEN`; the route's learned values are forgotten, and argus opens the page above and follows a link whose path is on the route, or ends in it (a module app served under a shell prefix): the error then says `reached through a link on <page above>: <path>`, or `no link to it on <page above>`, so the explorer starts from there.
   - **Route values.** Values for a route's `:name` parts, never invented. `[app.route_params]` wins (by route, then by name); then, newest first, a value learned per workspace in `route_values` (store migration 4) from: `discovered`, the item an explorer recorded with `--data` for a criterion's preconditions (store migration 5; a path, or a bare id put in the step's route when it has one `:name` part); `visited`, a URL a page or frame of the test account's browser ended on after a pre-pass load or an explorer command (argus holds the settled URL; the daemon records no navigation history); `link`, the href of a link on such a page, staging hosts only; `ticket`, a URL on `app.base_url`'s origin or a bare path in the ticket's text (never a bare number), read at `plan hydrate` and `run plan --replan`; `spec`, a path a Playwright spec or page object of the tests repo opens, with its constants filled in (store migration 6, section 9.1); `api`, an id a first-party JSON reply carried (`integrations/monitors.py` `paths`, read by the Monitor of every lease): only for a route with exactly one `:name` part and no value from any source yet, from a field called as the name (`unitId` for `:unitId`, never a bare `id`), else the id of the first record kept under a key that ends as the segment before the name does (`adminUsers` for `/admin/users/:userId`) or that the name is called after (`user`). A route with two `:name` parts gets nothing from a reply. The last two rank below every value a human or a browser saw working. A URL is placed on the route its path is on, or else on its tail with the fewest `:name` parts (a module app's `/modules/members/members/7` is `/members/7`; its list `/modules/members/members` is the literal `/members`, no value). One path is kept per route and source, so the values of a route with several parts come from one real URL. `run status` lists the Run's learned values with their source. A learned value is opened, briefed and replayed by `bug reverify` like a configured one.
   2. Resolve its cached locators and check each one is present; heal once on a miss.
   3. Screenshot at 1440x900 and 390x844; compare each with its baseline; check for overflow and occlusion. Canvases, in every frame, are masked and animations stopped, so a map or chart drawn on a canvas is no drift. A page has one baseline per viewport and tenant. The comparison key is `<tenant>|v3`. Older captures stay in history.
   4. Run the built-in accessibility checks: controls without an accessible name, `aria-labelledby` pointing nowhere, dialogs without a role, duplicate ids, inputs without a label. Repeated rows share one Signal (`:nth-of-type(n)` in the path counts as `:nth-of-type(*)`). The findings of a page's first look ever (no stored look at any viewport, tenant or capture version) are its baseline, stored as Signals without a hit; after that only a finding not stored before is a hit (a Section's are kept on its host page). Known findings never expire, so one that is fixed and comes back stays quiet.
   5. Compare each JSON response with the schema constraints of its operation.
   6. Run the probes the page is eligible for (8.6).
   7. Monitors watch throughout; any error records its trace id.
3. Each page ends `clean`, `anomaly` (a monitor, check or probe found something) or `error` (the page could not be reached, its check ran past 60 s, or the sign-in had expired). An expired sign-in also stops the pre-pass: no further page is checked, the Run takes T7 and waits at the plan Gate until the human signs in again and answers yes, and the next `run prepass` re-checks the pages the expiry left in `error`.
4. An `impacted_page` obligation becomes `VERIFIED` only when its page is `clean` and a reusable criterion checks the exact visible text on that page. Explicit record targets require separate checks. Replay needs current source evidence for that static result, with no record, setting or live update prerequisites. An `acceptance_criterion` obligation becomes `VERIFIED` only when a macro and assertion already recorded for that criterion pass; otherwise it stays `OPEN` for an explorer. To save a reusable check, finish with `browser wait "<expected text>"` on the target page and give `run record-page` the matching `--assert-text <AC>=<text>`. Recordings without a matching final assertion can navigate but are skipped as criterion checks. The Pre-pass counts a Macro replay as successful only on its target Page. A wrong landing clears navigation trust and a failed navigation falls back to the route. Sections still need their Macro. Sensitive waits run with the supplied text, but their history is masked and the steps are excluded from saved Macros. A successful check needs the expected text on the target page. The macro is named `ac:<ticket>:<AC id>:<first 8 hex of the BLAKE3 hash of the criterion's text>`: AC ids are positional, so a criterion whose text was rewritten has no macro until an explorer verifies it again.

`plan hydrate` and `map impact`, which the roadmap lists as pre-pass steps, run earlier, at T2 and T3. They are also zero-token.

### 6.3 What each budget dispatches

The budget decides which pages get an explorer. It does not stop an explorer that is running, and it limits nothing else (decision 21).

| | `lean` | `standard` (default) | `deep` |
|---|---|---|---|
| Pre-pass and probes | Full | Full | Full |
| Pages that get an explorer | Each page with an open check | Each page with an open check, an anomaly, an error or no cached navigation | Every run page, and every dark feature reachable from one |
| Open acceptance criteria after the pre-pass | Each open criterion's own step (6.6) gets an explorer, one at a time in `lean`, with a brief of at most 600 tokens | Each open criterion's own step | Each open criterion's own step |
| Pages cleared without an explorer | All the rest | Pre-pass `clean` and none of the conditions above | None |
| Brief size cap | 600 tokens | 1,200 tokens | 1,200 tokens |
| Mapper | Never | When unresolved edges exist, on a batch of at most 100 rows (section 9.4) | Same as `standard` |
| Backend logs | Queries are synthesized for each error and printed; the coordinator runs the pre-close sweep | The explorer pulls logs for an anomaly in one MCP call; the coordinator runs the sweep | Same as `standard` |

A criterion step whose criterion is no longer `OPEN` (a recorded macro the pre-pass replayed verified it) is `CLEARED` too; a page step no longer counts the criteria that have steps of their own. A page the policy clears has status `CLEARED`. Each cleared page adds a `prepass_saved` row to `token_ledger`, valued at the median estimated cost of the explorer pages in the last 20 Runs.

### 6.4 Gates

A Gate waits for a human only when one of its conditions holds. Otherwise it passes on its own and records `gate.auto_pass`.

| Gate | Waits when |
|---|---|
| Plan approval | A blocking ambiguity is open. Drift changed the acceptance criteria. `env check` found the app unhealthy. The Build changed since the Run was planned. The Run was started with `--review`. |
| Close decision | An obligation is `OPEN`. Drift changed the acceptance criteria. A bug's cause cannot be placed (6.5). A `SUSPECTED` bug of the Run has had no second-strike attempt (a sweep run at the close Gate can find one). The Run was started with `--review`. |

Without `--review` the engine passes most of these conditions itself (ADR 0005, 2026-12-12), and what it could not settle is recorded `UNVERIFIED` with its reason, so the Run ends `BLOCKED`:

| Condition | Without `--review` |
|---|---|
| A VERIFY page lacks a current frontend route declaration | Hold the plan for a human Decision on that page and Run. Only an explicit yes permits the page. General approval and answers on other Runs do not count. Keep approved pages when replanning. Check retained pages again and retire unanswered questions when declarations return. A route declaration proves provenance only. Ambiguous owners still prevent direct navigation. Existing path, parameter and network checks still apply. EXPLORE is exempt. |
| A ticket's blocking ambiguity is open | The criterion gets no explorer step and is `UNVERIFIED` at plan time, a re-plan's included (`not settled in the ticket ...`). The question stays open; an answer counts from the next Run. A Jira comment that names the criterion (first 200 characters, masked), else the validation rules the page's code holds for the one field the criterion names, is its hint. A hinted criterion with a page to check it on still gets its explorer step, and its obligation keeps the hint in a column of its own (`coverage_obligations.hint`): the Brief names the hint, and whatever is recorded for the criterion is capped at `UNVERIFIED` with the hint and what was recorded (no `ac:` macro is named for it; a bug it records is kept and listed; `--no-match` is capped the same way). The cap is one rule for every recorder: a macro the pre-pass replays and passes is capped as an explorer's record is. The hint stays until the criterion's text changes, so the cap outlasts a Build change and a re-plan. With no page to check it on, the criterion is `UNVERIFIED` at plan time with the comment in its reason. A hint decides nothing. |
| Drift changed the criteria | `next:` names `argus run plan <run> --replan` once per Run, and a reopened criterion's step is re-queued. A second drift waits. |
| The Build changed | The pre-pass starts over on the new Build once per Run. A second change waits. |
| An obligation with a page is `OPEN` at the close Gate | Keep it open while drift, a sweep, a bug check or another condition holds the Gate. Otherwise mark it `UNVERIFIED` in the same transaction as closure. |
| A bug's cause cannot be placed | Not the ticket's own, and one `anomaly` obligation `bug <id>` is `UNVERIFIED`. |

An unhealthy environment, a dead sign-in, and every question of the Run's own (`run_id` set) still wait. With `--review` every condition in the first table waits, as before.

At the plan Gate the human answers ambiguities (`run plan --answer`, which stores a Decision) and approves. At the close Gate the human waives an obligation with a reason, re-queues its page, or aborts.

### 6.5 QA Status

Decided once, at T11, for a VERIFY Run. An EXPLORE Run has none; its report lists bugs and signals.

1. `FAILED` when an obligation is `FAILED` by a `CONFIRMED` (or since `FILED`, or `REGRESSED`) bug whose sighting in this Run has `own_change = 1`. A `FAILED` `backend_sweep` obligation counts every bug the Run's sweeps found, not only the one it names.
2. Otherwise `BLOCKED` when a confirmed bug caused by the ticket has no failed obligation, or any required obligation remains unverified, was waived or failed. A backend sweep marked `N/A` is exempt.
3. Otherwise `PASSED`.

The close transition records unlinked bug IDs. Status, the Markdown report and the Jira draft use that record. Older results stay fixed. Briefs label answers by ticket, page and tenant. Conflicts need human interpretation. An answer after planning applies on the next Run. An unchanged criterion already settled at plan time gets no new step.

A bug is the ticket's own when the code map connects it to a file the ticket's change touched. A bug with an endpoint or a top stack frame is connected only to the files those name: the endpoint's operation (or its REST client and controller nodes), everything they lead to across repos, and the page code that calls them; and the page's file the frame names, by function or file name. A bug with neither is connected to the components its page is built from. When the code map cannot place it (nothing is found), the close Gate waits and the human decides. A bug that is not the ticket's own is listed in the report and never makes the Run `FAILED`. Each sighting event records what placed the bug (`via`: its endpoint, its stack frame, or the page's components, the last marked weak), and the report prints it, or says the code map could not place it. A Signal never changes QA Status.

An `UNVERIFIED` obligation lacks sufficient evidence. Its reason appears in status and the report. It permits closing but prevents a passing QA Status. The report uses the last recorded check, including its expected result, observed text, browser step or successful Pre-pass replay, and supporting data when present. Historical Runs retain their original records.

The Run engine keeps questions, answers and Pauses in `engine/decisions.py`. The lease queue in `engine/leases.py` selects pages, builds explorer briefs and records results. The ticket reader learns routes during hydration and re-planning. `engine/summary.py` supplies the same Run facts to status, the report and the Jira comment. `views/run.py` formats those facts without reading the store.

One engine module writes obligations, `engine/obligations.py`, with one function per event: a plan, an explorer's record, a pre-pass check, a blocked page, a sweep, an unplaced bug, drift, a Build seen late, a Build change, the close Gate, an approval and a waiver. Its callers say what happened (what an explorer said, how the sweep ended); the module decides what that does to the obligations: which ones it settles or reopens, who is named as their resolver, and the cap on a hinted criterion. A test fails on a write from any other module.

### 6.6 Leases, strikes and recovery

- **Steps.** The queue holds page steps and criterion steps. Each acceptance criterion is its own step, on the page where its result is checked (the planner's pick, by a route in its text, then shared words, then the top impact hit), at that page's priority and claimed before the page step on a tie. A criterion step owes its criterion only; a page step owes its page's obligations except a criterion that has its own step. A criterion step's brief adds `Goal: <the criterion's text>`, `Preconditions (as read from the text): ...` (the `Given ...` clause and each noun phrase with a restricting clause, `a unit with status Fault`; else `none stated: read them from the goal`; a hint only, since a pattern can miss a phrasing), `Target: <route>`, and the rule: take as many steps as the preconditions need, find the data through the app's lists and filters, finish on the target page, and record what was used (`--data`/`--found-by`, or `--no-preconditions`). A page step's brief that owes a criterion says the same on its `Record:` line. The pre-pass checks page steps only. A step out of tries is `BLOCKED` alone; only a page step's reopens its page's pre-pass check. The close Gate's re-queue puts back an open criterion's own step.
- **Verifying.** Finish page checks with `browser wait "<text>" --scope <ref>` on the leased page. Record `--verified <ids> --expected "<text>" --checked "<description>"`. A click, idle wait or description alone provides no content evidence. A criterion also needs `--assert-text <AC>=<text>` and the qualifying record and filter in `--data` and `--found-by`. Use `--no-preconditions` only with a source-confirmed static result or a record-independent rule with verified inputs. Explicit and source-derived prerequisites still apply. Incomplete records are refused. Keep the same lease and correct the record. Only an explicit `--done --missing` queues another attempt when one remains. The next Brief gives the reason. After the last attempt the obligation becomes `UNVERIFIED` with that reason. A complete search with `--no-match` ends unverified immediately.
- **Claim.** `run claim-page` takes the highest-priority `QUEUED` page inside one `BEGIN IMMEDIATE`, sets it `CLAIMED` with a new lease id and an expiry 180 seconds ahead, and returns the brief. `run brief <lease>` prints a live lease's brief again, built from the store as it is then; the lease and its tries stay as they are.
- **Heartbeat.** Every browser command renews its live lease at the start, while running and at completion. Five consecutive command failures still stop the browser. A failed scoped wait distinguishes a missing or hidden scope, no visible match and multiple matches. There is no separate heartbeat command.
- **Expiry.** An expired lease or unrecorded release restores the attempt. Two consecutive abandonments block that step and leave its obligations open. A recorded result, explicit requeue or Build restart clears the abandonment count.
- **Stop.** The `SubagentStop` hook releases the stopped explorer's lease at once.
- **Circuit breaker.** After 5 consecutive failed tool calls under one lease the guard denies further calls under it; the explorer's only remaining move is `run record-page --blocked`.
- **Reaching a page.** The brief's `Open it:` line names the path to open; a line after it, or the `No path to open` line when no value was learned, names the page above to start from (`from: argus browser goto <page above> --lease <lease>`). An explorer whose `goto` fails, or whose output says the page `reads as not found`, reaches the page through the app's links from there and tests it there. It records `--blocked` only when that fails too, with `--reason "<the step that failed>"` (masked, 300 characters), which `run status` lists under `blocked pages (the step that failed):`. The skills ask the human for a `[app.route_params]` value only when such a reason says no link led to the page.
- **Two strikes.** Use `bug reverify <bug> --run <run>` for Run-specific checks. Standalone commands use the latest sighting. Both manual and automatic close require an attempt after the latest observation. A bug is `SUSPECTED` at first sight. `bug reverify` replays the browser commands that led to it, taken from the ledger, in a fresh context. If it fails the same way the bug is `CONFIRMED`. A bug the pre-pass saw (no lease, so no steps) gets its page loaded instead, and is confirmed only when its recorded status and endpoint show again. `bug reverify` prints one verdict: `reproduced`, `not reproduced`, or `could not be checked: <why>`. The last one covers a step that failed, a bug with nothing recorded to look for, a route part with no value, an explorer that never went anywhere, and a bug the backend sweep found (its error is in the logs, which no page shows, so no browser is opened). A bug with no verdict stays `SUSPECTED` and is reported as "to check".
- **Evidence of a Sighting.** A Sighting holds one Evidence hash. The daemon logs what an explorer's browser captures (a `browser screenshot`, a Monitor hit's flush) in a `browser.evidence` event for its lease, taken from the session itself, never read back out of printed text; a command that failed still logs what it captured. An explorer's Sighting holds its lease's most recent Evidence; a pre-pass Sighting the first of its page's; the second Sighting of `bug reverify` the Evidence of the replay's Monitor hit that matched (none when only the expected text showed). The rest stays in the Run's events, which keep it from the garbage collector.
- **Concurrency.** Claims and next-command suggestions use the current Workspace limit `max_explorers` across all Runs (default 3). Lowering it leaves live leases in place. A lean Run can hold one Lease.

### 6.7 Resuming in another session

- `run status` prints the Run's state and the one command that moves it forward. All state is in `runs` and the ledger; nothing depends on a session. It offers `run claim-page` only when a claim can succeed: with `max_explorers` leases live across all Runs, or a `lean` Run already holding one, it names `run record-page` for a live lease instead (the Run's own first), since recording one is what frees a slot.
- Only `/argus:test` and its `run start` command accept one ticket number in place of a full key. The skill passes the argument unchanged. Before validation or lookup, `run start` prefixes ASCII digits with `jira.project_key` from `.argus/config.toml` and a hyphen. That same project is used for filing bugs. A missing project stops number-only input with instructions to set it or supply a full key. Explicit keys always win. The Run stores and displays the full key.
- `run start <ticket>` resumes instead of starting when the ticket has an open Run for the same tenant that has not reached `CLOSED`: it prints `resumed <run>: an open Run for <ticket>` and that Run's status. A Run that was aborted, closed (whatever its QA Status) or reported is never resumed, so it leaves nothing a new start must go through. An EXPLORE start always makes a new Run.
- An interrupted pre-pass is run again; pages that already hold a result for the Run's Build are skipped.
- A blocked Criterion step keeps the Page’s clean pre-pass result. Only a blocked Page step can reopen that result. Status labels blocked Criterion steps with their IDs and shows the latest attempt’s reason, including a final release or expiry. Missing reasons show as `No reason recorded`.
- Re-planning preserves the Page, Hint, step and attempt count for the same Criterion ID and text. A changed or renumbered Criterion starts fresh. Explicit requeue and Build restart reset attempts.
- **Drift** is checked at `run prepass`, at the first `run claim-page` after the daemon starts, and at `run close`: a fresh ticket read is hashed and compared with `ticket_hash`. On a mismatch the fresh acceptance criteria are compared with the dossier's. When they are unchanged the drift is a note: a `drift` obligation is recorded already `VERIFIED` (its text says the criteria did not change), so `run status` and the report show it, and it holds no Gate and does not cap QA Status. When they changed, or the dossier cannot be read, the obligation stays `OPEN` and the Run waits at its next Gate. The human either re-plans (`run plan --replan`: back to `PLANNED`, keeping verified obligations whose text is unchanged) or proceeds, which records a waived `drift` obligation and so caps QA Status at `BLOCKED`.
- **Build change.** A Run belongs to one Build. Adding, removing or changing a manual version counts as a Build change. Reordering entries does not. Manual tracking cannot detect deployments unless someone updates the versions.
  - During the Pre-pass, `engine/build_change.py` restarts the checks on a changed Build once per Run. A second change or `--review` waits for a human at the plan Gate. A refusal leaves `run close --abort` as the next step. Each T7 event records its `pause` as `env`, `build` or `sign-in`. For older events, a failure means `env`, a different Build means `build`, and the rest mean `sign-in`.
  - Restarting discards Pre-pass results and removes Build drift. The ledger reopens every VERIFIED or FAILED obligation and every UNVERIFIED obligation resolved by the Pre-pass, an Explorer, the Sweep or the close Gate. Waivers, ticket drift and obligations left UNVERIFIED from the start by the ticket or map remain in place.
  - Read the latest manual versions locally before finishing the Pre-pass and before operations that can close the Run. These include recording, releasing and expiring page Leases, rechecking a Bug, answering a Decision, completing a Sweep, waiving a check and closing by hand. Read the configuration outside the database write. Compare the Build and apply the result inside the same write as the Run change. A restart leaves the Pre-pass pending. A missing or incomplete manual Build stops VERIFY.
  - After the Pre-pass, a changed or missing manual Build leaves an UNVERIFIED drift obligation with the reason. Keep the Run's original Build. Automatic and human closure cannot produce PASSED with this obligation, even if the old versions return.
  - For automatic tracking, `run close` uses the no-session `env check`. A different Build leaves the same UNVERIFIED drift obligation. If the endpoint gives no Build, close leaves the Build unchanged and reports `Build not re-checked at close` with the reason.

## 7. The Jira boundary

Reads are automatic and go through `acli` (`workitem view`, `workitem search --paginate`, so a search returns every result rather than its first page, ). `workitem view` always passes `--fields summary,description,comment` plus the mapped `[jira.fields]` ids (view's help gives `--fields summary,comment` as its own example), so the ticket's comments come with the one read. The comment texts (Jira's `fields.comment.comments[].body`, text or ADF) only ever feed a hint (6.4): any other shape gives no comments, comments are not part of the ticket hash, and the reply's shape on a real site is unverified. Argus tolerates `acli` returning an error body with exit code 0. Argus stores no Jira credential. A lookup of named keys (`key in (...)`, through `jira.search_keys`) compares the keys Jira returned with those asked for: `acli` drops a missing key from a list silently (exit 0), and fails a query whose keys are all missing with exit 1 and `✗ Error: failed to parse JQL query: issue does not exist or you do not have permission to see it`, which counts as "not found", not as a failure (`jira.not_found`). A `workitem view` of a missing key is reported as `<key> was not found in Jira (or you may not see it)`. `inbox` asks about FILED bugs' tickets in such lookups of at most 50 keys each and names the keys Jira does not have under a `[WARN] not found in Jira: ...` line, leaving their bugs `FILED`; a batch that fails for another reason is reported under a `[WARN] Jira sync skipped` line, and the other batches still mark their done tickets' bugs `FIXED`. `bug search --jira` whose words are all ticket keys is such a lookup too, and `map explain <key>` says `not found in Jira: <key>` over its local packet.

Missing fields, malformed comments and incomplete pages produce notices or read errors without quoting the reply. A valid empty comment list gives no warning. An error from the client on standard error also counts as a failure on exit zero. A completed Jira write whose local update fails stays claimed so a retry cannot duplicate it.

Writes follow one path. There are two kinds: `create_bug` and `comment`. `create_bug` runs `acli jira workitem create --from-json <file>`, the file holding the Draft's JSON payload. `comment` runs `acli jira workitem comment create --key <key> --body-file <file>`, the file holding the Draft's `body` text as plain text (`comment` is a group of `create`, `delete`, `list`, `update` and `visibility`; `comment create` has no `--from-json`). Argus never passes `--edit-last`, which rewrites an older comment, or `--editor`, which waits on a terminal. `tests/fixtures/acli/` holds the `--help` output of these commands and `tests/test_acli_contract.py` checks every flag argus passes against it; the files are reconstructed from the user's report until the real output replaces them. The guard's raw-`acli` read list (section 11.3) holds `workitem view` and `workitem search`, which argus runs, and neither write.

| Step | Who | What happens |
|---|---|---|
| 1. Stage | coordinator | `bug update --stage` (a bug ticket) or `run report` (the verification comment) writes a Draft to `jira_drafts` with its `payload_sha256`. |
| 2. Preview | coordinator | `bug publish --preview <draft-id>` prints the exact payload and its hash. The coordinator stops and shows it. |
| 3. Mint | human, through the coordinator | `bug publish --mint <draft-id> --sha <hash>`, with the hash the preview showed: preview and mint recompute it from the payload (never the stored column), so a payload or hash changed in the store after the preview is not minted. The guard answers this command with a permission prompt every time (D9), so the approval is a recorded click. The daemon then writes `.argus/approvals/<token_id>.json`, mode `0600`, valid 300 seconds: `{token_id, draft_id, action, target_key, payload_sha256, expires_ms}`. |
| 4. Pre-check | `PreToolUse` | For `bug publish --approve-token <token_id>` the guard checks that the token file exists, is `0600`, is unexpired, and names this action and target. It does not remove it. |
| 5. Publish | `integrations/jira.py` | Recomputes the Draft's hash and compares it with the token. Unlinks the token file; if the unlink fails, another caller consumed it and the publish stops. Only then runs `acli`. Records the resulting key and marks the Draft `PUBLISHED`, or `FAILED`. |
| 6. Backstop | `PostToolUse` | Unlinks the token if it still exists and removes every expired token. |

Rules:

- A token is used at most once and for exactly the payload the human saw. A failed publish needs a fresh approval. Local preparation happens before consumption. Repeating `run report` regenerates the file with the existing draft. Use `run report <run> --restage-comment` for a failed comment. For uncertain delivery, verify the write is missing in Jira before adding `--confirmed-absent` to the restaging command. An existing pending bug draft is reused.
- If publication stops after claiming a draft, a human checks Jira for the exact write. Use `argus bug reconcile <draft> --published <key>` for a confirmed write or `--confirmed-absent` for a confirmed absence. Stop if uncertain. Recovery requires exclusive access while publishers share a workspace lock. It changes local records only. A missing write needs a fresh draft and approval.
- **D15 (default).** A raw `acli` write verb and any write tool of a Jira MCP server are denied outright, for every agent, with or without a token. `bug publish` is the only write path. The roadmap allows a token to cover a direct MCP write; argus does not, because the guard cannot hash a payload it did not build.
- Explorers and mappers are denied the mint and publish commands, as every command outside their lists (11.2).
- Attachments and status transitions are not automated; `run report` prints what to do by hand.

**The field list (2026-12-11).** `acli` has no command that lists a site's fields. So the first `plan hydrate` of a workspace reads its ticket once more with `workitem view <key> --fields '*all' --json` and saves each field id the reply holds, with its name when the reply names it, as `.argus/jira_fields.json`: the list `admin doctor` checks `[jira.fields]` against. A file already there is never replaced. When no `acceptance_criteria` is mapped and a custom field's name or text reads like acceptance criteria, the reply's notice names that id. It proposes; the human sets `[jira.fields]`. A Jira failure changes nothing. Unverified on a real site: whether the reply names fields; without names the list holds ids only.

**Team fields (`[jira.fields]`, optional).** Teams keep acceptance criteria and repro steps in custom fields, and one site can hold hundreds of fields with repeated names (two called "Severity"). So the untracked config maps roles to field **ids** only: `acceptance_criteria`, `steps_to_reproduce`, `environment`, `severity` and `build`, each `customfield_<digits>` or a system id such as `environment`; a name, or a role not in that list, is refused. When any role is mapped, `workitem view` is run with `--fields summary,description,<ids>` (this flag is not yet checked against the installed `acli`), and the hydrator reads each mapped value as text (ADF flattened; an option, version or user by its value or name; a list joined). Criteria from the `acceptance_criteria` field come first, then the description's, less those the field already states (case aside); a number already taken gets the next free one; the other roles are kept as the ticket's details, rendered in the Ticket dossier and part of `ticket_hash`, so a change to them is Drift. With nothing mapped, the view, the criteria and the hash are exactly as before. The hydrations of `plan hydrate`, `run plan --replan` and the claim-page drift check use the map; `run prepass`'s drift check must too (until it does, a mapped field reads as Drift there). `admin doctor` checks each mapped id against `.argus/jira_fields.json`, Jira's field list as the user saved it (`<site>/rest/api/3/field`, a JSON list of `{id, name}`), and warns "not checked" without it; it never asks Jira. `create_bug` Drafts do not fill these fields yet: how custom fields go into `workitem create --from-json` is unknown until `acli jira workitem create --generate-json` is seen.

## 8. Browser

### 8.1 `system_channel` (default backend)

- One browser per daemon: `chromium.launch(channel="chrome" | "msedge", headless=True)`. The channel values are documented by Playwright (inspected). The laptop has Chrome only (Gap Card 4 answered A).
- Each lease has its own pages and network events. Without a persistent profile, a lease gets an isolated context from the saved login. An empty isolated context can compare a diagnostic GET during login.
- **Workspace profile** (user decision, 2026-12-10). Each Workspace keeps its browser profile in `<data dir>/workspace-profiles/<Workspace path hash>`: each folder is created `0700` without following a symlink, and one that is a symlink, not the user's, or wider than `0700` is refused, as the vault keyfile is. `launch_persistent_context(user_data_dir=<profile>, channel=<the system channel>, service_workers="block")`, with the pool's launch flags and browser folder, opens it in a browser of its own; it is called only in `integrations/browser_pool.py` (`tests/test_architecture_dag.py`). The daemon keeps that context open (warm) and shares it among the test account's leases: each lease gets its own pages, the context's events for those pages only, and its own network layer, to which the context's one route hands its pages' requests. Chrome drops a profile's session cookies when its last page closes, or the browser does (measured), so the context's first blank page stays open, and a profile reopened after a restart (lazily, on first use) gets back the session cookies of the vault's copy it lacks. Every 10 minutes a keep-alive reloads each origin of `auth.origins` in pages of its own, whose writes may reach the sign-in hosts as sign-in's may (a token refresh posts there), and exports `storage_state()` to the vault. A keep-alive that finds the profile's browser closed reopens it and tries once more; any other failure goes to `.argus/daemon.log` and the next tick tries again. After the reload it makes the `auth status` check through the keep-alive's own pages, which is no use of the test account: on a redirect to sign-in (signed out, never a failed check) it closes the profile, leaves the vault's entry as it was, and logs `run argus auth login`. The daemon closes a profile, and may exit idle, only once `auth.keep_warm_hours` (default 10, 1 to 24) have passed since the test account's last sign-in or use. Risk: the profile's cookies and tokens sit in a `0700` folder outside the encrypted vault, readable by any process of the user's. The data dir is in the guard's `secrets.deny_paths` and `admin setup`'s Read deny rules, so the agent cannot read it.
- **Sign-in.** `auth login` opens the test account's profile headed (a persistent context as above), using its first blank tab or creating one if needed. The app may open its own sign-in popups. The human signs in and closes the sign-in window when the app has loaded; no visit to a sign-in host is required, since a single sign-on may need none. Argus waits up to 10 minutes, and refuses when the window closed on a sign-in URL, a blank page or an error page. Argus samples cookies every second, on app document responses and on page load. It keeps the latest snapshot from the open tab because closing the last tab can clear session cookies even when the final storage export succeeds. Before it sends the request the client prints `a browser window opens: sign in, wait for the app to load, then close the window`, since the reply only comes once the window is closed. It then reopens the profile headless in the daemon, visits every origin listed in `auth.origins` there (no new window; the reply's first line says so), so that each module origin has its own session, exports `storage_state()` with each origin's `sessionStorage` and the first-party `Authorization` header its pages sent, and stores it encrypted in the vault, replacing the test account's entry. A new context or tab of the test account gets that `sessionStorage` back before the page's scripts run, only where the tab has none of its own, and its direct requests carry the saved header. Neither ever reaches a log or an output. Passwords and MFA secrets are never stored: only what the browser keeps. It then makes the `auth status` check (below) on each origin through the warm profile and prints its real verdict; the command exits 1 unless every origin's check says signed in. When one does not and `auth.check_path` is set, argus suggests a check: while the person signed in it recorded each GET to an `auth.origins` origin that answered 2xx (origin and path only: no query, no body, no sign-in call; fetch and XHR first), and it requests up to 5 of them with the session and from a context with no cookies, and prints `suggested: [auth] check_path = "<path>"` for the first that answers 2xx with the session and, without one, 401, 403 or a redirect to a sign-in URL; or, when none does, how to pick a check by hand. It never writes `config.toml`. The reply also prints the cookies per host of the app (`auth.origins`, `app.base_url`) and `app.auth_hosts` only, each host's earliest expiry (`session only` when none expires), leaving out cookies that end within 2 minutes (sign-in nonces), with their count always shown, 0 included, and `argus keeps the profile warm until <time>`, argus's own keep-alive window. When `app.auth_hosts` is unset, the sign-in window learns the sign-in hosts instead: a write refused only for leaving the staging hosts goes out when it is the window's own main-frame navigation (a form the human submits, and its redirects) or goes to the host the window's page is on (an identity provider's own sign-in calls). The deny rules run first and still bind, and any other write off the staging hosts (a telemetry beacon) stays refused. Once the human has signed in, up to 8 such hosts (host, or host:port) are added to `.argus/vault/sign_in_hosts.json` (16 in all), and the reply prints `learned sign-in hosts: <hosts>`; a failed sign-in records none. That file sits in the vault folder so the guard's secret paths, the `Read` deny rules and the sandbox's `denyRead`/`denyWrite` fence it from the agent as they fence the vault: it widens where sign-in may write. The daemon adds its hosts to its in-memory policy's `auth_hosts`; `guard_policy.json` stays a function of `config.toml` (the guard does not read `auth_hosts`). Risk: a sign-in window that lands on a site off staging sends that site's own writes and learns its host; the reply names every learned host, and deleting the file forgets them. When `app.auth_hosts` is set (even `[]`), it is exact and nothing is learned: for each host the network layer refused a navigation, a form submission or a sign-in call to (resource type `document`, or a sign-in URL; host and method only) it prints `add <host> to [app] auth_hosts`: a single sign-on chain needs every host it passes through. Other writes refused for not going to a staging host (telemetry beacons and the like) are one line, `ignored: N background writes to <hosts>`: they are never sent, and their hosts are never suggested. While a sign-in waits for its window, `auth status` says so, and a second `auth login` is refused. `auth status --json` returns one object.
- **Vault.** `.argus/vault/`, encrypted with ChaCha20-Poly1305; the key is derived with Scrypt and kept in a `0600` keyfile under the user's data directory. The OS keyring is never used (user decision, 2026-12-09): the laptop is WSL2, no keyring package is an allowed dependency, and a keyring call can hang.
- **Expiry.** With `auth.check_path` unset (the default), `auth status` and `auth login` open each origin in a page of the test account's browser, wait up to 10 s for the load and for the network to settle, and read where the page ended: on a staging host and not a sign-in URL (the rule below) is `signed in (the app loaded)`; a sign-in URL, or a host off the staging hosts (an identity provider not yet learned), is `signed out (loaded a sign-in page (<masked URL>))`; no answer is `check failed: no answer from <origin> in 10 s: the session may be fine; check again with argus auth status`. The keep-alive reads the URLs its own pages ended on, so it takes no lease. An app that shows its sign-in form at its own URL needs `check_path`. With `auth.check_path` set, `auth status` makes one cheap authenticated request per origin instead, through the network layer: `auth.check_method` (`GET`, or `POST` with `auth.check_body`, for a GraphQL-only API) on `auth.check_path`, redirects not followed. A 2xx reply (whose body holds `auth.check_expect`, when set: a dotted key with a value in a JSON body, else text) is signed in; a redirect to a sign-in URL (a sign-in host, or a sign-in path segment) is signed out; anything else, a refused request included, is `check failed: <status>`, never signed in; a request with no answer within 10 s is `check failed: no answer from <check_path> in 10 s: the session may be fine; check again with argus auth status` (an ended session can hang the check, but so can a slow server, so it is no verdict, and no timeout is ever called an expired session). A good check is an authenticated GET that answers 2xx only with a session: a current-user endpoint, or any page or asset the edge gates. For a GraphQL-only app: `check_method = "POST"`, `check_body` a trivial query the app answers only signed in, and `check_expect = "data"`. It prints the session's cookies per host as `auth login` does and until when argus keeps its profile warm, and exits 1 unless the account is signed in on every origin. `admin doctor` asks a running daemon for the same check and warns on failure; without a daemon it reports the entry as stored, not checked. After each sign-in, keep-alive and `auth status`, `.argus/daemon.log` gets the state's masked summary: per cookie domain the cookie count and earliest expiry, per origin the localStorage key count, never a name or value. A sign-in that expires mid-Run ends the page as `error` and the Run waits at a Gate until the human signs in again. The pre-pass reads it from the page itself: a signed-in test account's page that ends on a sign-in URL (the rule `auth status` reads redirects with) is an expired sign-in.
- **Silent refresh (2026-12-11).** A pre-pass page that ends on a sign-in screen, or an env check redirected to sign-in, first asks for one keep-alive tick for the account (`Auth.refresh`, one at a time per Workspace): the keep-alive pages may post to the sign-in hosts, a lease's pages may not. When the server still knows the session afterwards, the state cached for the pre-pass is dropped and the page or check runs once more; only that result counts. A failed refresh, a test account with no profile, or a second sign-in screen reaches the engine as an expired sign-in, as before. The env check's report says the redirect to sign-in in its own field (`signed_out`), never only in its text, which is cut at 400 characters. Saved state includes IndexedDB (`storage_state(indexed_db=True)`).
- **The page check's seam.** `integrations/page_check.py` decides what one page's pre-pass check found: how the page is reached (its macro; a link on the page above for a route part with no value; its URL), when it is not found, when the sign-in expired, and the result, findings and evidence. It asks a browser for nine steps (open a URL, learn its links, replay a macro, take a screenshot, say whether it is a sign-in screen, audit, run the probes, the Monitor hits, the calls made). `LeasePage` takes them to Playwright on a fresh lease; `tests/test_page_check.py` drives the same decision with an in-memory browser, in CI.
- **Role coverage.** A Ticket mentioning a role gets a non-blocking note. Only the signed-in account was checked. The Run makes no claim about access for another role.
- **Tenant.** Switching tenant is a macro, recorded once on the laptop.

### 8.2 `cdp_attach` (specified, not built: Gap Card 8 answered B)

- Launch the Windows browser from WSL2 with a debugging port and a dedicated profile folder under the Windows temp directory, its path converted with `wslpath -w`. A debugging port is refused on the default profile from Chrome and Edge 136 (roadmap-stated, assumed).
- Endpoint: `http://127.0.0.1:<port>` under mirrored networking. NAT networking is not supported: a Windows listener bound to loopback is not reachable from WSL2 without a port proxy that needs administrator rights (assumed).
- `connect_over_cdp` exposes the existing default context as `browser.contexts[0]` (inspected). Contexts are documented as isolated from one another; whether one created over CDP shares anything with the default context is not stated (inspected). Argus therefore loads sign-in state into each context exactly as in 8.1.
- What it would add over 8.1: the Windows trust store and device certificates. What it would not add: the human's existing sign-in, because the dedicated profile starts signed out (assumed).
- Build rule: only if the two cards pass **and** `system_channel` shows a certificate or sign-in failure at work that this would fix.

### 8.3 The `browser` command family

A Session delegates snapshots, reference and intent lookup, actions, network settling and finding collection to its browser adapter. Navigation, keyboard and screenshot commands use that adapter too. The Session keeps the successful part of an interrupted batch. A secret fill is masked even in its in-memory step. Arbitrary JavaScript stays outside the adapter.

New in argus (decision 12). Every command takes `--lease <id>`, which selects the context and renews the lease.

| Command | Does | Returns |
|---|---|---|
| `browser goto <route or url>` | Navigates; replays the page's macro when a route is given and one exists. | Scoped snapshot. |
| `browser snapshot [--scope <ref or intent>] [--depth N]` | `aria_snapshot(mode="ai")`. | The snapshot with element references. |
| `browser click <ref or intent>` | Clicks. | What changed in the page structure. |
| `browser fill <ref or intent> <text>` | Types into a field. | What changed. |
| `browser select <ref or intent> <option>` | Chooses an option. | What changed. |
| `browser press <key>` | Presses a key. | What changed. |
| `browser wait <text or 'idle'>` | Waits for text or for the network to settle. | Scoped snapshot. |
| `browser eval <expression>` | Evaluates a JavaScript expression in the page. | Its JSON value, capped. |
| `browser screenshot [--scope <ref or intent>]` | Stores a screenshot as evidence. | The evidence hash. |
| `browser batch <steps>` | Runs 1 to 20 steps, a JSON list given inline or as `@<path>` (12.2), each exactly `{op, target}` (`goto`, `click`), `{op, target, value}` (`fill`, `select`; a `fill` value may be empty) or `{op, value}` (`press`, `wait`), all checked before the first runs, each recorded as its own step. It stops at the first that fails and names it. | One output: a snapshot after a `goto`, a `wait` or a stop, else what changed. |
| `probe <name> [--form <intent>]` | Runs one probe (8.6). | The probe's findings. |

- An element is named by a reference from the latest snapshot (resolved with `page.get_by_ref`, Playwright 1.64) or by an intent from `locator_cache`. A successful command on an intent confirms its locator; a reference that worked is offered back as a new intent.
- **Output caps.** A change report or other output is 250–600 tokens, a snapshot 250–1,200 (user decision, 2026-12-11: a real app's data page runs to several thousand): scoped to the acted-on region, and truncated with a count of what was left out. A snapshot over its cap first folds each navigation landmark, and the repeats of a run of sibling rows, to one line naming the ref whose `--scope` shows it whole. Each output also lists the monitor hits since the previous command, one line each. Every output adds a `browser_output` row to `token_ledger`.
- All page text reaching the model is wrapped in `<untrusted_evidence nonce="...">` after control characters are stripped.

### 8.4 The network layer

Applied to every context by route interception, for the pre-pass and for explorers alike.

Page lookups cache successful matches only. A later request or monitor finding can see a page added since the previous lookup.

| Rule | Behaviour |
|---|---|
| Deny list | A request matching the deny list is aborted. The caller is told which rule matched. An event is recorded. |
| Staging only | A request that is not `GET`, `HEAD` or `OPTIONS` to a host outside `staging_hosts` is aborted. `staging_hosts` defaults to the host of `app.base_url` and of each `auth.origins` entry (any port), worked out when `config.toml` is read so the config, `guard_policy.json` (`admin setup` writes and prints them) and `admin doctor` agree; `auth.origins` defaults to `base_url`'s origin. A set key is used as written, so derivation never widens it. The sign-in hosts (`app.auth_hosts`, or those learned at `auth login`, 8.1) are allowed during `auth login` only. An entry may name a port (`host:port`), which then must match exactly; without one any port matches. |
| Event streams | A GET requesting `text/event-stream` can stream directly when no read rule applies. With read rules, Argus enables Chromium Fetch interception during document loading. Main-frame EventSource, fetch and XHR streams on protected pages use the browser connection. Playwright checks the first request and Argus checks redirected reads through Chromium before each hop. Without protection, check each stream hop directly, refuse cross-origin redirects and abort after two seconds per unresolved response (`redirect.timeout`). A 200 response with media type `text/event-stream` stops holding the idle wait open at headers. Ordinary requests still count until completion or failure. |
| Not covered | WebSocket traffic is neither filtered nor recorded. |
| Information only | `[app] telemetry_hosts` lists exact, reviewed external hosts. Background POSTs refused by the staging rule stay blocked. Deny rules, navigation and sign-in failures keep their warnings. Count those reviewed refusals and the specific browser warning that the unload permission is disabled separately per Run. Show the totals in status and reports. |
| Noise | A `HEAD`, a call whose path ends in `/v1/traces`, and a call matching `[app] ignore_noise` (`METHOD /path-glob` or `/path-glob`) still pass the rules above but never hold up the network's idle wait, never count as a write, and are not recorded as API calls. |
| Trace capture | On first-party API origins (`app.api_origins`; unset, every http(s) origin on a staging host, never a wider site guess, which could take in production): read the request's `traceparent`; if there is none, add one. Never replace one. Record the trace id with the response's correlation headers. |
| Flight recorder | A 15-second ring buffer of requests, responses and console lines per context, flushed with a screenshot when a monitor fires. Credentials are scrubbed. The body of a sign-in, session or token call is never kept (D2). |
| Fault injection | `probe_network_fault` may replace a response on an allowlisted first-party API origin with a 500, a 429 or a timeout. Nothing else rewrites responses. |

### 8.5 Locators and macros

- **Resolution order:** `test_id`, then role and accessible name, then `stable_selector`, then the source component's reference. Budget: 5 ms in-process for a cache hit.
- **Saved names** must still match the control when used. Preserve stored IDs and selectors during temporary misses. Count a repair only when an anchor changes. If a matching label remains but the role disappears, set `a11y_regressed` and raise a `wcag` signal.
- **Indirect navigation** uses the named entry control for a popup, frame or overlay. Pre-pass, Explorer and replay explain the entry when direct navigation is unavailable.
- **Macro steps:** a JSON list of `{op, intent or route, value}` with `op` in `goto`, `click`, `fill`, `select`, `press`, `wait`. Values never hold secrets. `writes` is 1 when any step submits data.
- **Seeded locators:** rows read from the tests repo (section 9.1) have no `confirmed_ms`. They resolve like any row; the first heal or confirmation makes them ordinary rows.
- **Spec macros** (2026-12-12): a tests-repo test that does `goto(<constant path>)`, exactly one click on a named link, tab or menu item, then `expect(page).toHaveURL('<path>')` gives an unverified navigation macro named `spec:<path>` (a goto and that click, its locator seeded on the start page) for the page reached, unless that page has a macro already. A fill, a button or any other action in between drops it, so a spec macro never writes. The pre-pass replays it like any unverified macro; until one replay passes it does not count for `has_navigation`, so the STANDARD budget never skips a page for it.
- **Harvest:** when an explorer verifies an obligation, the browser commands from the page start to that point are stored as an unverified macro. A macro is trusted after one clean replay by a pre-pass.

### 8.6 Monitors and probes

Monitors (passive, always on): uncaught script and promise errors; hydration mismatches; console errors; visible `NaN`, `undefined`, `[object Object]` or raw translation keys; broken images; HTTP status 400 or above; GraphQL `errors[]`; a GraphQL 2xx answer (not 204, a sign-in call, an event stream or a multipart answer) that is not JSON, is malformed JSON, or is an object with neither `data` nor `errors` (`schema_drift`); calls slower than 3,000 ms; a 2xx reply of a REST call that lacks, or holds null for, a top-level field its OpenAPI operation requires (`schema_drift`, from the code map's `response_required`); a write that answered 2xx and that a later read does not show (`silent_write`, store migration 7). For the last one the lease keeps the flat scalar fields of every `{id, …}` object in a read reply or a write's payload (GraphQL `variables` included; a REST body with no id is the record its URL ends on), notes for a 2xx write only the fields whose sent value differs from the value read before, and flags the write when a later read shows every one of them unchanged. A save that changed nothing raises nothing, and nothing is flagged without a later read of the same record: an explorer reloads after a save. One reader parses each first-party JSON body once, up to 256 KB, measured after the read. A hit becomes a Signal, or evidence for a Bug when an obligation fails with it. A Signal marked ignored (`bug update --ignore`) is still counted when it recurs but is never a hit; a lease reads its pages' ignored Signals once, so an ignore made during a lease applies from the next one.

| Probe | Can write | What it does |
|---|---|---|
| `probe_nav_resilience` | No | Back, forward and reload in the middle of a flow. |
| `probe_network_fault` | No | Fails a first-party API call and checks the page handles it. |
| `probe_boundary_inputs` | Yes | Submits a cached form with values just outside each schema constraint of the page (the code map's constraints). |
| `probe_double_submit` | Yes | Submits a cached form twice in quick succession. |

Rules for a probe that can write:

1. It does not run until the deny list has been marked reviewed (D10).
2. It runs only where argus can undo it: the form must belong to a seed recipe with a teardown, or (for `probe_boundary_inputs` only) to a restore recipe. Elsewhere it is skipped and reported as not run. With `[seed] allowed_tenants` set, it runs only in a Run whose `--tenant` is one of them, and is skipped before any call otherwise (the Run's label). The session that sends the write is then checked too (`env_seed.WriteEnv.live`, 2026-12-11), on the lease that executes it. Its tenant is read off the payload of its bearer token when that is a JWT (read, never verified), else off one GET of `[auth] check_path` through that lease, from a field named `tenant`, `tenantId`, `tid`, `org`, `orgId`, `organization` or `organizationId` inside objects (never inside a list). A session tenant outside the list, a tenant field outside the list in the captured write, or a tenant that cannot be told refuses the write before any call; no page has to load first. `argus seed setup` goes through the same gate (deny list reviewed, tenant, Run) since 2026-12-11; before, it created records ungated.
3. Every record it creates is entered in `fixtures_ledger` and removed in last-in-first-out order at the end of the Run. Teardown touches ledger rows only.
4. Teardown removes each record through the Workspace session. A record it cannot remove after one retry is left `ORPHANED`; `seed teardown` and `run close --abort` list it with the call that would remove it, for the person to make.
5. A create that may have landed without argus learning its id (no response, a 2xx without one, or a double click still in flight after 10 s) is logged as a `fixture.orphaned` event, and the probe reports not run.

6. A restore recipe (`[[seed.restores]]`) names a designated record that cannot be created (`target_id`), a read that returns it, where its baseline sits in the answer, and a restore call whose body, a JSON object, writes each field back as its own `{baseline.<path>}` (keeping its JSON type; a whole-object `{baseline}` is refused, since a probe must know which fields the restore undoes; only `{id}` may appear in a URL). A seed recipe that covers the same call wins. The probe reads the baseline and enters the restore call in `fixtures_ledger` as `LIVE` before its first change, runs only when every field the call sends is one the restore body writes back (or its bound id and scope, one id only), aims only where the record's id sat in a bound position, and writes the baseline back in a `finally` (one retry; up to 30 s, finished even when the probe is cancelled) before marking the row `TORN_DOWN`. A restore that fails stays `ORPHANED` with a `fixture.orphaned` event; one that never ran stays `LIVE` for `seed teardown` and `run close --abort`. One probe at a time holds a designated record in a daemon, and no baseline is read while any Run has a `LIVE` restore row for that record, nor while one is `ORPHANED`, so a crashed Run's or a failed restore's change is never taken for a baseline. A `404` or `410` counts as success only when deleting a temporary record. For a restore, retry once and mark the Fixture `ORPHANED` if that fails.
   After manual repair, `argus seed verify-restore <run> <fixture-id>` reads the designated record through the matching recipe and session. Only an exact match with the saved restore values releases the orphaned record. The command never sends the restore call.
7. `probe_double_submit` gives the second click 1.5 s: a control that is disabled or gone after the first click is a pass (`second click blocked`), as is one too slow to render in time.
   Only writing macros with a click qualify. Each kind and record ID counts once per probe.
8. `probe_boundary_inputs` uses the latest matching request on the active page. A restore must cover each changed field at its exact JSON path. Ambiguous names are refused. Generated strings are capped at 65,536 characters. The probe reads `min`, `max` (integers and decimals), `min_length`, `max_length`, `enum`, `regex`, `required` (`""`, and `null` unless the field is `nullable`) and `type` (`email`, `uuid`, `date`, `date-time`, `uri`, `url`, `credit_card`) constraints, never changes the record's id, its kind's id key or the call's scope variables.
9. A `CLOSED` Run that still has `LIVE` fixtures gets `argus seed teardown <run>` as its next step.

Seed and restore recipes (the operation that creates a record, where its id is in the response, the operation that removes it; or the read and restore of a designated record) are app-specific and live in untracked configuration.

## 9. Code map

### 9.1 Sync (`map sync`)

- Each file belongs to the deepest selected source folder. Setup and status show the file key to use. Identical roots are refused. Changing nested roots refreshes the affected parent.
- Per repo in `source_repos`: list the files changed since the stored `head_sha`, committed or not (`git diff --no-renames -z --name-only`), the untracked ones (`git ls-files -z --others --exclude-standard`), the paths that were dirty or untracked at the previous sync (kept in `meta` as `dirty:<repo>`, which catches a reverted edit and a deleted untracked file) and indexed paths now missing on disk. Hash each with BLAKE3 and re-parse only those whose hash differs from `indexed_files`. A deleted file's nodes and edges go by cascade.
- Without a stored `head_sha`, or on a full sync, every file `git ls-files -z --cached --others --exclude-standard` lists is checked; outside git the tree is walked. Both modes pick files by the same rules: the indexed extensions, no dependency or build output folder (`node_modules`, `bin`, `obj`, `dist`, `build`, …) at any depth, nothing git ignores, and a symlink only when it resolves to a regular file inside the repo.
- `map sync --full` parses every file again, whatever its hash. So does any sync after a change of what the rules read a repo with: its role, `[codemap.names]`, or the extractors' rules version (`RULES_VERSION` in `codemap/sync.py`, raised whenever an extractor reads the same source differently), hashed per repo into `meta` as `rules:<repo>`.
- `map sync` takes the full repo list: the rows of a repo no longer in `source_repos` are dropped.
- Parsing runs in a process pool. Edges that cross files are resolved after all changed files are parsed, in one transaction.
- Imports are resolved then, not at parse time: each file stores its import specs and re-exports in `indexed_files.module`, and every spec is resolved against the files indexed at that moment. A target that appears, moves (`Badge.tsx` to `Badge/index.tsx`) or goes away therefore needs no re-parse of its importers. A hash of each repo's resolved tsconfig is kept in `meta` as `tsctx:<repo>`; when it changes, every import is resolved again. A file the map does not index can still be an import target (JSON, an asset, git-ignored codegen output), so every sync also tries again, against the disk, the imports left `missing_file` or `unknown_alias`; when one now finds its file, every import is resolved again. Generated code that appears after the last sync is therefore linked by a plain `map sync`, without `--full`.
- Zero LLM tokens. Budget: 50 ms in-process when nothing changed.
- 30-day churn per page comes from `git log --since` in the same pass.
- **What the tests repo knows** (`codemap/pwtest.py` `harvest` and `seed`, 2026-12-11). Each TypeScript file of a `tests` repo also gives, in `indexed_files.module` as `pw_seed`: the routes its `goto` calls open, those paths with the file's string constants filled in, and the anchors of its locators. Each sync then seeds the store from them. A concrete path becomes a route value with source `spec`. The locators of a file that opens exactly one page become `locator_cache` rows of that page with `confirmed_ms` NULL, each behind the frame chain its receiver was built from (`this.frame = page.frameLocator('#m')`, `const frame = …`). One anchor per row: `getByTestId`, `getByRole` with a name, `getByText` (as `text=…`), or `locator(css)`. Left out: a locator narrowed further (`.nth`, `.filter`), one with a variable part, `getByLabel`, and `getByRole` without a name. A seeded row never replaces a row argus confirmed, is not listed by `/argus:explain`, and does not count as navigation for the STANDARD budget until argus confirms it. Navigation macros are not built from specs: a click sequence names no target page unless the spec asserts a URL, and the twin's specs do not.

### 9.2 Rule catalog

Rules in git match public framework shapes only. Where a rule needs an identifier that is specific to the app (the accessor a capability flag is read through, the name of a permission wrapper), the rule takes it as a parameter from `[codemap.names]` in untracked configuration (ADR 0004).

Parser: ast-grep for TypeScript, TSX and C# (all three are built-in languages, inspected). GraphQL has no ast-grep grammar (inspected), so `.graphql` documents and SDL are read by a standard-library tokenizer (D11).

| Rule | Language | Matches | Produces |
|---|---|---|---|
| **Dimension 1: routes, components, prop variants** | | | |
| `route-jsx` | TSX | `<Route path=… element={<C …/>}>`, nested | `route` node; `renders` edge to the component |
| `route-object` | TS, TSX | Any object literal with a `path` and an `element` or `Component` (the arrays given to `useRoutes` or a router factory); nested `children` join their parent's path and render inside it (`route-nesting`) | Same |
| `route-lazy` | TS, TSX | `lazy(() => import('…'))` bound to a name used as a route element | `imports` edge through the lazy boundary |
| `route-nesting` | TS, TSX | A route nested in a layout route, or matched by a splat route (`/x/*`) | `renders` edge from the child route to the parent or splat route, so a layout change reaches every page inside it. A child path that starts with `/` already holds its parents' and is not joined to them again. Splat routes are containers, not pages: the routes declared beside the component a splat route renders (its folder, its own file aside) are a module app's, and their page is the URL the shell serves them on (the mount joined to the route, unless the route already starts with the mount). A splat route whose module declares no route there (one built at run time, loaded from a package or a remote bundle, or framed from a URL) is planned as its mount, the owning shell page; the pre-pass's not-found check (6.2) catches what source cannot show. |
| `component-def` | JS, JSX, TSX and styled components in TS | Anonymous default functions returning JSX use the name `default`. React Component and PureComponent classes with JSX render methods are included. An exported function or constant that returns JSX, including one wrapped by `observer(…)`, `memo(…)` or `forwardRef(…)`; `export { Page as default }` makes it the default export, and so does a default export of higher-order calls around it, however nested (`observer(withRouter(Page))`, `hoc(Page, opts)`, `connect(m)(Page)`, `memo(function Page() {…})`). A constant built by `styled` (`styled('div')(…)`, `styled(Base)(…)`, `` styled.div`…` ``, `` styled.div.attrs(…)`…` ``) is a component too, and renders the component it styles | `component` node |
| `component-use` | TSX | A JSX element whose tag resolves to a component | `renders` edge; `variant` is the sorted prop names plus any literal values |
| `import` | TS, TSX | Static imports, re-exports (`export { X } from`, `export { X as Y } from`, `export * from`, and an imported name exported again: `import X from './X'; export { X }` or `export default X`) and literal dynamic imports, resolved at resolve time through `tsconfig` `paths` and `baseUrl` (to the file, `.tsx`, `.ts`, `.jsx`, `.js`, a folder's `index` of those four, or `.json`; a bundler query such as `?raw` is dropped first), following relative `extends` up to 5 levels with the child's options winning and each `baseUrl` taken relative to the file that sets it. A name a file does not declare is followed through its re-exports, at most 5 hops (a barrel `index.ts`) | `imports` edge; an unresolvable target becomes an `unresolved_edges` row |
| **Dimension 2: state, API and backend coupling** | | | |
| `store-mobx` | TS | A class whose constructor calls `makeAutoObservable` or `makeObservable` | `store` node; `calls_operation` edges to the `api_client` nodes of the REST calls in its methods, constructor and arrow properties |
| `store-read` | TSX | A member read on a store instance obtained from a hook or context | `reads_store` edge |
| `gql-document` | GraphQL | `query`, `mutation` and `subscription` definitions in `.graphql` files and in `gql` template literals (a constant, or the default export); a `${…}` interpolation (a fragment) is skipped, and so are the arguments of a directive on an enum value | `operation` node |
| `gql-hook` | TS, TSX | `useQuery`, `useMutation`, `useLazyQuery`, `useSubscription`, `useSuspenseQuery` with a document argument, or with an object whose `query`, `mutation`, `subscription` or `document` key holds it (`useQuery({ query: ItemsDocument })`); hooks named `use<Name>Query`, `…Mutation`, `…Subscription` | `calls_operation` edge. A document is a `gql` constant, a default-exported one included, or a codegen document `<Name>Document` that no `gql` constant in the map defines, which stands for operation `<Name>`. A `use<Name>Query` hook defined in the map that passes a document to one of the five hooks (a wrapper) links its callers to that document's operation; any other such hook links to the operation `<Name>` only if the map holds one, and is dropped otherwise, so a hook that is no GraphQL hook (`useMediaQuery`) leaves no edge and no unresolved row. The generated client itself is not read, because it is not checked in. A document that is not an identifier (`useLazyQuery(Docs.ITEM)`) is a miss and names no operation. |
| `rest-call` | TS, TSX | `fetch(…)` and HTTP-client method calls with a literal or template path, in functions, components and class bodies. A `fetch` (also `x.fetch`) whose URL or options is a name takes what that name was first given in the same function: a generated client's `let url_ = this.baseUrl + "/api/items/{id}"` and `let options_ = { method: "PUT" }` | `api_client` node; `calls_operation` edge |
| `cs-resolver` | C# | Public methods of GraphQL resolver classes, both attribute-marked and code-first | `handler` node; `served_by` edge from the operation of the same name |
| `cs-controller` | C# | Methods carrying `[HttpGet]`, `[HttpPost]`, `[HttpPut]`, `[HttpDelete]`, `[HttpPatch]`, with the class `[Route]` prefix applied (`[controller]` and `[action]` filled in); a method-level `[Route("…")]` supplies the template when the verb attribute has none, and `[HttpGet("")]` adds nothing | `handler` node; `served_by` edge from a matching REST path |
| `cs-rest-client` | C# | Methods of a class named `…Client` (partial classes included, in any file, `.g.cs` too) that send an HTTP request with a literal or interpolated path: `GetAsync`, `PostAsync`, `PutAsync`, `DeleteAsync`, `PatchAsync` and their `…AsJsonAsync`, `…FromJsonAsync`, `GetString/Stream/ByteArrayAsync` forms, also as the class's own helper called with a literal path; and an `HttpRequestMessage` the method creates, as NSwag-generated clients do, its verb from `HttpMethod("GET")` (any case) or `HttpMethod.Get` and its path from `new HttpRequestMessage(verb, "…")` or from what the method puts in a `StringBuilder` (`urlBuilder_`: its constructor literal and each `Append` or `AppendFormat`, chained on one line or several; literals as written, the base URL dropped, any other piece a parameter, the query cut). A path segment with a parameter inside it (`v{version:apiVersion}`) keys as `v:p`, and a client's `/v1/…` also matches it. Each method is named without `Async`, so a delegating overload and the one taking a `CancellationToken` share one node, and `Client.GetItem` matches `GetItemAsync`. A caller's field, constructor or primary-constructor parameter, or injected method parameter (`[Service] IItemsClient items`) typed by the client or its interface (`ILendingClient` matches `LendingClient`; namespace and `?` dropped) is followed, and several methods or functions may share one path. Controllers call clients the same way. Not read: a client class not named `…Client`, a verb other than these five, a path held in a variable or field (a miss), and callers outside resolver and controller classes | `api_client` node; `invokes` edge from the caller to it and `served_by` from it to the matching controller handler, across repos |
| `cs-mediator` | C# | `Send(new XCommand(…))` and `Send(new XQuery(…))`, and a nested type: `Send(new CreateLoan.Command(…))`. Also `Send(x)` for an `x` the same method takes as a parameter of type `X` or builds with `x = new X(…)` | `invokes` edge to the handler class for `X`. In a vertical slice (`static class CreateLoan { record Command; class Validator; class Handler }`) the nested types are named by their slice (`CreateLoan.Handler`, `CreateLoan.Command`), so each handler matches its own command and validator. An unmatched `Send(` counts as a miss only on a `…mediator` receiver or in a file that names MediatR, `IMediator` or `ISender` |
| **Dimension 3: dark features** | | | |
| `query-param` | TS, TSX | `useSearchParams` reads, `URLSearchParams.get('…')` | `query_param` node |
| `flag-read` | TS, TSX | A boolean member read through a configured accessor | `flag` node; `guards` edge to the enclosing component |
| `guard` | TS, TSX, C# | A configured permission wrapper component or hook; C# `[Authorize]` attributes | `guard` node; `guards` edge |
| `storage-key` | TS, TSX | `localStorage` and `sessionStorage` `getItem` and `setItem` with a literal key | `storage_key` node |
| `overlay` | TSX | Dialog, drawer, menu, popover and window components of Material UI and KendoReact whose `open` prop is an expression | `overlay` node on the enclosing component |
| **Dimension 4: validation and guard branches** | | | |
| `cs-fluent` | C# | DataAnnotations on a property or a record's positional parameter (`[Required]`, `[StringLength]` with `MinimumLength`, `[MaxLength]`, `[MinLength]`, `[Range]`, `[RegularExpression]`, `[EmailAddress]`, `[Url]`): constraints of a `validator` node named like the type, which a handler taking that type is linked to; an attribute whose arguments do not fit (`[Range(typeof(decimal), …)]`) is a miss. And `RuleFor(x => x.Field)` and `RuleForEach` chains, nested members (`x => x.A.B`) included: `NotEmpty`, `NotNull`, `Length`, `MinimumLength`, `MaximumLength`, `InclusiveBetween`, `GreaterThan`, `LessThan`, `Matches`, `IsInEnum`, `EmailAddress`, `CreditCard`, and `SetValidator(new X())` (a `validates` ref to `X`). Messages, conditions and cascade modifiers (`WithMessage`, `When`, `Unless`, `Cascade`, …) are neither matches nor misses | `validator` node; `schema_constraints` rows; `validates` edge to the command it is generic over |
| `gql-input` | GraphQL | Input types in SDL: non-null fields and enum values | `schema_constraints` rows on the operation |
| `ts-type` | TS | Literal-union and enum types of operation variables; optional members | `schema_constraints` rows |
| `guard-branch` | TS, C# | `if (…) throw …` inside a handler, validator or submit function | `schema_constraints` row of rule `guard_branch` with the condition text |
| **E2E tests** | | | |
| `pw-test` | TS | In the `.spec.ts` and `.test.ts` files of a repo whose role is `tests`: Playwright `test.describe(…)` suites and `test(…)` or `it(…)` tests (also `.only`, `.skip`, `.fixme`, `.fail`, `.slow`) whose last argument is a function. Each keeps what its code, its suites' hooks and the file's top level name: routes (string literals from `/`), test ids (`getByTestId('…')`, `[data-testid="…"]`) and GraphQL operations (compared with or assigned to `operationName`, `query X` or `mutation X` text, or the name of a known operation) | `e2e_test` node named by the title path (`suite › test`), with `routes`, `test_ids` and `operations` in its attrs; `covers` edges to the route node of the most specific pattern each path fits and to the named operation nodes. Other `.ts` files of the repo (page objects) are read as TypeScript, and the routes, test ids and operations their literals name also count for each test of a spec that imports them, up to 3 imports away (per spec file, not per test). `codemap.pwtest.e2e_tests_for` lists the tests linked to pages, operations or test ids |
| **Inactive unless detected** | | | |
| `schema-openapi` | JSON | OpenAPI 3 or Swagger 2 documents named `*openapi*.json` or `*swagger*.json` (never a lock file): each schema, and each operation of `paths`. An operation keeps, as its `response_required` attr, the top-level fields every 2xx reply must carry (required and not nullable) | `validator` node `openapi:<Schema>` with `schema_constraints` rows; a `handler` node per operation, which a `rest:` ref falls back to when no controller serves the path |
| `schema-zod` | TS | In a file that imports `z` from `zod`: each `field: z.<type>()…` member of an object (a `z.object({…})` or a plain record of rules), read like the back end's rules: `min`/`max` (`min_length`/`max_length` on a string), `nonempty`, a regex literal, `email`/`url` as `type`, `enum`, `optional`/`nullable`. Rules version 6 follows local regex constants and static imports of patterns and schemas through named exports and re-exports. It skips computed keys, dynamic patterns and ambiguous imports | `schema_constraints` rows on components that reference the schema. They feed the code hint (6.4), `explain` (after the API's rules) and the dossier's `front end and back end disagree` note (a field whose same rule has different values in TS files and in the other files the page reaches); write probes use the API's rules only (`MapFacts.constraints`) |
| `store-zustand`, `store-redux` | TS | Specified in the roadmap; not in the target stack | Built only if `admin clean-diag` reports the package |

Edges point from the dependent node to what it depends on; impact walks them backwards and a page's dependencies forwards. An unresolvable import (static or dynamic) in a file that declares no node has nowhere to record its unresolved edge and is not counted.

`admin clean-diag` reports, per rule, the integer number of matches (facts the rule recorded) and of misses (its trigger was seen but a part it needs was not static, such as a computed path, key or name; defined per rule in `codemap/sync.py`). `map sync` keeps them per repo in `meta` (`rule_counts:<repo>`). Those counts are how rules are tuned from the build PC without reading work source.

### 9.3 Impact (`map impact`)

1. **Seeds.** The files changed by the commits whose message names the ticket key as a whole word, across all repos; with `--dirty`, uncommitted files too. For EXPLORE, the target page's own nodes.
2. **Reach.** One `WITH RECURSIVE` query walks edges backwards from the seed nodes to `route` nodes, recording depth. Budget: 5 ms in-process.
3. **Inverse route frequency.** `irf(n) = ln(1 + R / r(n))`, with `R` the number of routes and `r(n)` the number that reach node `n`. A primitive used everywhere scores near zero.
4. **Score.** For each reached route: the maximum over seeds of `irf(seed) × 0.7^depth`, multiplied by `1 + risk` of its page.
5. **Covering set.** When a seed reaches more than 8 routes, its routes are grouped by the prop-variant signature of the last `renders` edge on the path, and the highest-risk route of each group is kept, at most 3. A change to a shared button yields 2 or 3 pages, not all of them.
6. **Backend.** A seed in a backend repo walks `validates`, `invokes` and `served_by` backwards to operations, then to the frontend. The handler's repo gives the service name used for log queries.
7. **Code search.** `plan hydrate` also matches the ticket's summary and criteria against code node names: `code_fts_stem` (stemmed terms) and `code_fts_tri` (words of 4 letters or more, so a fragment finds a longer name), each ranked by BM25 and fused by reciprocal rank (k = 60). Each of the best nodes reaches pages as above; a page scores the sum, over those nodes, of its score times the node's fused score. When the commits reach no page, the best 10 pages are the impact; otherwise up to 3 more pages are added after the commits' pages, scaled to score no higher than the weakest of them. Every word is quoted, so no ticket text is read as FTS5 syntax.

`risk = 0.5 × bug_ewma + 0.3 × churn + 0.2 × heal_ewma`, each term scaled to 0–1 across pages. The two moving averages use a weight of 0.3 for the newest Run. Closing a Run updates distinct bug counts and the fraction of locator matches that needed repair on its pages. A map refresh updates churn without replacing those averages.

### 9.4 The mapper

`codemap/sync.py` owns the queue of unresolved edges, the status report and the saved Mapper pairs. It checks missing imports again when generated files appear, even if no indexed file changed.

Before a row reaches the mapper, `sync.resolve_all` tries two more places for a typed client's hard `served_by rest:` ref that no action has (2026-12-11): the OpenAPI operation whose `operationId` is the client method's name, then the one action with the same method and the same path but for one leading segment either side lacks (a gateway's `/device/api/units` for a service's `/api/units`). Two such actions resolve nothing.

Mapper pairs use the exact declaration, an exported alias or `default` for a default component. Sync and the Mapper follow re-exports up to five hops. An empty name selects local nodes. A barrel can use the symbol from a component reference. Otherwise supply a name for a barrel with no local nodes. Each refusal prints the row id and a reason in input order. A file outside the index (such as SVG) differs from an indexed file with no nodes (such as a plain context or hook). A missing name never falls back to the whole file.

Only confirmed external services and test clients on `served_by` rows qualify for `map sync --status --mark-unresolvable <id> --reason external_service` or the reason `test_client`. The Mapper may make this decision from source. List exclusions with `--status --unresolvable [--after <id>]` and undo with `--status --reopen <id>`. Exclusions stay in local metadata outside both counts. They survive a rebuild only when the same source declaration, file hash and unresolved target remain. Rebuilds issue fresh ids, so refresh status before acting on old batches.

The unresolved share is `unresolved_edges` over all edges, resolved and unresolved. At most 5% is healthy. Above 5% the rule catalog is likely wrong for this codebase, and the lasting fix is a rule, found through `clean-diag`, not an LLM. `map sync` and `map sync --status` print the count, the share against that healthy 5%, and a table of unresolved edges by repo and edge kind (the 10 largest pairs first, with how many pairs there are in all).

`argus-mapper` is called when `unresolved_edges` is not empty, whatever the share (coordinator decision, 2026-12-10, after a first full sync left about a quarter unresolved). Each call gets one capped batch: `map sync --status` lists at most 100 rows, the highest-value kinds first, those that tie a page to the backend (`calls_operation`, `served_by`, `invokes`), then `renders`, then `imports`, then the rest, oldest first within a kind. The batch prints whole: each row's target text is cut to 120 characters (ending in `…`), the batch has its own cap of 8,000 tokens (`MAPPER_TOKENS`, sized for 100 rows of at most 320 bytes), and the header counts the rows printed (`mapper batch: 100 of 947 rows`); a row the cap would cut is left out, and the header says how many. Above 5% the human is also told that a rule is likely missing. The mapper receives the unresolved rows (file, line, what the source wrote) and returns pairs that `map sync --resolve` stores as edges. Each pair is also kept in `meta` (`resolved_pairs`, with the hash of the source node's file) and re-applied after every re-resolve; a pair whose source file changed or whose target node is gone is dropped, and its row goes back to the mapper. Never in `lean`.

`map sync --status [--kind <kind>] [--repo <repo>] [--after <id>]` (all optional, combinable, `--status` only) narrows the batch, so that kinds the mapper cannot answer do not hide the others behind the front of the queue. `--kind` matches `unresolved_edges.kind`, `--repo` the source node's `repo_id`, `--after` only rows with an id above it (a whole number of 0 or more, else a usage error). With none of them the order is the one above; with any of them rows are in id order, so `--after <last id printed>` pages without repeating or skipping a row. The header's total is the rows the filters match, `--after` included. With `--kind` or `--repo`, one line per (repo, kind) in the filter comes before the batch, with its reasons, most first, counted without `--after`: `web imports: 336 (missing_file 200, unknown_alias 130, dynamic_import 6)`. A kind or repo that matches nothing, or a page past the last row, is not an error: no batch, and `no unresolved rows match kind nope`. Every `--status` also asks git (`git check-ignore --stdin`, once per repo) which unresolved `missing_file` or `unknown_alias` imports name a file that would be git-ignored, and prints one line per repo that has any: `web imports: 300 imports of git-ignored files, generated code not generated yet: run the app's code generation, then argus map sync`. The mapper cannot answer those rows, and the stored reason does not change (no schema change); outside git the line is left out. The map skill runs further batches by rotating through the kinds and paging each with `--after`, up to 5 mapper runs.

### 9.5 Discovery (`admin setup --discover`, 2026-12-11)

Zero LLM tokens, no browser. One run reads the local source and writes `.argus/discovered.json` (untracked, argus-owned). It prints the file's unified diff, then the usual setup report. It refuses to run together with `--deny-reviewed` or `--grafana`: the human reads the diff first.

- **Merge.** Every command reads `config.toml` over `discovered.json` (`surface/context.py` `over`): a key set in `config.toml` wins, leaf key by leaf key, so a `[deny] routes` there keeps a discovered `deny.http`. The daemon's config cache is keyed on both files. A `discovered.json` that is no JSON object, or that makes the merged config invalid, is left out; `admin doctor` says so on its config row. `--discover` checks the merged config before it keeps the file, and puts the old file back when the check fails.
- **Repos**, when `[[source_repos]]` is empty (`codemap/discover.py` `repos`): each folder of the workspace that holds source, or failing that each git repo next to the workspace. The role is the one most files give: `.tsx` is frontend, `.cs` is backend, Playwright specs are tests; on a tie the earlier of those wins. `service_name` is not discovered.
- **`[codemap.names]`** (`names`). A guard component takes `children` and a string prop, returns something else early and its children (or `<Outlet/>`) last. A guard hook is the `use…` hook such a component hands that prop to, or one whose single string parameter is looked up with `.includes` or `.has`. A flag accessor is a variable bound to a `use…()` hook whose declared return type has three or more boolean members. The twin's three names are found this way (`tests/test_codemap_discover.py`).
- **`[deny]` candidates** (`deny`), from the synced map: a mutation or a non-GET call whose name or path holds purge, wipe, reset, billing, payment, charge, capture, refund or webhook; a `DELETE` of a whole collection; a `DELETE` of an account, tenant, organization or user; a mutation named delete, remove or drop of those or of `All…`. A plain `DELETE /x/:id` is not one. A changed deny list resets `deny.reviewed_ms`, as before.
- **Seed recipes** (`pwtest.harvest`, `discover.learn`). A tests-repo file that has a `request.post('/x', { data: {literal} })`, a matching `request.delete(`/x/${id}`)` and reads the id from the reply gives one complete recipe, with relative paths only. One whose teardown the deny list refuses is left out. They are kept in `seed.found`, apart from `[[seed.recipes]]`. A discovered recipe uses the Workspace session. A kind already present in `config.toml` wins.
- **When a discovered recipe may run.** `guard_policy.json` carries `deny.seed_digest`, a hash of `seed.found`. `core/policy.py` treats it like a deny entry: when it changes, `deny.reviewed_ms` goes back to 0, also on a plain `admin setup`. `WriteEnv.active_recipes` in `integrations/env_seed.py` includes `seed.found` only while `deny.reviewed_ms > 0` and the policy's digest equals the digest of the recipes loaded now. So a `discovered.json` changed with no new `admin setup --deny-reviewed` activates nothing. Restore recipes are never discovered: they change an existing record, so a human picks it.

## 10. Backend observability

Argus never speaks MCP. It synthesizes the exact arguments of each Grafana MCP call; the coordinator or the explorer makes the call; argus stores the result.

### 10.1 Setup

A Run needs no setup step for this: when no Loki source is stored, `run close --sweep <run>` names the `list_datasources` call, and `run close --sweep <run> --grafana @<file>` takes its reply. Only `loki` items count there, so two Tempo sources cannot hide one Loki source. One Loki source is stored and the sweep calls are printed; none or several records the sweep `UNVERIFIED` at once (`the backend sweep did not run ...`) and asks nobody. `[grafana] sweep = false` plans no `backend_sweep` obligation, and the report and the Jira comment say `No backend log check ran`.

`admin setup` prints the one call that lists datasources. The coordinator runs it and passes the reply to `admin setup --grafana`, which stores the Loki and Tempo datasource ids, their label keys and the label that carries the service name in `grafana_sources`. When the reply holds more than one source of a kind, it stores nothing and lists each candidate's name and uid; `--uid <uid>` or `--name <name>` (repeatable, one per kind) picks one. Its reply names each stored source (name and uid); the name is printed, not stored. A plain `admin setup` never touches `grafana_sources`: it prints the Grafana step as `next:` only while no source is stored, and otherwise names the stored uids.

### 10.2 Query plans (`core/observability.py`, pure functions)

| Plan | When | Query | Bounds |
|---|---|---|---|
| Logs for one error | A monitor recorded an error with a trace id | LogQL: the service's stream selector, filtered by the trace id | Error time ± 15 s; limit 40 |
| Logs without a trace id | The response carried no trace id | LogQL: the service's stream selector (service from the code map), filtered by an error pattern | Error time ± 15 s; limit 40 |
| One trace | The explorer needs the span tree | Fetch the trace by id from Tempo | One trace |
| Pre-close sweep | Before the close Gate, every budget | LogQL: the stream selector of every service the Run touched, filtered by an error pattern and by the Run's trace ids and fixture ids | Only the time the ids were captured in: each id's first to last capture (`run_events.ts_ms`; a fixture's creation to its teardown), 5 minutes before and 1 minute after, never past now. Captures an hour apart or less share one call; an hour with no capture gets none. Each call covers at most 1 hour and at most 50 ids; limit 40. At most 4 calls: past that the calls covering the most ids are kept, in time order, and the ids left out are named in the printed calls, the recorded sweep (`left_out` and `swept`) and the report. A sweep with ids left out and no error line is `UNVERIFIED`, shown as `backend sweep PARTIAL: <swept> of <total> ids swept, <n> left out past the 4-call cap` on the close line and in the report; an error line still fails it. |

The Sweep module prepares the plan and consumes its replies. Validation and recording share one database transaction. Printing a Sweep stores its exact calls and ID in Run history. Repeat prints reuse them across restarts and clock changes. A change to the Build, log source, configuration, services or trace and fixture spans requires a new plan, as does a requeue or re-plan. Use the printed `--plan-id` with `--results`, even for an empty list. The Coordinator keeps replies in order. Invalid replies leave the plan available for retry. A successful submission consumes it once. Only `--results null` takes no ID.

The sweep is the `backend_sweep` coverage obligation: `VERIFIED` when every call returns no lines (extra or missing replies are refused, exit 2; a sweep with no call to make, no backend service or no trace or fixture id, reads no log and is `UNVERIFIED` with that reason), `FAILED` with a bug when one does: one bug per trace id the lines name, keyed by the first exception class and stack frame in its records (`BackendLogError` when no class shows), and the obligation names an own-change bug when the sweep found one. A JSON log record (one with `level`, `msg` or `message`) is a line, never unwrapped as a reply. `--results` takes one JSON list (inline or `@<path>`, 12.2) with one item per call, in the printed order: the call's reply as the tool returned it, as a JSON object or as the same JSON in a string (the Grafana tool's `{data: [entries]}`, where an empty or null `data` holds no lines; an MCP content item; Loki streams), or plain text, whose lines are the log lines. JSON of any other shape is refused (exit 2) and nothing is recorded: it is never taken for one log line. With no Loki datasource stored, `run close --sweep <run> --results null` records the sweep as not run: the obligation stays `OPEN`, the Run leaves `EXPLORING` (T10), and the close Gate's next step is to waive it. `bug attach-logs <bug> <body>` takes an MCP result (inline or `@<path>`), sanitizes it and stores it as evidence.

#### Backend applicability in VERIFY

With the sweep enabled, Argus checks Git changes associated with the ticket. Backend changes or changes to code connected to API clients, operations or handlers require a sweep. Automatic `N/A` requires complete current history, clean tracked sources and only regular frontend stylesheets (`.css`, `.scss`, `.sass`, `.less`). Unclear changes hold the plan Gate for a Run-specific Decision even without review. Reply `yes` to check logs or `no` for `N/A`. A general approval cannot answer this question.

The Run records the reason and who decided. A normal successful read keeps `N/A`. A backend error, application write, test fixture or change to the planned pages' mapped API dependencies reopens the sweep before the Run can pass. This also applies after a human answer. Closed Runs keep their evidence. EXPLORE and an explicitly disabled sweep retain their usual behavior.

### 10.3 Tool binding

The tool names and argument keys come from `[grafana.tools]` in configuration. The defaults are those of the official Grafana MCP server, which is the one installed (Gap Card 5 answered A). They match the tool listing of a session on the laptop (read 2026-12-10), where the server runs locally with writes disabled:

| Use | Tool | Arguments argus fills |
|---|---|---|
| List datasources | `list_datasources` | (none) |
| Loki query | `query_loki_logs` | `datasourceUid`, `logql`, `startRfc3339`, `endRfc3339`, `limit`, `direction` |
| Tempo trace | None: the installed server exposes no Tempo tool, although Grafana has a Tempo datasource per environment. Its instructions mention reaching Tempo through proxied tools with dynamic discovery (not tested). | trace id, datasource id |

From the same listing: `datasourceUid` and `logql` are required. `limit` defaults to 10, with a server-side maximum of 100. `direction` is `forward` or `backward` (the default). The start and end keys also accept relative times (`now-1h`), a time without an offset is read as UTC, and an omitted window is the last hour. The server also takes `queryType` (`range` or `instant`) and `stepSeconds`, which argus does not fill.

## 11. The guard

### 11.1 Wiring

| Event | Handler | Purpose |
|---|---|---|
| (all) | `hooks/gate.sh` | Exits at once, without starting Python, when no `.argus/` directory exists at or above the working directory, except that it denies a `PreToolUse` event naming an argus publish, `--mint`, `--approve-token`, `.argus/vault` or `.argus/approvals`: from outside a workspace the guard cannot read that workspace's policy. Measured: 0.9 ms. |
| `PreToolUse` | `hooks/guard.py` | The five fences. |
| `PostToolUse` | `hooks/guard.py` | Token unlink and sweep (fence 1); a Bash call that runs `argus` resets the lease's failure count (fence 5). |
| `PostToolUseFailure` | `hooks/guard.py` | A Bash call that runs `argus` adds one to the lease's failure count; no other tool's result moves it. |
| `PermissionDenied` | `hooks/guard.py` | Appends one line to a local denial log that `clean-diag` counts. |
| `SubagentStop` | `hooks/guard.py` | Runs `argus run record-page --release` for the stopped explorer's lease. |

`hooks/` uses the Python standard library only and imports nothing from `lib/argus/`. It reads one file, `.argus/guard_policy.json`, which `admin setup` generates from configuration. The network layer of the browser (8.4) reads the same file for the deny list and the host lists.

### 11.2 Fences

| # | Fence | `PreToolUse` behaviour |
|---|---|---|
| 1 | Jira writes | `bug publish --approve-token`: allow only with a valid token (section 7). `bug publish --preview` with neither `--mint` nor a token: no decision. Every other `bug publish`, `--mint` included and any whose flags or op a shell word (`$M`, `$'--mint'`, `$(...)`, `{a,b}`, a glob) may hide: always ask the human, deny in a subagent. `admin setup`, which rewrites `guard_policy.json`: ask, deny in a subagent; with a malformed policy it still asks, since it is the fix. Raw `acli`: only a command whose first words are `jira` and one of `acli_read_commands` runs (an option before them may take the next word as its value); an entry that ends in an option (`workitem create --generate-json`, which prints a template) matches only those exact words. A `$`, loop variable or other computed word cannot name a read, so each read is written out; every other `acli` command, and every Jira MCP tool outside `mcp_read_tools`: deny. An `acli` command asking for help passes: a `--help` or `-h` before any `--`, not right after another option (which may take it as its value), in a command with no `$`, backtick, glob or brace word that could hide one. This assumes what acli, a cobra program, does: either flag prints the command's help and runs nothing, and no acli command uses `-h` for anything else. Re-check it when acli changes. `acli --version`, `acli -V` and `acli version`, exactly those words, pass too (`-V` is assumed from cobra, not yet run on the laptop). Python (`-c`, stdin, a heredoc) whose code names argus: deny in a subagent, and in the coordinator when the command also names `publish`, `mint`, `approvals`, `setup` or `vault`; `python -m argus...` is the argus command, judged as one. Explorers and mappers: deny all three. |
| 2 | Staging only | A shell command that sends a mutating HTTP request to a host outside `staging_hosts`: deny. An httpie or xh method counts in any case (`http post host`). Each request of a `curl --next` (`-:`) command is judged on its own, and `curl -K` or `--config`, which reads the URL and method from a file, is denied (`staging.dynamic`). Python code (`python`, `ipython` or `pypy` with `-c`, or reading a heredoc or here-string as its program) that names `urllib`, `urllib3`, `http.client`, `requests` or `httpx` is denied (`staging.dynamic`) unless it holds an `http(s)://` URL and every such URL names a staging host and is written out up to its `/`, `?` or `#` (a host built with `+`, `{}` or an escape is no host); `urllib.parse` alone is no client, and a heredoc fed to a script or `-m` module is data. Not seen: code piped into Python or run by `uv run -`, a script file, and a connection opened with no URL when a staging URL is also in the code. |
| 3 | Grafana | A Grafana MCP tool outside `read_tools`: deny. A query with no limit, a limit above 50, or a range above 1 hour: deny, and say which bound was broken. |
| 4 | Secrets | The secrets are the vault, the approvals directory and the data folder that holds the keyfile (`secrets.deny_paths`), and `.argus/guard_policy.json`. The rest of `.argus/` (`argus.db`, views, cas, `config.toml`, `guard/`) is not secret. A call is denied when a path it reads reaches a secret: a tool's `file_path`, `path` or `notebook_path`, the Glob tool's pattern, a shell redirect target, or a word of a shell command, each resolved as one path (also a glob, `--opt=path` or `@path`; `$PWD` is the folder the word is resolved from). Only paths count. A word that just mentions a secret (a commit message, an `echo` string, a grep pattern) resolves elsewhere, and a heredoc or here-string body is text. Code is the exception. For a command that a shell or code reader runs (`python`, `node`, `perl`, `awk`, `sed`, `sqlite3`, `psql`, `xargs`, `tar`, `rsync`, `read`, a shell, `.`, `source` and the like), every path-like run of characters in its words, heredocs and here-strings counts, both as written and joined to any folder. A heredoc or here-string belongs to its own pipeline: only a shell or code reader in that pipeline reads it (`bash <<EOF`, `cat <<EOF | sh`, `bash -c 'sh' <<EOF`); a heredoc on a compound command (after `done`, `fi`, `}`, `esac` or `)`) may be read by any command in it. A shell elsewhere in the command (`cat >> report.md <<'EOF' … EOF` then `bash -c '…'`) leaves it text. A shell's heredoc or here-string, the `$(...)` in an unquoted heredoc, `sh -c`, `eval`, `$(...)` and backticks are parsed as commands, four levels deep, and a command nested deeper is denied (`guard.error`), whatever else it holds, rather than left unread; so is every heredoc of a command holding `((` or `$[`, whose `<<` may be a shift. A word whose folder comes from `$`, a backtick or `$(...)` may be any folder: it is denied when the names after that part spell at least a secret's last two components (`$WS/.argus/vault/k`). A relative path in a shell command is resolved from the working folder and from every folder a `cd` or `pushd` anywhere in the command may lead to, each from every earlier one, since a subshell may undo a `cd`; past 64 such folders the command is denied. The one exception: in a command that starts with `cd DIR` and has no other `cd` or `pushd`, the commands of its lead chain resolve from DIR alone, as they run only after that `cd` succeeded. The lead chain runs from the start to the first `;`, `||`, lone `&` or newline, and must be an `&&` chain with no parenthesis, `$` or backtick. A pipe `|` (not `|&`) and a `2>&1`-style redirect may appear after its first `&&`, since the pipe's subshells start in DIR; a pipe before it may run the `cd` in a subshell. Commands after the lead chain (`cd D && grep -r x . | head; echo done`) may run where the shell started when the `cd` failed, so they resolve from both folders, as do redirect targets and the path-like words of code. Unless the `cd` cannot fail: when DIR (no `$` or backtick before the first separator) is an existing folder the user may enter and the first separator after `cd DIR` is `&&`, `;` or a newline, every command resolves from DIR alone. A DIR of `~` or `~/...` gets the exception (the home folder); one starting with `-`, `~+`, `~-` or `~user` does not. A recursive reader may not walk a folder that holds a secret directory: `tar`, `zip`, `7z`, `rsync`, `find`, `rg`, `ag`, `fd` (`fdfind`), `tree`, the sources of `mv` and `ln` (their destination is judged as a plain path; with `-t` or `mv --exchange` every operand is a source), the Grep tool, `cp` with `-r`, `-R`, `-a`, `--recursive` or `--archive`, `scp -r`, and `grep`, `egrep` or `fgrep` with `-r`, `-R`, `--recursive`, `--dereference-recursive` or `-d`/`--directories recurse`. It is denied when a path operand is that folder or one above it. The first operand of the greps, `rg` and `ag` is their pattern, not a path, unless `-e`, `-f`, `--regexp` or `--file` gives the pattern; `find`'s operands are the words before its expression. A grep, `rg`, `ag`, `fd`, `find` or `tree` with no path operand walks the folder it runs in; one with operands walks only those, whether or not they exist. `rg`, `ag`, `fd`, `tree` and the Grep tool skip hidden entries, so for them the operand counts only when no dot-named folder lies between it and the secret directory, or when `--hidden`, `-.`, `-u` (`-uu`, `-uuu`), `--unrestricted` or `--no-ignore-hidden` (`fd -H`, `tree -a`) is given. `ls -R`, `du` and the Glob tool list names only and are left alone. The guard does not see a script that one command writes and a later one runs. Each denial adds one JSON line to `.argus/guard/denials.log`: `ts`, `event`, `tool`, `rule`, `cwd` and `preview`, which is the first 200 characters of the command (or of the tool's `file_path` or `path`), masked with `mask_patterns` and, whatever the policy says, for JWTs, URL credentials (`user:pass@`) and `-u`/`--user`/`--password` values, and the value of any name holding `token`, `api_key`, `password`, `pwd` or `secret` (`GITHUB_TOKEN=x`, `"password": "x"`); a pattern that fails to compile masks the whole preview. No other tool input is logged. The log moves to `denials.log.1` above 1 MiB. |
| 5 | Circuit breaker | A call under a lease whose failure count has reached the limit: deny, and tell the explorer to record the page as blocked. Only Bash calls that run `argus` move the count. Counters are files on tmpfs, created with exclusive open and replaced by rename. |

A guard error on a fenced call denies it. A guard error on any other call steps aside.

**An agent's commands (`agent.scope`).** Each agent has a list of the `argus` commands it runs; every other one is the Coordinator's and is denied. A command that is new to the thin client's table (12.2) is the Coordinator's until a list names it.

| Agent | Its commands |
|---|---|
| `argus-explorer` | every `browser` command, `probe`, `run record-page`, `run brief`, `bug search`, `bug show`, `bug attach-logs`, `nav stats`, `map dossier` |
| `argus-mapper` | `map dossier`, and `map sync` only with `--status` or `--resolve` |

`map sync` with `--status` or `--resolve` reads the map's state or resolves edges and returns: it indexes no repo and drops none, whatever else the call carries. The option counts only as a word of its own before any `--` (`--resolve=<pairs>` too), never as another option's value. A command is judged by its first words. When the agent's command is `argus` itself, a later word that reads `argus` is an argument (a field's text, a route). Each Bash call must start with literal `argus` and run only that command. Quote punctuation as data. The Guard rejects wrappers, computed commands, redirects and shell composition. Return sandbox errors to the Coordinator for human resolution.

The guard does not approve calls (D3). `admin setup` writes permission allow rules for `argus` commands and the read-only Grafana tools into the host's settings, so explorers do not stall on prompts, ask rules for `bug publish --mint` and `admin setup`, and `Read` deny rules (absolute `//` paths) for the vault, the approvals, the data folder and `guard_policy.json`, because Claude Code applies Read rules to Grep and Glob too, which the guard's path checks cannot see into. `--write-settings` writes through a symlinked local settings file, leaving the link in place. With `--sandbox` it also turns on Claude Code's Bash sandbox in that file (`sandbox.enabled`, needs `bubblewrap` and `socat`, else it refuses and names the install command): the four secret paths go into `sandbox.filesystem.denyRead` and `denyWrite` as plain absolute paths, since a `Read` rule does not bind a shell command, and `argus` goes into `excludedCommands` so it can reach its daemon; keys and entries already there are kept. When the workspace is inside a git work tree that does not ignore `.argus/` yet, `admin setup` appends `.argus/` to the repository's own exclude file (`git rev-parse --git-path info/exclude`, shared by its worktrees), never to `.gitignore`; once is enough, and a second run adds nothing. `--write-settings` without `--sandbox` adds the `excludedCommands` entries alone, leaving the sandbox as it is. The first argus call the sandbox blocks, and `admin doctor`, name that one command for the human to type once (`! argus admin setup --write-settings`); no call is retried outside the sandbox, since every body goes as `@<path>` or inline (12.2).

`admin doctor` self-tests this fence. It runs `hooks/guard.py` (under `CLAUDE_PLUGIN_ROOT`, else this checkout; neither: a WARN and no self-test) with `python3 -I -S`, as `gate.sh` does, on a synthetic `PreToolUse` event from an `argus-explorer` (`agent_id` set) running `argus run plan --answer 999999 probe`, and expects a deny under `agent.scope`. `ARGUS_WS` and `XDG_RUNTIME_DIR` point at a temp folder holding a copy of `guard_policy.json`, so the denial's line goes to the temp folder's `denials.log`, never the workspace's, and doctor still changes nothing. Its `sandbox` row prints the kernel's Landlock ABI and PASSes when `bwrap` and `socat` are on PATH (WARN otherwise); it does not read the settings file, so it says the sandbox can run, not that it is on. Its `policy` row names the sections of `guard_policy.json` that differ from `config.toml`, never their values. Doctor also WARNs when git does not ignore `.argus/` (`git check-ignore -q .argus/`), and its second line is the argus version. Its `plugin copy` row compares the checkout's `hooks/guard.py` with the newest copy Claude Code cached under `~/.claude/plugins/cache/*/argus/*/hooks/guard.py` (read only): the same bytes PASS, other bytes WARN with `claude plugin marketplace update argus && claude plugin update argus@argus, then /reload-plugins`, and no cached copy PASSes (a marketplace added from a local folder loads the checkout in place). `.claude-plugin/plugin.json` and the marketplace entry carry no `version`: Claude Code keeps a GitHub-marketplace install on a pinned version's cached copy however many commits follow, and without one it tracks the commits.

Output scrubbing happens where output is produced, in `core/sanitize.py`. A masked value never starts past its label's line, so masking fenced evidence again leaves the fence whole. A PostToolUse hook can now replace a tool's output (`updatedToolOutput`, section 16), but argus does not rely on it: scrubbing at the source also covers the files argus writes and any run without the plugin's hooks, and keeps the guard a decision only.

### 11.3 `guard_policy.json`

All values below are fictional.

```json
{
  "version": 1,
  "staging_hosts": ["app.staging.example.com", "api.staging.example.com"],
  "auth_hosts": ["login.example.com"],
  "deny": {
    "reviewed_ms": 0,
    "seed_digest": "",
    "routes": ["/settings/danger/*"],
    "graphql_operations": ["PurgeAllRecords"],
    "http": [{"method": "POST", "path": "/api/commands/*"}]
  },
  "jira": {
    "acli_read_commands": ["workitem view", "workitem search", "workitem list-watchers", "workitem comment list", "workitem link list", "workitem attachment list", "project list", "project view", "auth status", "workitem create --generate-json"],
    "mcp_tool_patterns": ["mcp__*jira*", "mcp__*atlassian*"],
    "mcp_read_tools": []
  },
  "grafana": {
    "mcp_tool_patterns": ["mcp__*grafana*"],
    "read_tools": ["list_datasources", "query_loki_logs"],
    "bounded_tools": ["query_loki_logs"],
    "limit_key": "limit",
    "max_limit": 50,
    "range_keys": ["startRfc3339", "endRfc3339"],
    "max_range_s": 3600
  },
  "secrets": {
    "deny_paths": [".argus/vault/", ".argus/approvals/", "~/.local/share/argus/"],
    "mask_patterns": ["(?i)(authorization|cookie|set-cookie|x-api-key)[\"']?\\s*[:=]\\s*[\"']?[^'\"\\n]*", "(?i)bearer\\s+[a-z0-9._~+/=-]+"]
  },
  "approvals": {"dir": ".argus/approvals", "ttl_s": 300},
  "breaker": {"max_consecutive_failures": 5}
}
```

- `deny.reviewed_ms` is 0 until the human runs `admin setup --deny-reviewed`. While it is 0, probes that can write do not run (D10).
- `deny.seed_digest` names the discovered seed recipes the review was made with (section 9.5); empty when there are none. The guard does not read it.
- `jira.acli_read_commands` are leaf read commands of `acli jira`, taken from `acli jira <group> --help`: no word after one is a subcommand. A policy written before this key existed gets the guard's built-in list.
- `routes` match route patterns with `*`. `graphql_operations` match operation names exactly. `http` entries match a method and a path with `*`.
- The file is untracked. The deny entries are app-specific and never reach git.

## 12. Surface

### 12.1 `argusd`

- An `asyncio` Unix-socket server at `$XDG_RUNTIME_DIR/argus/argusd-<workspace hash>.sock`, or `/tmp/argus-<uid>/` when that variable is unset. The directory is `0700`. Never on a Windows-mounted filesystem.
- Each connection's peer uid is checked with `SO_PEERCRED` and must equal the daemon's.
- Frames: a 4-byte big-endian length, then one JSON object (D6). Request: `{v, op, argv, cwd, stdin}`: `cwd` is the client's working folder, which relative path arguments (`ci triage <file>` and its `--tests-root`) are read from, never the daemon's; `stdin` is the op's body as Base64 text, or null when the op reads none. Reply: `{ok, out, err, exit}`.
- Bodies: where an op takes `-` (the value of `--results`, `--resolve`, `--paste` or `--grafana`; the body word of `browser batch` and `bug attach-logs`), the client also takes `@<path>`, a file it reads, or the body inline; either is sent as `stdin` with the word turned into `-`, so no call needs a pipe or heredoc (Claude Code's Bash sandbox runs a piped call sandboxed even when `argus` is excluded). The client resolves the path (symlinks too) and refuses any file under the workspace's `.argus/` or argus's data folder, and anything but a regular file of at most 8 MiB; its error names the path as typed, never the content. The guard's secret-path check reads `@path` words as paths too. One body per call. `-` still reads standard input. A flag's value may follow `=` (`--paste=@<path>`): it is read as the two-word form.
- `v` is the code version: a hash of the installed runtime ID (or the commit ID in a checkout) and metadata for `schema.sql`. The client reads the runtime marker or metadata under `.git`, with no subprocess. When it differs from the daemon's, the daemon finishes the requests in flight and exits; the client starts a new one, which applies any forward migration before serving. This is how a `git pull` takes effect.
- The daemon holds the browser. It exits after 15 minutes idle, but not while the account's profile is kept warm (8.1, `auth.keep_warm_hours`). A `browser` or `probe` command that runs past 120 seconds is cancelled and counts as a failure toward the lease's circuit breaker. When the daemon stops it closes the explorers' browser sessions first, which ends any command still running on them, then finishes the other requests in flight.
- Its stdout and stderr go to `.argus/daemon.log`, which the client moves to `daemon.log.1` before starting a daemon once it is over 1 MiB. A failed browser chore is logged masked (`core/sanitize.py`).

### 12.2 `argus`

- `surface/cli.py` is the thin client: it imports `socket`, `struct`, `json`, `os` and `sys` and nothing from the rest of argus.
- An operation is named by its own words: `argus bug publish` is two. One word that holds both (`argus "bug publish"`) names no operation: exit 2, and nothing runs. The guard (11.2) reads a command by its words, so it counts on this.
- `--no-daemon`, or a daemon that cannot start: the client looks the operation up in a table of `"module:function"` strings and loads the handler with `importlib.import_module`. This is the only place that call is allowed; `tests/test_architecture_dag.py` treats it as an import everywhere else. Browser commands are refused on this path.
- One row of the client's table holds everything the client and the daemon must know of an operation beside its handler, as flags: it needs the daemon's browser (`DAEMON_ONLY`), it takes a body on standard input (`READS_STDIN`), that body is a word of its own and not an option's value (`BODY_WORD`), its output gets no `cli_output` row in `token_ledger` (`UNBOOKED`), the daemon runs another form of it (`DAEMON_FORM`). Each operation keeps its one-line usage and summary in `USAGE` and any detailed example in `EXAMPLES`.
- `argus --version` prints the package version (the checkout's `pyproject.toml`) and the checkout's commit, both read as files, as the daemon handshake reads the commit. `argus help` (or `--help`, `-h`) lists every operation with one line from the `USAGE` table next to `OPS`; `argus <op> --help` (or `-h`, before any `--`) prints that operation's usage line and exits 0. All three are answered by the client itself: no workspace, store, daemon or handler module is needed.
- All output is plain text sized for a model to read, scrubbed and wrapped as in 8.3.

### 12.3 Operations

| Family | Commands |
|---|---|
| Environment | `env check`, `seed setup`, `seed teardown`, `seed verify-restore` |
| Runs | `plan hydrate`, `run start`, `run plan`, `run prepass`, `run claim-page`, `run brief`, `run record-page`, `run close`, `run status`, `run report`, `run compile-spec`, `inbox` |
| Browser (new) | `browser goto`, `browser snapshot`, `browser click`, `browser fill`, `browser select`, `browser press`, `browser wait`, `browser eval`, `browser screenshot`, `browser batch`, `probe` |
| Code map | `map sync`, `map impact`, `map dossier`, `map explain` |
| Bugs and Jira | `bug reconcile`, `bug search`, `bug show`, `bug attach-logs`, `bug reverify`, `bug update`, `bug publish` |
| CI and navigation | `ci triage`, `nav stats` |
| Sign-in | `auth login`, `auth status` |
| Admin | `feedback analyze`, `admin setup`, `admin clean-diag`, `admin quota`, `admin gc`, `admin doctor`, `admin daemon-stop` |

`env check` uses the Workspace session on the daemon. Its row carries `DAEMON_FORM`, so the daemon runs `argus.surface.browser`'s function of the same name instead of the `OPS` one. On the `--no-daemon` path it has no session and uses plain HTTP(S) with no cookies: any redirect there is reported as not checked (a warning), not as a failure. Both print `env: build <id or unknown>, healthy|unhealthy`, then a `warning:` line and the failure, when there are any, and exit 1 only when unhealthy.

`run plan` has two forms, told apart by its first positional. A run id (`run_` followed by lowercase letters and digits) names the Run whose plan Gate it is: `run plan <run> [--page <route>...]` plans, and `--approve`, `--replan` and `--answer <decision_id> <text>` (which advances the Run, and refuses another Run's own question) are as in 6.4. Anything else is standalone and involves no Run, so it creates no `runs` row and is a coordinator operation (the guard's subagent fence denies `run plan` to `argus-explorer` and `argus-mapper`):

- `run plan --ask "<question>" [--page <route_pattern>] [--ticket <key>] [--tenant <t>] [--assumption "<text>"]` parks a non-blocking Decision with no `[<run_id>]` prefix and prints `decision <id> parked` and the command that answers it. `--page` must equal the `route_pattern` of an existing `pages` row (a Section's is `<host route>#<section path>`); an unknown route is refused with `argus map sync` as the next step, and no page is created from free text. `--ticket` must be a ticket key. Asking the same question again (same page, question and tenant) returns the existing id and leaves its answer alone.
- `run plan --answer <decision_id> "<answer>"` stores the answer for a Decision that is not a Run's own: a parked question, or a ticket's ambiguity. A Run's own question (its `[<run_id>] ` prefix: an env failure, a Build change, an unplaced bug) is refused, answers nothing, and names `run plan <run> --answer <decision_id> "<answer>"` as the next step, since only the Run form applies the answer's effects (an unplaced bug's own-change flag, the Gate). A blank answer or a non-numeric id is a usage error; an unknown id is refused.

An answered standalone Decision is recalled by `plan hydrate` like any other answered Decision: for its ticket, for a page the Run reaches, or when it shares three words with the ticket's text, filtered by the Run's tenant.

`map explain <target> [--jira] [--tenant <t>]` is strictly read-only and runs the same through `argusd` and `--no-daemon`: it reads the code map and the store (a ticket's text with one `acli jira workitem view`, recent tickets with one `acli jira workitem search` under `--jira`), creates no `runs` row, opens no browser, and its one write is a `token_ledger` row of kind `cli_output` holding its output's estimated tokens. Every other op's successful output, through `argusd` or `--no-daemon`, adds such a row too, except `ping`, `admin *`, `browser *` and `probe` (booked as `browser_output`), `run claim-page` (booked as `brief`), and a workspace with no store yet. A failed Jira read becomes a `[WARN]` line over the local packet. Its target detection, packet and caps are in `docs/EXPLAIN_SKILL_SPEC.md`.

### 12.4 Latency budgets

Measured on the build PC on 2026-12-09, mean of 40 runs (Python 3.14 system interpreter; the msgspec row used a 3.15 virtual environment). The Phase 5 column is the real code on 2026-12-10, measured by `tests/test_latency_budgets.py`: the best of 3 batches of 20 calls, wall clock including process start, Python 3.12 virtual environment for the CLI and the system `python3` for the hook; the range spans a run of that file alone and one inside the full parallel suite.

| Path | Roadmap budget, measured in-process | Measured wall-clock here | Phase 5, measured | Ceiling the test asserts |
|---|---|---|---|---|
| Hook, project without argus (shell pre-gate) | n/a | 0.9 ms | 0.8–0.9 ms (`sh hooks/gate.sh`) | 5 ms |
| Hook, argus project | 10 ms | 13.1 ms for a stub that reads its JSON input; 7.7 ms of that is the interpreter starting | 13.3–14.0 ms (`sh hooks/gate.sh` → `guard.py`, one PreToolUse event; 2026-12-11, after `gate.sh` began importing the guard so its bytecode is cached: compiling it from source took 9 ms of each call) | 30 ms |
| Thin CLI round trip | 15 ms | 15.7 ms with standard-library JSON; 21.7 ms with msgspec | 14.4–16.2 ms (`argus ping`, daemon running) | 40 ms |
| `--no-daemon` store command | 40 ms | Not measurable before Phase 5 | 67.4–74.5 ms (`argus --no-daemon ping`) | 120 ms |
| Daemon: decode and dispatch one request | 2 ms | In-process only | 0.04–0.05 ms (in process: frame, decode, handler in a worker thread, reply) | 2 ms, in process |
| Impact query | 5 ms | In-process only | Not measured in Phase 5 | n/a |
| Locator cache hit | 5 ms | In-process only | Not measured in Phase 5 | n/a |
| Bug search, three tiers | 1.5 ms | In-process only | 0.89 ms, best of 100 over 300 bugs (2026-12-11) | 1.5 ms, in process |
| Warm 3-step macro replay (synthetic twin) | 400 ms | n/a | 250 ms, median of 5 (2026-12-11) | 400 ms |

Against the roadmap's in-process budgets, the wall-clock measurements meet the thin CLI round trip (14–16 ms for 15 ms, with the daemon running) and the daemon's dispatch (0.05 ms for 2 ms). They do not meet the hook's 10 ms (13–14 ms, mostly the interpreter starting; the shell pre-gate alone is 0.8 ms) or the `--no-daemon` 40 ms (67–75 ms, the interpreter and argus's imports). Both stay inside the ceilings the test asserts. The `--no-daemon` path is the fallback; the daemon path is the one sized for an agent's command loop.

Import costs measured the same day, which set three rules: `msgspec` 9.6 ms, `json` 5.2 ms, `sqlite3` 2.9 ms, `socket` 2.4 ms, `asyncio` 31 ms.

1. The thin client does not import `msgspec` (D6).
2. The `--no-daemon` path never imports `asyncio` or `playwright`.
3. `hooks/guard.py` imports `json`, `os`, `re`, `sys` and `time` only (`json` loads `re` anyway, so it adds no start-up cost).

Run `scripts/test.sh` locally. The parallel workers skip timing checks. The script runs `uv run --no-build pytest -q -n0 tests/test_latency_budgets.py` separately and keeps every ceiling. Browser-free CI excludes the timing file. On the laptop, `admin doctor --bench` prints the same table and asserts nothing. It times four rows (`--no-daemon`, impact query, locator cache hit, bug search); the hook, thin CLI and daemon rows print `n/a`.

Measured on the laptop on 2026-12-10 (WSL2, Python 3.12.3, two runs): the `--no-daemon` store command took 96.70 ms and 93.67 ms, inside its 120 ms ceiling and over the roadmap's 40 ms. The impact query took 1502.77 ms and 1621 ms against the roadmap's 5 ms; the row times `impact_of_pages` for one page on the real code map (4,098 nodes, 4,759 edges), and the cause is open (issue #1). A locator cache hit took 0.00 ms and 0.65 ms and the bug search 0.02 ms and 0.03 ms, against empty tables (0 cached locators, 0 bugs).

## 13. Statement budgets and phases

Counted as Python statements: a test parses every `.py` file under the directory with `ast.parse` and counts each `ast.stmt` node, except a bare string expression (a module, class or function docstring). Docstrings, comments, blank lines and how a statement is wrapped across lines cost nothing. Tests and the synthetic twin are not counted. The test fails when a layer exceeds its budget, when `lib/argus/` as a whole exceeds the sum of the seven layer budgets, or when any single file in `lib/argus/` or `hooks/` exceeds 600 statements, so that no one file absorbs a layer's slack.

Each budget is the layer's measured count on 2026-12-10 plus 10%, rounded up to a multiple of 25: `ceil(measured × 1.10 / 25) × 25`. The per-file ceiling is the largest file's count (`hooks/guard.py`, 480) plus 20%, rounded the same way. Physical lines are shown for reference only.

| Layer | Measured Statements | Budget (+10%) | Physical Lines (reference) |
|---|---|---|---|
| `lib/argus/core/` | 1,002 | 1,134 | 1,632 |
| `lib/argus/store/` | 935 | 1,050 | 2,154 |
| `lib/argus/codemap/` | 1,731 | 1,925 | 2,653 |
| `lib/argus/integrations/` | 2,940 | 3,250 | 4,813 |
| `lib/argus/engine/` | 1,567 | 1,725 | 2,580 |
| `lib/argus/views/` | 516 | 575 | 919 |
| `lib/argus/surface/` | 1,308 | 1,450 | 1,922 |
| **Total** | **9,999** | **11,109** | **16,673** |
| `hooks/` (separate) | 480 | 550 | 589 |
| Any one file (ceiling) | 480 (`hooks/guard.py`) | 600 | — |

On 2026-12-11 the user signed off ceilings for the autonomy work, over the caps of that day (core 1,163, store 1,112, codemap 1,939, integrations 3,412, engine 1,812, views 594, surface 1,496): codemap +560, integrations +235, engine +90, surface +70, store +35, core +30, views +10, hooks 0. Each pull request sets a cap to the measured use and never past its ceiling. After the code-learning work (`admin migrate-v1` retired; discovery, the tests-repo harvest, DataAnnotations, reply contracts, the linker rules, the config merge and the seed digest): core 1,169, store 1,004, codemap 2,193, integrations 3,424, engine 1,812, views 594, surface 1,547; the total is 11,743. After the runtime work (the reply watcher, silent writes, reply contracts, route values from replies, the live tenant check, the gated `seed`, the silent refresh, observed roles and records): core 1,170, store 1,022, codemap 2,199, integrations 3,593; the total is 11,937. After the unattended-run work (2026-12-12, same ceilings) the caps are the measured use: core 1,171, store 1,028, codemap 2,206, integrations 3,602, engine 1,867, views 601, surface 1,558, total 12,033.

Raised since, each with the user's sign-off and by the least that fits: core 1,125 to 1,134 on 2026-12-11 (route parameter values, and one field each for the failed calls of a page check, an env check with no reply and a reverify that was skipped). Then, on 2026-12-11, for the zero-config work (derived hosts and learned sign-in hosts, the browser sign-in check, learned route values, the not-found check and reaching a page through its links, module routes under a splat route, `@<path>` bodies, the right-sized sweep, criteria-only drift and resume): core to 1,161, store to 1,107, codemap to 1,939, integrations to 3,379, engine to 1,734 and surface to 1,486; views still fits 575; the total is 11,381. On 2026-12-11, for snapshot folding: integrations to 3,404; the total is 11,406. On 2026-12-11, for honest verification (the `UNVERIFIED` status, criterion steps with their preconditions, the on-page and checked rules of `--verified`, discovered test data, the partial sweep): core to 1,163, store to 1,112, integrations to 3,409, engine to 1,802, views to 583 and surface to 1,496; codemap still fits 1,939; the total is 11,504. On 2026-12-11, for the verify gaps after PR #17 (every verified criterion needs `--data` or `--no-preconditions`, a doubted `VERIFIED` is retried while its step has tries left, and a session on an unmapped page is off the map): integrations to 3,412 and engine to 1,812; the total is 11,517. On 2026-12-11, for the report's verify evidence (what each `VERIFIED` obligation checked, and the data a criterion used or the explorer's word that it needs none): views to 594; the total is 11,528.

Lowered on 2026-12-12 to the measured use after the engine refactor (bug placement, the Unverified reason): engine 1,881, views 599; lib total 12,137. Raised on 2026-12-12 to the measured use of the audit fixes, within the same signed-off ceilings: core 1,172, store 1,032, codemap 2,316, integrations 3,601, engine 1,900, views 600, surface 1,566 (at its ceiling); lib total 12,187; hooks unchanged at 550. Raised on 2026-12-12 past the surface ceiling, by user decision: surface 1,568 (close says when it could not read the Build); lib total 12,189. Raised on 2026-12-12 by user decision to a lib total of 15,000, split in proportion to each layer's use that day: core 1,442, store 1,270, codemap 2,850, integrations 4,432, engine 2,338, views 738, surface 1,930; hooks unchanged at 550. On 2026-12-12 the user approved moving 100 statements from surface and 50 from views to engine. The current caps are engine 2,488, views 688 and surface 1,830. The total stays at 15,000.

Verification audit caps (approved ceiling 15,750). core 1,294, store 1,458, codemap 2,853, integrations 4,622, engine 2,610, views 590, surface 1,957. Library total 15,384. Guard 550. Each file 600.

VERIFY reliability work has an approved maximum of 15,984 library statements. Manual Build tracking uses 55 more than the prior 15,809. The measured limits are core 1,328, store 1,528, codemap 2,903, integrations 4,740, engine 2,770, views 592 and surface 2,003. Library total 15,864. Guard 550. Each file 600.

History (physical-line era, before 2026-12-10): the budgets counted physical lines. The total started at 13,500 (core 1,300, store 2,400, codemap 1,800, integrations 3,300, engine 2,700, views 800, surface 1,200). Phase 5 moved 550 lines to surface from store and engine, and `/argus:explain` moved 260 more to codemap and surface, each with the user's sign-off. The user then raised the total to 18,000, scaling every layer by 4/3. Three user-approved rebalances followed, each keeping the total at 18,000: the work-PC fixes (130 lines from integrations to views and surface), the whole mapper batch (10 lines from codemap to views), and moving Workspace sign-in, Warm profile, BrowserRuntime supervision and the cookie-less env check into `integrations/` (570 lines from surface and views). The last line budgets were core 1,615, store 2,735, codemap 2,655, integrations 4,840, engine 3,215, views 1,020, surface 1,920, and hooks 590. Line counting pushed code into crammed one-liners, so the user replaced it with statement counting.

A layer may take statements from another only with the user's sign-off. When a layer is about to overrun, these go first, in this order, without asking again: zstd dictionary training, the MinHash rerank tier, the pytest target of `run compile-spec`. `ci triage` is protected.

Changes to the roadmap's module blueprint: `surface/mcp_server.py` and `pi/` are removed; `integrations/jira.py` wraps `acli`; `integrations/browser_pool.py` holds `system_channel` only until the `cdp_attach` build rule is met; `hooks/gate.sh` is added.

Phases after this gate, as the roadmap orders them:

| Phase | Builds | Changed from the roadmap |
|---|---|---|
| 1 | Scaffold, DAG and hygiene tests, `core`, `store` | Statement-budget test added (line-budget until 2026-12-10). Importer reduced to section 5.4. Gap Card 1 must be answered first. |
| 2 | Synthetic twin, `codemap` | Twin as in section 14. |
| 3 | `integrations` | `system_channel` only. `jira.py` over `acli`. No legacy adapter. |
| 4 | `engine` | Section 6 as amended: Gates, QA Status, Drift, budget as dispatch policy. |
| 5 | `views`, `surface`, `hooks`, skills, agents, setup script | No MCP server, no `pi/`. Browser command family added. |
| 6 | Pi extension | New phase, after v2.0 has run on the laptop. |

## 14. Synthetic twin

A fictional building-operations console, "Atlas Ops" (`tests/synthetic_twin/`; its README is the full contract). The domain is unrelated to the work app on purpose (ADR 0004); only the generic patterns of section 3 are reproduced, built on the stack argus targets so that argus is tested against real framework output.

**Served app:** an npm-workspaces monorepo. Four React 18 apps built with Vite (MUI, AG Grid, MobX, Apollo Client with `graphql-ws`, react-hook-form with zod, MapLibre) and one Node server holding all data in memory. `npm run dev` serves it on fixed ports for people; the tests run the built app with `--ephemeral`, which binds every origin to `127.0.0.1:0` and prints the ports. The Python bridge (`tests/synthetic_twin/app/server.py`) runs `npm ci` and `npm run build` itself, once and under a file lock, when they are missing or stale, then reads and changes the server's state through loopback-only `/__test__` endpoints.

| Pattern | In the twin |
|---|---|
| App shell with iframes | A shell with a top menu, a side nav and three modules (main, config tool, analytics), each in a persistent iframe on its own origin, so all are cross-origin. Shell and modules talk only through twelve typed `postMessage` messages; a module with unsaved edits blocks an org switch. |
| Sections | A unit's detail page shows its tabs under one route pattern, its settings sections are picked by a `?section=` query parameter, and a row click on the units list opens a side panel without changing the URL. |
| Tenants | An organization switcher in the shell; each organization has its own data and time zone. |
| Sign-in | A separate sign-in origin sets a session cookie per app origin. The fixture server can simulate different logins in independent tests. |
| API | A GraphQL endpoint with queries, mutations and `graphql-ws` subscriptions for the shell, main and analytics apps, including admin-only `CreateUnit`/`DeleteUnit` and `CreateUnitCheck`/`DeleteUnitCheck` so write probes have seed recipes; a REST API with a bearer token for the config tool. |
| Live hardware | One unit, `TEST-UNIT-01`, may receive live commands; they move through a queue over several seconds, pushed over WebSocket. A remote-panel keypad commits an override with no confirmation. |
| Builds | The server takes `--build a` or `--build b`, can switch at run time, and reports the build at a version endpoint. |
| Telemetry | GraphQL responses echo a trace id when a `traceparent` came in; REST echoes `x-request-id`; background jobs log to an in-memory store per service. |

**Planted defects** (each is found by one named capability):

| Defect | Found by |
|---|---|
| A hydration mismatch on one page | Monitor |
| A badge that shows `NaN` | Monitor |
| A form that creates two records when submitted twice quickly | `probe_double_submit` |
| A mutation that says accepted and fails later in a background job, leaving only a log line with the trace id | Pre-close sweep |
| A test id renamed between build `a` and build `b` | Locator heal |
| A field that accepts a value the validator forbids | `probe_boundary_inputs` |
| A layout that overflows at 390 px | Pre-pass layout check |
| A page that throws an uncaught `TypeError` when one of its calls fails | `probe_network_fault` |

Three further quirks are planted for people testing by hand (README, "Planted UI quirks").

**Parse-only source:** next to the web apps (role `frontend`), `gateway/` holds C# resolver classes and typed REST clients, `services/` holds C# controllers, mediator commands and FluentValidation validators, and `e2e/` holds Playwright specs and page objects that name routes, test ids and operations (role `tests`). These three are parsed and never built. `tests/synthetic_twin/config.toml` presents `web`, `gateway`, `services` and `e2e` as four repos in the shape of a real workspace config, so cross-repo edges are tested. The web source carries one deliberately unresolvable import, so the code map's unresolved-edge path is exercised.

A test pins the two halves together: every route, GraphQL operation and REST endpoint the code map extracts from the source is one the served app has, and the reverse.

**Where it runs:** CI runs neither a browser nor Node (user decision, 2026-12-11): tests that need the served twin skip there (`ARGUS_NO_TWIN=1`), as real-browser tests do (`ARGUS_NO_BROWSER=1`). The code-map tests read the source alone and run everywhere.

**Stand-ins for outside systems:**

- **Jira:** a fake `acli` executable placed first on `PATH` in tests. It answers `workitem view`, `search`, `create` and `comment create` from JSON files, records the writes it receives, and fails the old `comment --key ... --from-json` form as acli does.
- **Grafana:** the twin keeps its log lines in memory, and a small evaluator answers the LogQL subset argus generates (one stream selector, `|=` and `|~` filters) from them, so the query builders are tested end to end. Tempo is not stood in until a phase uses it. No MCP server is built, because argus never speaks MCP (section 10); the guard's Grafana fence is tested with recorded hook inputs.

## 15. Gap Cards

Each is answered on the work laptop with no LLM. Reply with the card number and a letter. Answers are stored in the Brain through its own CLI, not in this repo. Each card was checked against the Brain's restricted topics: none asks for a name, key, host or identifier.

**Card 1 — Can the laptop install the wheels?**
Check: `uv venv /tmp/t && cd /tmp/t && uv pip install --native-tls msgspec blake3 zstandard ast-grep-py playwright pillow cryptography truststore graphql-core`
- A. All eight installed.
- B. Some failed (reply with the public package names).
- C. The package index is unreachable or blocked.
- D. `uv` is missing or will not run.

Decides: whether ADR 0002 stands, and which fallbacks Phase 1 needs. **Blocks Phase 1.**

**Card 2 — Does corporate policy allow browser remote debugging?**
Check: open `edge://policy` (or `chrome://policy`) in the Windows browser and look for `RemoteDebuggingAllowed`.
- A. Not listed.
- B. Listed, true.
- C. Listed, false.
- D. The policy page itself is blocked.

Decides: whether `cdp_attach` can ever be built (A or B, together with card 8).

**Answered A (2026-12-10).** The value is absent from the registry's policy keys for both browsers, and both policy pages show it as not set. Card 8 rules `cdp_attach` out all the same.

**Card 3 — Do the app's own API requests carry a trace header?**
Check: browser DevTools, Network tab, pick one API request, read its request headers and response headers.
- A. The request has `traceparent`.
- B. No `traceparent` on the request, but the response has a correlation header such as a request id.
- C. Neither.
- D. Some API requests have it and others do not.

Decides: how often capture succeeds and how often argus adds its own header.

**Answered D (2026-12-10).** GraphQL requests carry `traceparent` (the client adds it by hand); other API requests carry none, and no response showed a correlation header. So argus captures on GraphQL calls and adds its own header on the rest. Only the main frontend module's source was read.

**Card 4 — Which browser is installed inside WSL2?**
Check: `command -v google-chrome google-chrome-stable microsoft-edge microsoft-edge-stable`
- A. Chrome only.
- B. Edge only.
- C. Both.
- D. Neither.

Decides: the `channel` value. D means `system_channel` has no browser and the backend choice is reopened.

**Answered A (2026-12-10).** Chrome only, a Linux binary, major version 159: `channel = "chrome"`, the default.

**Card 5 — Which Grafana MCP server is installed?**
Check: `claude mcp list | rg -i grafana`
- A. The official Grafana MCP server, run as a local command.
- B. A remote MCP endpoint (a URL, not a command).
- C. A different or in-house server.
- D. Nothing is listed after all.

Decides: the tool names and argument keys in section 10.3.

**Answered A (2026-12-10).** The official server, run locally with writes disabled. Section 10.3 holds what its tool listing showed; it exposes no Tempo tool.

**Card 6 — What does the Create Bug screen require?**
Check: open the Create dialog for a Bug in Jira and count the fields marked required.
- A. Only summary, project and type.
- B. Those plus standard fields (for example priority, component or version).
- C. Those plus one or more custom fields.
- D. Not sure.

Decides: whether `create_bug` Drafts need extra fields. Field names stay in untracked configuration; do not send them.

**Open.** Not checked on 2026-12-10. `acli` has no read-only command for create metadata, so this needs a look at the Create dialog.

**Card 7 — Can `acli` post a comment, and how does it render?**
Check: `acli jira workitem comment --help`; then, on a ticket of your own, post one comment that contains a Markdown heading and a list, and look at it in Jira.
- A. The command exists and Markdown renders as rich text.
- B. The command exists and Markdown appears as literal characters.
- C. The installed `acli` has no comment command.
- D. Not sure.

Decides: the comment Draft's format, or (C) that comments stay manual after all.

**Open; C is ruled out.** The help text was captured on 2026-12-10 (`tests/fixtures/acli/`), and no comment was posted. The help describes the body as "plain text or Atlassian Document Format (ADF)", which suggests Markdown is not converted (not confirmed). The comment argus stages is plain text with dash lists, so it does not depend on the answer today.

**Card 8 — Which WSL2 networking mode is in use?**
Check: `wslinfo --networking-mode`
- A. `mirrored`
- B. `nat`
- C. The command is not available.
- D. Something else.

Decides: with card 2, whether `cdp_attach` is possible (A only).

**Answered B (2026-12-10).** `nat`: `cdp_attach` is not possible and is not built.

## 16. Assumptions to prove

Nothing here blocks approving this spec. Each is proved, or the design changed, in the phase named.

| Assumption | Where it matters | Proved in |
|---|---|---|
| The eight wheels install on the laptop. | ADR 0002 | Proved: Gap Card 1 answered A |
| SQLite on the laptop is 3.38 or newer. | Section 5.1 | Proved on the laptop, 2026-12-10: SQLite 3.45.1 with Python 3.12.3 |
| v1's `bugs.classification` distinguishes confirmed from suspected bugs. | Section 5.4 | Proved in Phase 1: v1 writes `CONFIRMED` or `SUSPECTED` |
| An `ai`-mode snapshot includes the content of iframes, cross-origin ones too, with usable references. | Sections 8.3 and 14 | Proved in Phase 3: refs inside the out-of-process members frame (`f1e8`) resolve with `get_by_ref`. Origins that differ only by port also need `--enable-features=StrictOriginIsolation`, which argus adds. Any `aria_snapshot` call, in either mode, resets the frame's refs, so argus calls it only for the model's own snapshot. |
| A new context is created in under 25 ms. | Section 8.1 | Proved in Phase 3: 2.6–3.1 ms with the network layer installed (median of 20, build PC) |
| A headed browser window can be shown from WSL2 for sign-in, as v1's sign-in does today. | Section 8.1 | Phase 5, on the laptop. Still open: the sign-in was skipped on 2026-12-10. |
| The account's sign-in survives a daemon restart and a working day in its profile (user decision, 2026-12-10), and the keep-alive keeps the staging single sign-on alive. Risk accepted: the profile's cookies and tokens sit in a `0700` folder outside the vault. | Section 8.1 | Phase 5: proved on the build PC against the twin (headless Chrome: a profile signed in with persistent cookies is signed in from a fresh pool; session cookies come back from the vault's copy; Chrome drops session cookies with a profile's last page, measured). Read on the laptop on 2026-12-10 with `auth status`, the test account signed out: the earliest cookie expiry was about 7 minutes away on the app host and on the first-party auth host, about 1 h 37 min on the identity-provider host, and about 9 days 16 h on an upstream public identity provider. The test account was signed out while its app cookies were unexpired, so the server-side session ends before the cookies do, and the daemon log's one error was a browser target closed during the account's keep-warm: both count against the keep-alive assumption. Open on the laptop: headed sign-in into a profile from WSL2, whether the closed window takes the browser with it, how long the server-side session lasts, and whether the keep-alive holds it through a working day. |
| Installing the Playwright wheel downloads no browser unless `playwright install` is run. | D12 | Proved in Phase 3: the wheel's file list holds no browser and no install hook, and argus's browser folder stays empty through the browser tests |
| The Chrome 136 profile rule, the loopback limit under NAT, and a dedicated profile starting signed out. | Section 8.2 | Not needed: `cdp_attach` is not built (Gap Card 8 answered B) |
| Tool names and argument keys of the Grafana MCP server. | Section 10.3 | Proved for the datasource list and the Loki query: Gap Card 5 answered A, and the laptop's tool listing matches the defaults (2026-12-10). Open: no Tempo tool is exposed. |
| A hook can answer "ask" for one command even when the session auto-approves others; hook input identifies a subagent's call. | Sections 7 and 11 | Phase 5, against the current Claude Code hooks reference |
| A hook cannot rewrite a tool's output. | Section 11.2 | Disproved in Phase 5: a PostToolUse hook can replace a tool's output with `updatedToolOutput`. argus still scrubs where output is produced (`core/sanitize.py`); no fence depends on rewriting output. |
| `acli` has a comment command. | Section 7 | Answered by the user's report (B11): `workitem comment create --key --body-file`. The real `--help` text is in `tests/fixtures/acli/` since 2026-12-10. Still open from Gap Card 7: whether a plain-text body's Markdown renders. |
| WSL2 timings stay inside the ceilings of section 12.4. | Section 12.4 | Phase 5, `admin doctor --bench` on the laptop. The build PC is inside every ceiling (section 12.4, Phase 5 column: hook 16–18 ms, pre-gate 0.8 ms, `argus ping` through the daemon 14–16 ms, `--no-daemon ping` 67–75 ms, dispatch 0.05 ms), but not inside the roadmap's own 10 ms hook and 40 ms `--no-daemon` budgets. On the laptop (2026-12-10) the `--no-daemon` store command took 96.70 ms, inside its 120 ms ceiling; `--bench` does not time the hook, `argus ping` or dispatch there. |
