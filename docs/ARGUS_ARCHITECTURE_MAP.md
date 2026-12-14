# argus architecture map

Generated from the source by `tests/test_architecture_map.py`; do not edit it by hand. After a change of
structure, regenerate it: `ARGUS_UPDATE_MAP=1 uv run pytest tests/test_architecture_map.py`.

## Layers

A layer imports only from layers of a lower level, and surface also from views
(`tests/test_architecture_dag.py`). `hooks/` imports the standard library only.

| Layer | Level |
|---|---|
| core | 0 |
| store | 1 |
| codemap | 2 |
| engine | 2 |
| integrations | 2 |
| surface | 3 |
| views | 3 |

## Modules

### core (level 0)

- `argus.core.allowlists`: Public values that may appear in tracked files and in diagnostics leaving the laptop.
  - public: `RULE_NAMES`, `DETECTED_PACKAGES`, `CLEAN_DIAG_KEYS`
- `argus.core.auth`: Playwright-free Workspace sign-in status structs and pure cookie/refusal classifiers (spec section 8.1).
  - public: `AuthVerdict`, `AuthState`, `SIGNED_IN`, `SIGNED_OUT`, `CHECK_FAILED`, `NONCE_S`, `AuthCheck`, `CookieHostSummary`, `CookieReport`, `SessionSummary`, `RefusedHost`, `RefusedSummary`, `AuthStatus`, `LoginResult`, `summarize_storage`, `summarize_cookies`, `classify_refused`, `expiry_text`, `session_text`
- `argus.core.channels`: System browsers, also checked before installing the CLI.
  - public: `Channel`, `CHANNELS`, `CHANNEL_PATHS`, `find_channel`, `channel_installed`
- `argus.core.config`: Workspace configuration, parsed from the text of `.argus/config.toml`, and the network sections of `guard_policy.json` (spec section 11.3).
  - public: `HTTP_METHODS`, `SESSION`, `FIELD_ID`, `host_allowed`, `ambiguous_url`, `RepoConfig`, `Redirect`, `AppConfig`, `AuthConfig`, `SeedCall`, `SeedRecipe`, `RestoreRecipe`, `SeedConfig`, `BrowserConfig`, `CodemapNames`, `CodemapConfig`, `EnvConfig`, `JiraFields`, `JiraConfig`, `GrafanaTools`, `GrafanaConfig`, `HttpDeny`, `DenyConfig`, `WorkspaceConfig`, `parse_config`, `DenyPolicy`, `GuardPolicy`, `parse_policy`, `Clock`, `SystemClock`, `SYSTEM_CLOCK`, `WorkspaceSettings`
- `argus.core.enums`: Closed vocabularies.
  - public: `RunMode`, `RunStatus`, `BudgetMode`, `QAStatus`, `PageQueueStatus`, `ObligationKind`, `ObligationStatus`, `BugStatus`, `Severity`, `MacroOp`, `FixtureStatus`, `DraftAction`, `TokenKind`, `DraftStatus`, `SignalKind`, `PrepassResult`, `PageReason`, `ResolvedBy`
- `argus.core.fingerprint`: BLAKE3 hashing and the tier-1 bug fingerprint.
  - public: `ID_IN_TEXT`, `content_hash`, `scope`, `normalize_route`, `normalize_frame`, `normalize_error_class`, `normalize_endpoint`, `bug_fingerprint`
- `argus.core.ids`: Typed ids.
  - public: `TOKEN_ID_RE`, `TICKET_KEY_RE`, `new_id`, `new_token_id`
- `argus.core.jsondoc`: Reading JSON documents by dotted path and filling a restore recipe's '{baseline}' placeholders: pure, so the seed and probe code in integrations/ share it.
  - public: `MISSING`, `SeedError`, `raw_at`, `value_at`, `resolve_baseline`, `parse_json`, `leaf_keys`, `restored_keys`
- `argus.core.minhash`: MinHash over character shingles, 64 values packed into 128 bytes: the tier-3 rerank of bug search.
  - public: `NUM_BINS`, `SHINGLE`, `shingles`, `signature`, `similarity`
- `argus.core.models`: Structs that cross layer boundaries.
  - public: `JsonValue`, `encode_json`, `decode_json_object`, `Struct`, `PartialHistory`, `Event`, `TokenTotals`, `BugObservation`, `BugHit`, `FRAME_SEP`, `Locator`, `MacroStep`, `NavMacro`, `Fixture`, `ApprovalToken`, `Viewport`, `ApiCall`, `MonitorHit`, `ProbeResult`, `Draft`, `RunRecord`, `RunPage`, `Obligation`, `Decision`, `Bug`, `Sighting`, `GrafanaSource`, `DoctorCheck`, `TicketSummary`, `RawTicket`, `BROWSER_STEP`, `BROWSER_EVIDENCE`, `EXPECT_OP`, `NET_TRACE`, `ENV_WARNING`, `ticket_result`, `matches_assertion`, `missing_settings`, `best_route`, `mount_prefix`, `ac_macro_prefix`, `ac_macro_name`, `ac_macro_id`, `RouteParams`, `sample_path`, `ReproPlan`, `PageTask`, `PageOutcome`, `EnvReport`
- `argus.core.observability`: Loki LogQL query plans and MCP tool argument binding; stays inside the guard's Grafana fence (limit <= 50, <= 1h).
  - public: `MAX_LIMIT`, `MAX_RANGE_MS`, `MAX_IDS_PER_QUERY`, `MAX_SWEEP_CALLS`, `SWEEP_PAD_MS`, `ERROR_PATTERN`, `LogQuery`, `rfc3339`, `extract_trace_id`, `group_log_records`, `stream_selector`, `logs_for_trace`, `sweep`, `bind_loki`, `grafana_sources`
- `argus.core.policy`: Canonical guard_policy.json generation and policy drift checks (spec section 11.3).
  - public: `APPROVAL_TTL_MS`, `BREAKER_MAX_FAILURES`, `FIELD_EXPORT`, `MASK_PATTERNS`, `JIRA`, `build_policy_doc`, `guard_policy`, `policy_diff_sections`
- `argus.core.sandbox`: Sandbox facts for `admin doctor` and `admin setup --sandbox`: the kernel's Landlock ABI, and whether the tools Claude Code's Bash sandbox needs on Linux are installed.
  - public: `landlock_abi`, `bwrap_available`
- `argus.core.sanitize`: Make outside text safe to show a model: strip control and invisible characters, mask credentials, cap its size, and fence it as untrusted evidence so instructions inside it are read as data.
  - public: `MASK`, `clean`, `mask`, `sensitive_key`, `mask_json`, `est_tokens`, `cap`, `fence`, `for_model`
- `argus.core.subagents`: Workspace preferences shared by the bootstrap preview and the installed CLI.
  - public: `ROLES`, `EFFORTS`, `resolve`
- `argus.core.traceparent`: W3C Trace Context `traceparent` header: parse, validate and create.
  - public: `TraceParent`, `parse`, `new`

### store (level 1)

- `argus.store.agents`: Local Claude Code agent definitions.
  - public: `TEMPLATES`, `Change`, `plan`, `applied`
- `argus.store.approvals`: Single-use approval tokens for Jira writes: .argus/approvals/<token_id>.json, mode 0600, five minutes.
  - public: `TTL_MS`, `ApprovalError`, `mint`, `check`, `consume`, `sweep`
- `argus.store.bugs`: Bug memory and the three-tier search.
  - public: `RRF_K`, `CANDIDATES`, `find_by_fingerprint`, `insert_bug`, `add_sighting`, `rebind_fingerprint`, `get`, `set_status`, `mark_regressed`, `set_own_change`, `for_pages`, `run_sightings`, `sightings`, `search`
- `argus.store.cas`: Content-addressed evidence: .argus/cas/<hash[:2]>/<hash>.zst, keyed by the BLAKE3 hash of the raw bytes.
  - public: `GRACE_MS`, `GcResult`, `CAS`, `referenced`
- `argus.store.coverage`: Coverage obligations: what a Run must show before it may close.
  - public: `add`, `for_run`, `resolve`, `note`, `require_sweep`, `reopen_clean_sweep`, `reopen_for_build`, `reopen_page_check`, `delete_dropped`
- `argus.store.db`: SQLite connection, write transactions and forward migrations.
  - public: `PRAGMAS`, `MIN_SQLITE`, `MIGRATIONS`, `CODE_MAP`, `SchemaError`, `now_ms`, `connect`, `migrate`, `schema_drift`, `upgrade`, `write`
- `argus.store.decisions`: Decisions: ambiguities and their answers, kept across Runs (`run_id IS NULL`, one row per page/question/tenant), and Run-scoped blocking questions (`run_id` + `gate` in 'plan'/'close', optional `bug_id` for unplaced bugs).
  - public: `Gate`, `ask`, `PAGE_CONFIRM`, `approved_pages`, `pending_pages`, `get`, `answer`, `open_blocking`, `answered_for`, `about`, `for_bug`
- `argus.store.drafts`: Jira Drafts: the staged payload of a Jira write and its hash (spec section 7).
  - public: `payload_sha256`, `stage`, `get`, `for_bug`, `comment`, `staged`, `claim`, `release`, `mark_published`, `mark_failed`
- `argus.store.events`: The append-only run_events ledger and the token_ledger.
  - public: `append`, `for_run`, `recent`, `of_type`, `backend`, `record_info`, `information`, `trace_spans`, `explorer_page_costs`, `record_tokens`, `token_totals`
- `argus.store.fixtures`: The fixtures ledger: every record argus creates in the app, so it can be removed again, newest first.
  - public: `interrupted`, `pending`, `register`, `live`, `remote_spans`, `remote_records`, `live_target`, `confirm_restore`, `mark`
- `argus.store.fs`: Private filesystem hardening primitives shared by Approvals, CAS, Vault, Warm profiles, and `admin doctor`.
  - public: `SAFE_NAME`, `PathError`, `is_safe_name`, `ensure_private_dir`, `read_regular`, `atomic_write`, `exclusive_create`, `inspect_private`, `describe_path`, `git`, `regular`
- `argus.store.grafana`: The Loki and Tempo datasources `admin setup --grafana` read from the Grafana MCP server's datasource list.
  - public: `GrafanaSource`, `put_sources`, `source`
- `argus.store.navigation`: Locator cache and navigation macros.
  - public: `SPEC_MACRO`, `save_locator`, `seed_locator`, `get_locator`, `locators_for_page`, `key_locators`, `has_navigation`, `record_usage`, `record_hit`, `record_heal`, `save_macro`, `macro_for_page`, `macro_by_name`, `cached_page_ids`, `macro_names`, `record_replay`
- `argus.store.observed`: What argus saw of the app while it ran, kept for later Runs: the records API replies listed (a few traits each, never a name or free text).
  - public: `KEEP_MS`, `record`, `candidates`
- `argus.store.pages`: Pages and Sections.
  - public: `map_coverage`, `scale_risk`, `finish_risk`, `section_route`, `ensure_page`, `hosts`, `page_for_path`, `selectors`, `selected_path`, `target_path`, `resolve_page`, `page_id`, `route`, `is_section`, `listing`, `map_counts`, `mutation_names`
- `argus.store.preflight`: Checks safe to run before installing dependencies or changing an older store.
  - public: `Unfinished`, `check_idle`
- `argus.store.research`: Source-backed facts.
  - public: `Agency`, `Serving`, `criterion`, `key`, `live`, `issue`, `blocks`, `set_block`, `agency`, `servings`, `serving`, `screens`, `binding`, `STALE`, `facts`, `notes`, `settings`, `requires_updates`, `needs_live`, `prediction`, `api_basis`, `basis`
- `argus.store.route_values`: Values for a route's ':name' parts learned from the app (spec 6.6), never invented: the item an explorer found for a criterion's preconditions (`discovered`), a path the browser ended on (`visited`), the href of a link on a page argus loaded (`link`), a URL or path the ticket names (`ticket`), a path a Playwright spec of the tests repo opens (`spec`), or an id an API reply of the app carried (`api`).
  - public: `SOURCES`, `values`, `learn`, `learn_text`, `unset`, `forget`, `learned`, `known`, `resolve`, `entry_instruction`, `direct`, `valid`, `on_screen`, `live_keys`, `matches_record`, `above`
- `argus.store.run_pages`: The run-page claim-lease queue (spec section 6.6).
  - public: `LEASE_TTL_MS`, `add`, `for_run`, `set_prepass`, `reset_prepass`, `set_status_many`, `expire`, `live_leases`, `live_lease`, `claim_next`, `heartbeat`, `finish`, `release`, `drop_steps`, `blocked_since`, `requeue`, `limiting_lease`
- `argus.store.runs`: Runs.
  - public: `FIELDS`, `create`, `get`, `set_status`, `set_fields`, `open_runs`
- `argus.store.signals`: Signals (deduplicated monitor and audit hits), the API call shapes the recorder saw, and visual baselines.
  - public: `SAMPLE_CAP`, `SignalStatus`, `record_signal`, `Signal`, `active`, `for_pages`, `known_keys`, `set_status`, `upsert_api_call`, `sensitive_calls`, `calls_for_page`, `get_baseline`, `add_baseline`, `has_baseline`
- `argus.store.write_queue`: Store writes made from browser event handlers.
  - public: `RETRY_S`, `Write`, `busy`, `awrite`, `WriteQueue`

### codemap (level 2)

- `argus.codemap.csharp`: C# extraction: GraphQL resolvers, REST controllers, typed HTTP clients (hand-written or NSwag-generated), mediator handlers, FluentValidation validators, [Authorize] guards and if-throw guard branches (spec 9.2).
  - public: `RESOLVER_ATTRS`, `RESOLVER_SUFFIXES`, `HTTP_ATTRS`, `CLIENT_CALL`, `VERB`, `URL_BUILDER`, `SEND_VAR`, `SEND`, `MEDIATR`, `RULE_FOR`, `FLUENT_MODIFIERS`, `extract`
- `argus.codemap.discover`: `admin setup --discover`: what argus can read off the local source at no token cost, as one document for `.argus/discovered.json` (config.toml wins over it, leaf key by leaf key).
  - public: `names`, `deny`, `learn`, `diff`
- `argus.codemap.explain`: `map explain`'s packet (docs/EXPLAIN_SKILL_SPEC.md): what the code map and the store know about a ticket, a page or Section, or a code symbol, gathered in one pure read for the explain skill.
  - public: `MAX_PAGES`, `MAX_ROWS`, `MAX_PER_GROUP`, `MAX_TEXT`, `FETCH`, `SEARCH_NODES`, `GROUPS`, `GROUP_OF`, `COUNTED`, `RULE_RANK`, `PageInfo`, `Rule`, `E2eTest`, `BugInfo`, `ExplainPacket`, `mode_of`, `step_text`, `build`
- `argus.codemap.facts`: What an extractor returns for one file.
  - public: `Ref`, `Constraint`, `LIST_ATTRS`, `NodeFact`, `FileFacts`, `file_key`, `rest_key`, `ver_wildcard`, `graphql_field`, `route_join`, `nest`
- `argus.codemap.graphql`: A small GraphQL reader (ast-grep has no GraphQL grammar): operations from documents, and input and enum types from SDL.
  - public: `Operation`, `InputType`, `GraphQLFile`, `parse`
- `argus.codemap.impact`: map impact: which pages a change can reach, ranked, plus what a page depends on.
  - public: `AUTHORIZE`, `MAX_DEPTH`, `DECAY`, `COVER_ABOVE`, `COVER_GROUPS`, `DARK_KINDS`, `RRF_K`, `SEARCH_CANDIDATES`, `Adjacency`, `Hit`, `Node`, `ImpactHit`, `Constraint`, `seeds_for_files`, `seeds_for_file_keys`, `walk_nodes`, `files_for_ticket`, `impact`, `Masks`, `Deps`, `dependencies`, `dark_nodes_in_files`, `dark_features`, `constraints_for_nodes`, `constraints`, `drift`, `services`, `recompute_risk`, `search_nodes`, `MapFacts`
- `argus.codemap.modules`: Shared file ownership and export lookup for automatic links and Mapper pairs.
  - public: `Modules`, `mapper_graph`, `pair_targets`
- `argus.codemap.openapi`: The schema-openapi rule (spec 9.2): an OpenAPI 3.x or Swagger 2.0 document in JSON, read with the standard library.
  - public: `VERBS`, `is_openapi`, `extract`
- `argus.codemap.outcomes`: Read a small set of display expressions from a cited renderer without running application code.
  - public: `selectors`, `rendered`
- `argus.codemap.pwtest`: The pw-test rule (spec 9.2): Playwright suites and tests in the `.spec.ts` and `.test.ts` files of a repo whose role is 'tests'.
  - public: `TEST_MODIFIERS`, `SUITE_MODIFIERS`, `FUNCTIONS`, `SEPARATOR`, `LOCATES`, `ACTS`, `NAV_ROLES`, `NARROWS`, `Key`, `Ref`, `is_spec`, `parse_locator`, `harvest`, `seed`, `pom_refs`, `extract`, `inherit_page_objects`, `e2e_tests_for`
- `argus.codemap.research`: Validate the Mapper's source references against the local index.
  - public: `refresh`, `ToolDenial`, `MapperReport`, `Fact`, `RENDERERS`, `static_screen`, `validate`, `validate_agency`, `save`, `find`
- `argus.codemap.sources`: Source repository detection shared by discovery and the read-only setup preview.
  - public: `SPEC_SUFFIXES`, `SKIP_DIRS`, `listed`, `files_in`, `ROLES`, `repos`, `nested_roots`, `ownership_notes`
- `argus.codemap.sync`: Code map sync, status and Mapper resolution (spec section 9.4).
  - public: `LANGS`, `POOL_THRESHOLD`, `RULES_VERSION`, `SyncReport`, `walk`, `sync`, `resolve_all`, `rule_counts`, `sync_pages`, `churn`, `MAPPER_BATCH`, `MapperRow`, `MapStatus`, `unresolved_rows`, `unresolved_by_repo_kind`, `generated_imports`, `map_status`, `ResolvePair`, `PAIRS_KEY`, `Pair`, `mark_row`, `resolve_pairs`
- `argus.codemap.typescript`: TypeScript and TSX extraction (spec 9.2, dimensions 1-4).
  - public: `DOCUMENT_KEYS`, `SCOPES`, `GQL_HOOKS`, `GENERATED_HOOK`, `HTTP_VERBS`, `OVERLAYS`, `OPEN_PROPS`, `STORE_INIT`, `STORAGE`, `RESOLVE_EXTS`, `JSX`, `TsContext`, `ts_context`, `Imported`, `parse`, `string_literal`, `callee`, `call_args`, `spec_paths`, `resolve_spec`, `read_imports`, `add_operation`, `extract`

### engine (level 2)

- `argus.engine.build_change`: A Build change (GLOSSARY, spec 6.7) occurs when the current Build differs from the Run's.
  - public: `CHANGED`, `question`, `recheck`, `seen`
- `argus.engine.ci_triage`: `ci triage` (roadmap 3.F, protected): split a Playwright or pytest CI log, a JUnit XML report or an Xray JSON execution into classified failures with masked, capped evidence.
  - public: `EVIDENCE_TOKENS`, `MIN_OVERLAP`, `FailureKind`, `CiFailure`, `triage`, `suggest_patch`
- `argus.engine.decisions`: Decisions, including which questions still hold a Gate and how a Run can resume.
  - public: `Conn`, `Payload`, `UNSETTLED`, `Pause`, `PLAN_GATE`, `CLOSE_GATE`, `SWEEP`, `affirmative`, `DecisionError`, `RunScopedDecision`, `park`, `pauses`, `build_refused`, `criterion_question`, `ask_ticket`, `confirm_sweep`, `confirm_pages`, `ask_unplaced_bug`, `ask_pause`, `record_answer`, `answer_standalone`, `bug_ruling`, `open_blocking`, `pause_decision`, `pause_approved`, `env_waved_on`
- `argus.engine.feedback`: `feedback analyze` and `admin clean-diag` (spec 4.1, roadmap 3.F), the successors of v1's plugin-log.
  - public: `TOP`, `Report`, `analyze`, `render`, `clean_diag`
- `argus.engine.fsm`: The Run FSM (spec section 6; plus T15: re-plan from a Gate back to PLANNED).
  - public: `Conn`, `Payload`, `AUTO_PASS_EVENT`, `APPROVED_EVENT`, `STARTED_EVENT`, `WAIVED_EVENT`, `RELEASED_EVENT`, `AUTO`, `COORDINATOR`, `HUMAN`, `PREPASS`, `CONFIRMED`, `NO_REASON`, `REVIEW`, `TERMINAL`, `BEFORE_CLOSED`, `MAX_EXPLORERS`, `Transition`, `Guard`, `T`, `TRANSITIONS`, `FsmError`, `IllegalTransition`, `StaleStatus`, `GuardRefused`, `require`, `transition`, `open_ambiguities`, `busy`, `GUARDS`, `plan_gate`, `close_gate`, `qa_status`, `unlinked_reason`, `advance`, `start_or_resume`, `start`, `approve`, `answer`, `waive`, `amend`, `requeue`, `close`, `abort`, `abort_with_teardown`, `pause`, `next_step`
- `argus.engine.hydrator`: T2: read the ticket (acli JSON or pasted text), find its acceptance criteria and ambiguities, and store the Ticket dossier in the CAS.
  - public: `ACTOR`, `RENDER_CAP`, `SEARCH_ALONE`, `SEARCH_SUPPLEMENT`, `HydrateError`, `AcceptanceCriterion`, `Ticket`, `Ambiguity`, `PageRef`, `Dossier`, `flatten_adf`, `field_text`, `ticket_from_json`, `ticket_from_paste`, `preconditions`, `ticket_hash`, `ambiguities`, `ask`, `discover`, `learn_routes`, `hydrate`, `load`, `render`, `check_drift`, `ticket_with_notices`, `DRIFT_CHECKED`, `check_drift_for`
- `argus.engine.leases`: Explorer leases on the run-page queue (spec 6.6).
  - public: `C`, `CANDIDATES_CAP`, `BRIEF_CAP`, `HISTORY_RUNS`, `PageRow`, `decide`, `apply`, `step_results`, `blocked_reason`, `brief`, `check_evidence`, `LEASE_TTL_MS`, `MAX_EXPLORERS`, `MAX_ATTEMPTS`, `MAX_ABANDONMENTS`, `CLAIMED`, `EXPIRED`, `RECORDED`, `RELEASED`, `Q`, `BLOCKED`, `EVIDENCE_CHARS`, `Reached`, `Resolutions`, `Claim`, `Finding`, `Recorded`, `StaleLease`, `claim`, `brief_again`, `release`, `corrected`, `record_page`
- `argus.engine.obligations`: The Coverage ledger: the one writer of Coverage obligations.
  - public: `Conn`, `Said`, `Explored`, `planned`, `explored`, `alternatives`, `prepass_checked`, `by_step`, `step_blocked`, `refresh_sweep`, `disable_sweep`, `plan_sweep`, `exploration_resumed`, `swept`, `bug_unplaced`, `ticket_drifted`, `builds_mixed`, `build_changed`, `can_settle`, `closing`, `approved`, `waive`, `satisfy_alternatives`, `amend`, `invalidate_changed`
- `argus.engine.planner`: T3: turn the Ticket dossier into run pages and coverage obligations; T15: re-plan after drift.
  - public: `K`, `OBLIGATION_DELETED`, `BACKEND_REF`, `COMMENT_CAP`, `GATES`, `PlanError`, `Plan`, `build`, `plan`, `replan`
- `argus.engine.ports`: What the engine is handed instead of importing it.
  - public: `BROWSER_EVIDENCE`, `BROWSER_STEP`, `BUG_REVERIFIED`, `BUILD_CHANGED`, `ENV_WARNING`, `EXPECT_OP`, `NET_TRACE`, `PREPASS_PAGE`, `SWEEP_RECORDED`, `TRANSITION_EVENT`, `CodeFacts`, `EnvReport`, `Hit`, `PageCheck`, `PageOutcome`, `PageTask`, `ac_macro_name`, `ac_macro_prefix`
- `argus.engine.prepass`: The pre-pass (spec 6.2, 6.7): zero tokens.
  - public: `ACTOR`, `PAGE_CHECK_S`, `S`, `K`, `OB`, `PrepassError`, `apply_env`, `pending`, `record`, `finish`, `run`
- `argus.engine.spec_compiler`: `run compile-spec` (roadmap 3.F), 0 tokens: navigation macros become a Playwright `.spec.ts` and a pytest file on Playwright's async API; the API calls seen on the macros' pages become cURL commands and a HAR 1.2 log.
  - public: `TS`, `PY`, `Bundle`, `compile`
- `argus.engine.summary`: Read the Run facts shared by status, the report and the staged Jira comment.
  - public: `Conn`, `EVENTS`, `BugSummary`, `RunVerdict`, `StatusSummary`, `ReportSummary`, `screen_results`, `env_warning`, `status`, `report_data`, `comment`, `report`
- `argus.engine.sweeps`: Freeze the Coordinator's Sweep calls in Run history until their inputs change or a reply consumes them.
  - public: `PLANNED`, `Plan`, `commands`, `open_run`, `prepare`, `parse_loki_results`, `record`, `prepare_from_grafana`, `outcome_note`
- `argus.engine.triage`: Triage: bug identity and ownership (spec 5.3, 6.5), the two strikes (6.6), identifying backend Bugs (10) and the create_bug Draft (7).
  - public: `EXPLORER_ACTOR`, `NEAR_MATCH`, `NEAR_CANDIDATES`, `SWEEP_ERROR_CLASS`, `SYMPTOM_TOKENS`, `SUMMARY_CHARS`, `DESCRIPTION_TOKENS`, `own_change`, `observe`, `SWEEP_ACTOR`, `latest_sighting`, `repro_plan`, `record_reverify`, `Finding`, `sweep_findings`, `filed`, `fixed_in_jira`, `stage`, `placed`
- `argus.engine.unverified`: The Unverified reason: why an obligation ended Unverified, in words a person reads.
  - public: `NOT_SETTLED`, `HINTED`, `COMMENTED`, `NOT_RESOLVED`, `UNPLACED_TEXT`, `UNPLACED`, `NO_LOG_SOURCE`, `NOTHING_TO_QUERY`, `NO_LOG_CHECK`, `recorded`, `build_moved`, `partial`

### integrations (level 2)

- `argus.integrations.audits`: Audits run on demand (roadmap 3.D): built-in WCAG checks, horizontal overflow at the two layout viewports, and a Pillow perceptual diff against the page's visual baseline.
  - public: `VIEWPORTS`, `LIMIT`, `THUMB_WIDTH`, `PIXEL_TOLERANCE`, `DRIFT_RATIO`, `Finding`, `wcag_key`, `PRELUDE`, `WCAG_JS`, `LAYOUT_JS`, `run_in_frames`, `wcag`, `layout`, `screenshot`, `DiffResult`, `changed_ratio`, `perceptual_diff`
- `argus.integrations.auth`: Workspace sign-in, live sign-in status inspection and Warm profile lifecycle (spec section 8.1).
  - public: `POLL_S`, `CANDIDATES`, `LOGIN_TIMEOUT_S`, `MAX_LEARNED`, `CHECK_S`, `KEEP_ALIVE_S`, `SaveState`, `WaitForHuman`, `Log`, `SignInWaiter`, `AuthError`, `AuthInProgress`, `AuthRefused`, `NotSignedIn`, `WindowSignIn`, `summarize`, `verdict`, `check_sign_in`, `landed`, `suggest_check`, `sign_in`, `AuthDriver`, `PoolAuthDriver`, `Auth`
- `argus.integrations.browser_pool`: The browser pool (spec section 8.1, `system_channel`): one system Chrome or Edge per process, driven through Playwright's async API, and one network-guarded context per lease.
  - public: `RouteHandler`, `NetConfigSource`, `ProfileError`, `ChannelUnavailable`, `launch_args`, `profile_dir`, `page_of`, `Share`, `Stored`, `split_state`, `session_storage_script`, `Warm`, `Lease`, `Pool`
- `argus.integrations.env_seed`: Staging write-Probe target provisioning and Fixture lifecycle (spec section 8.6).
  - public: `DEPTH`, `TENANT`, `claims`, `tenants`, `GONE`, `JSON_HEADERS`, `WARM_QUIET_MS`, `RESTORE_S`, `WriteRefused`, `ProvisionedTarget`, `call_matches`, `aenter`, `accepted`, `send`, `seed`, `CreateWatch`, `watch_creates`, `teardown`, `WriteEnv`
- `argus.integrations.envcheck`: `env check`: deployed Build and service health (cookie-less HTTP(S) and shared response assessment).
  - public: `OFF`, `Answer`, `SIGNED_OUT`, `assess`, `env_report`
- `argus.integrations.jira`: Jira through the `acli` binary (spec section 7): synchronous subprocess calls, no shell, no stored credential.
  - public: `TIMEOUT_S`, `KEY_BATCH`, `VIEW_FIELDS`, `JiraError`, `not_found`, `view`, `field_list`, `search`, `search_keys`, `decode_tickets`, `view_for`, `search_tickets`, `search_text`, `lookup_keys`, `reconcile`, `publish`
- `argus.integrations.locators`: Locators (spec section 8.5): an intent ('reserve button') is found through its anchors in the order test id, role and accessible name, stable selector, source component, inside the frame its frame chain names.
  - public: `TEST_ID`, `ROLE`, `SELECTOR`, `COMPONENT`, `SETTLE_MS`, `INTENT_CAP`, `REF`, `LOCATOR_WCAG_PREFIX`, `Root`, `LocatorMiss`, `Resolved`, `frame_root`, `resolve`, `claim`, `ref_role_name`, `anchors_from_ref`
- `argus.integrations.lookup`: Read-only traffic.
  - public: `unique`, `operation`, `payload`, `allowed`, `Lookup`
- `argus.integrations.macros`: Navigation macros (spec section 8.5): replay a stored list of `{op, target, value}` steps, and harvest the steps a session took since its last goto into a new, unverified macro.
  - public: `REPLAY_QUIET_MS`, `STEP_TIMEOUT_MS`, `Taken`, `Replay`, `first_line`, `act`, `RENDERED`, `wait_for_text`, `page_id_of`, `path_of`, `settled`, `run_step`, `replay`, `harvest`
- `argus.integrations.monitors`: Passive monitors (spec section 8.6), always on for a lease: uncaught errors and promise rejections, console errors (a hydration warning becomes `hydration` instead), first-party HTTP responses of 400 or more, GraphQL `errors[]`, a 2xx GraphQL answer that breaks the contract (`schema_drift`: not JSON, invalid JSON, or neither data nor errors), calls slower than 3 s and failed requests, plus `scan` after an action for visible `NaN`, `undefined`, `[object Object]`, raw translation keys and broken images in every frame.
  - public: `SLOW_MS`, `JSON_CAP`, `MESSAGE_CAP`, `KEY_CAP`, `HTTP_RESOURCE_TYPES`, `OWN_ABORTS`, `INVARIANTS_JS`, `normalize_message`, `console_kind`, `Fields`, `Finding`, `DEPTH`, `SEEN_CAP`, `records`, `traits`, `paths`, `Watch`, `Findings`, `Monitor`, `LeaseMonitor`, `attach`
- `argus.integrations.netlayer`: The network layer (spec section 8.4), applied to every browser context by route interception.
  - public: `READ_METHODS`, `CORRELATION_HEADERS`, `API_RESOURCE_TYPES`, `FaultKind`, `refused_host`, `Block`, `Blocked`, `NetConfig`, `net_config`, `first_party`, `is_noise`, `origin_of`, `graphql_ops`, `check`, `Shape`, `is_auth_call`, `is_staging`, `classify`, `StoreSink`, `CallRecord`, `Fault`, `read_only`, `Net`, `install`
- `argus.integrations.page_check`: The pre-pass page check (spec 6.3) behind a seam.
  - public: `IDLE`, `Browser`, `check`, `LeasePage`, `ReproStepError`, `ReproBrowser`, `skip_replay`, `reproduce`, `LeaseRepro`
- `argus.integrations.probes`: The five probes (spec section 8.6), each returning a ProbeResult.
  - public: `QUIET_MS`, `SETTLE_MS`, `DOUBLE_CLICK_MS`, `NOT_IN_ENUM`, `NOT_MATCHING`, `BAD_FORMATS`, `Bound`, `nav_resilience`, `network_fault`, `boundary_inputs`, `double_submit`, `render`, `ProbeEnv`, `PROBE_NAMES`, `dispatcher`
- `argus.integrations.reach`: Reaching a page through the app (spec 6.6): the links a page offers, the route values they and the visited URL teach (store/route_values), a page that says it was not found, and opening a route by a link on the page above.
  - public: `MAX_LINKS`, `NOT_FOUND`, `redirect`, `arrival`, `declared`, `links`, `learn`, `not_found`, `checked_missing`, `by_link`
- `argus.integrations.recorder`: The flight recorder (spec section 8.4): a 15-second ring of requests, responses and console lines per browser context, flushed to the CAS with a screenshot when a monitor fires.
  - public: `WINDOW_MS`, `BODY_CAP`, `MAX_ENTRIES`, `TEXT_CAP`, `SECRET_HEADERS`, `Entry`, `Recorder`
- `argus.integrations.runtime`: Browser runtime supervision (spec section 8.3): per-Lease Sessions with locks, timeout and breaker, Pre-pass page checks, Bug reverification replay, session-backed `env check`, and Fixture seeding/teardown.
  - public: `BREAKER`, `COMMAND_S`, `PREPASS_PROBES`, `LeaseRefused`, `PageIntel`, `look_key`, `env_via`, `Settle`, `Verdict`, `AuthPort`, `RuntimeDriver`, `PoolDriver`, `BrowserRuntime`
- `argus.integrations.session`: The `browser` command handlers (spec section 8.3), transport-neutral: the daemon maps each command onto a method of a Session bound to the command's lease, and passes the returned text to the model.
  - public: `PageMonitor`, `ProbeRunner`, `Found`, `SETTLE_QUIET_MS`, `ACTION_TIMEOUT_MS`, `CHANGE_TOKENS`, `MAX_NOTE_LINES`, `MAX_BATCH`, `BATCH_OPS`, `batch_steps`, `SessionError`, `Collected`, `ActResult`, `Browser`, `LeaseBrowser`, `Session`
- `argus.integrations.snapshot`: What the model sees of a page (spec section 8.3): the ai-mode aria snapshot with element refs, a change report that compares two snapshots line by line with the refs stripped, and the rendering every browser output goes through: notes first, then the body, cleaned, masked, capped at 250 to 600 tokens (a snapshot: 1,200, its navigation and repeated rows folded first) with a count of what was cut, fenced as untrusted evidence, and booked in the token ledger as `browser_output`.
  - public: `MIN_TOKENS`, `MAX_TOKENS`, `SNAPSHOT_TOKENS`, `SNAPSHOT_TIMEOUT_MS`, `NO_CHANGE`, `CUT`, `MASKED_INPUTS`, `snapshot`, `password_values`, `hide_passwords`, `strip_refs`, `diff`, `fold`, `render`
- `argus.integrations.vault`: The vault (spec section 8.1): small secrets, such as an account's browser state, encrypted at rest.
  - public: `KEYFILE`, `HOSTS`, `MAX_HOSTS`, `VaultError`, `Vault`

### surface (level 3)

- `argus.surface.admin`: `admin setup`: guard_policy.json (0600, atomic), the Claude Code permission rules (printed; merged with --write-settings, which also lets argus out of the Bash sandbox; --sandbox turns that sandbox on) and, with `--grafana -`, the datasources.
  - public: `WHEELS`, `LOCAL_SETTINGS`, `CHECKOUT`, `settings_rules`, `merge_settings`, `sandbox_settings`, `jira_fields`, `apply_workspace`, `admin_setup`, `admin_doctor`
- `argus.surface.browser`: The daemon's browser CLI handlers (spec section 8.3).
  - public: `log`, `build_runtime`, `runtime_for`, `browser_goto`, `browser_snapshot`, `browser_click`, `browser_fill`, `browser_select`, `browser_press`, `browser_wait`, `browser_eval`, `browser_screenshot`, `browser_batch`, `probe`, `env_check`, `run_prepass`, `seed_setup`, `seed_verify_restore`, `seed_teardown`, `run_abort`, `bug_reverify`, `auth_login`, `auth_status`
- `argus.surface.cli`: `argus`, the thin client (spec section 12.2).
  - public: `DAEMON_ONLY`, `READS_STDIN`, `BODY_WORD`, `UNBOOKED`, `DAEMON_FORM`, `OPS`, `LOGIN_HINT`, `PKG`, `USAGE`, `EXAMPLES`, `daemon_only`, `reads_stdin`, `FILE_CAP`, `bodies`, `split`, `resolve`, `socket_path`, `private`, `head`, `about`, `usage`, `version`, `SANDBOXED`, `sandbox_state`, `ask`, `runtime_problem`, `main`
- `argus.surface.cmd_misc`: Code map, bugs and Jira, CI, navigation, feedback and store admin (spec section 12.3), on the no-daemon path: no asyncio, no playwright.
  - public: `DAY_MS`, `map_sync`, `map_impact`, `map_dossier`, `map_explain`, `bug_show`, `bug_search`, `bug_attach_logs`, `bug_update`, `bug_reconcile`, `bug_publish`, `ci_triage`, `nav_stats`, `feedback_analyze`, `admin_quota`, `admin_gc`, `admin_clean_diag`, `ping`
- `argus.surface.cmd_run`: The run ops without a browser (spec 12.3): env check, plan hydrate, run start / plan / claim-page / record-page / close / status / report / compile-spec, inbox.
  - public: `REFUSED`, `env_check`, `request_research`, `plan_hydrate`, `run_start`, `run_plan`, `run_claim_page`, `run_brief`, `run_record_page`, `run_close`, `run_status`, `run_report`, `run_compile_spec`, `inbox`
- `argus.surface.context`: What every command handler gets: the workspace (Ctx), its arguments (Args), and the failures that become exit codes.
  - public: `EXIT_OK`, `EXIT_FAILED`, `EXIT_USAGE`, `EXIT_UNAVAILABLE`, `EXIT_RELOAD`, `STORE_FILE`, `DISCOVERED`, `Failure`, `Refused`, `Usage`, `Unavailable`, `ticket_key`, `Reply`, `Args`, `BrowserLifecycle`, `over`, `Ctx`, `write_file`, `Handler`, `AsyncHandler`, `reply_for`, `books_tokens`, `book_cli_tokens`, `invoke`, `ainvoke`, `checked_base`
- `argus.surface.daemon`: argusd (spec section 12.1): one asyncio Unix-socket server per workspace that runs the OPS handlers for the thin client.
  - public: `MAX_FRAME`, `READ_S`, `LOCK_WAIT_S`, `Request`, `peer_uid`, `admin_daemon_stop`, `Daemon`, `main`
- `argus.surface.workspace`: Plan a Workspace change without importing the runtime.
  - public: `FORMAT`, `SETTINGS`, `digest`, `read`, `target`, `convert`, `HOOKS`, `runtime_files`, `fingerprint`, `previous_cli`, `mismatch`, `inspect_store`, `snapshot`, `Plan`, `plan`

### views (level 3)

- `argus.views.dossier`: `map dossier`: one page's dossier (what an explorer should know before it looks), and the app dossier, the dark features of every page as APP_DOSSIER.md.
  - public: `DOSSIER_TOKENS`, `MAX_DEPS`, `MAX_LOCATORS`, `page_dossier`, `app_dossier`
- `argus.views.explain`: `map explain`'s text (docs/EXPLAIN_SKILL_SPEC.md): the packet as compact sections with file:line anchors, in at most 1,000 estimated tokens.
  - public: `MAX_TOKENS`, `LINE`, `PART`, `TEXT`, `ROWS`, `SCALES`, `FENCE_TOKENS`, `render`
- `argus.views.inbox`: INBOX.md (`inbox`, spec 4.1): the tickets assigned in Jira, the open Runs with their next step, STAGED Drafts, open blocking questions, and the bug status changes this read of Jira made.
  - public: `not_found`, `warning`, `inbox`
- `argus.views.run`: Render Run summaries.
  - public: `ROWS`, `ended`, `status`, `env`, `reverified`, `paused`, `drift`, `recorded`, `claimed`, `left_out`, `sweep_calls`, `report_md`, `reported`, `written`
- `argus.views.setup`: Text for `admin setup`, `admin doctor` and `admin clean-diag`: the setup summary, the doctor report, the latency table (spec section 12.4) and CLEAN_DIAG.json.
  - public: `BENCH_ROWS`, `IN_PROGRESS`, `NO_SUGGESTION`, `CheckKind`, `auth_status`, `bench_table`, `clean_diag_text`, `cookie_hosts_text`, `doctor_check`, `doctor_report`, `expiry_text`, `first_auth_problem`, `grafana_stored`, `login_next`, `refused_hosts_text`, `session_text`, `setup_report`, `signed_in`
- `argus.views.tables`: Short tables for the code-map, bug, CI, navigation and store commands.
  - public: `BODY_TOKENS`, `MAPPER_TOKENS`, `MAPPER_TEXT`, `HEALTHY_SHARE`, `TABLE_ROWS`, `counts`, `unresolved`, `sync_report`, `map_status`, `resolved`, `impact_hits`, `top_pages`, `bug_hits`, `jira_hits`, `bug_list`, `bug_detail`, `signal_rows`, `preview`, `minted`, `ci_failures`, `nav_stats`, `quota`

### hooks (standard library only)

- `hooks/guard.py`: The argus guard (spec 11) for every hook event, via hooks/gate.sh; json, os, re, sys and time only (spec 12.4).
  - public: `Hit`, `Doc`, `PASS`, `field`, `emit`, `Policy`, `glob`, `split_host`, `host_allowed`, `rfc3339`, `lex`, `runs`, `parse`, `opt`, `safe_id`, `Call`, `main`
- `hooks/gate.sh`: Pre-gate for every argus hook (spec 11.1): no .argus/ at or above $PWD or $CLAUDE_PROJECT_DIR exits 0 at once,

## Imports between argus modules

| Module | Imports |
|---|---|
| `argus.codemap.csharp` | `argus.codemap.facts` |
| `argus.codemap.discover` | `argus.codemap.sources`, `argus.codemap.sync`, `argus.codemap.typescript`, `argus.core.config` |
| `argus.codemap.explain` | `argus.codemap.impact`, `argus.codemap.pwtest`, `argus.core.enums`, `argus.core.ids`, `argus.core.models`, `argus.store.bugs`, `argus.store.decisions`, `argus.store.navigation`, `argus.store.pages`, `argus.store.signals` |
| `argus.codemap.impact` | `argus.codemap.facts`, `argus.codemap.sources`, `argus.core.fingerprint`, `argus.core.models`, `argus.store.pages` |
| `argus.codemap.modules` | `argus.codemap.facts`, `argus.codemap.sources`, `argus.codemap.typescript`, `argus.core.config` |
| `argus.codemap.openapi` | `argus.codemap.facts` |
| `argus.codemap.outcomes` | `argus.codemap.typescript`, `argus.core.sanitize` |
| `argus.codemap.pwtest` | `argus.codemap.facts`, `argus.codemap.sources`, `argus.codemap.typescript`, `argus.core.enums`, `argus.core.models`, `argus.store.navigation`, `argus.store.pages`, `argus.store.route_values` |
| `argus.codemap.research` | `argus.codemap.facts`, `argus.codemap.impact`, `argus.codemap.outcomes`, `argus.codemap.sources`, `argus.codemap.sync`, `argus.core.config`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.sanitize`, `argus.store.db`, `argus.store.research` |
| `argus.codemap.sources` | `argus.store.fs` |
| `argus.codemap.sync` | `argus.codemap.csharp`, `argus.codemap.facts`, `argus.codemap.graphql`, `argus.codemap.impact`, `argus.codemap.modules`, `argus.codemap.openapi`, `argus.codemap.pwtest`, `argus.codemap.sources`, `argus.codemap.typescript`, `argus.core.allowlists`, `argus.core.config`, `argus.core.fingerprint`, `argus.core.models`, `argus.store.db`, `argus.store.pages` |
| `argus.codemap.typescript` | `argus.codemap.facts`, `argus.codemap.graphql`, `argus.core.config` |
| `argus.core.auth` | `argus.core.models` |
| `argus.core.config` | `argus.core.channels`, `argus.core.enums`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.subagents` |
| `argus.core.jsondoc` | `argus.core.models` |
| `argus.core.models` | `argus.core.enums`, `argus.core.fingerprint`, `argus.core.sanitize` |
| `argus.core.observability` | `argus.core.config`, `argus.core.models` |
| `argus.core.policy` | `argus.core.config`, `argus.core.observability` |
| `argus.engine.build_change` | `argus.core.enums`, `argus.core.models`, `argus.engine.decisions`, `argus.engine.fsm`, `argus.engine.obligations`, `argus.engine.ports`, `argus.store.db`, `argus.store.events`, `argus.store.research`, `argus.store.run_pages`, `argus.store.runs` |
| `argus.engine.ci_triage` | `argus.core.models`, `argus.core.sanitize`, `argus.store.events`, `argus.store.navigation` |
| `argus.engine.decisions` | `argus.core.enums`, `argus.core.models`, `argus.engine.obligations`, `argus.engine.ports`, `argus.store.bugs`, `argus.store.coverage`, `argus.store.db`, `argus.store.decisions`, `argus.store.events` |
| `argus.engine.feedback` | `argus.core.allowlists`, `argus.core.models`, `argus.store.events`, `argus.store.pages`, `argus.store.run_pages` |
| `argus.engine.fsm` | `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.build_change`, `argus.engine.decisions`, `argus.engine.obligations`, `argus.engine.ports`, `argus.store.bugs`, `argus.store.coverage`, `argus.store.db`, `argus.store.events`, `argus.store.fixtures`, `argus.store.research`, `argus.store.run_pages`, `argus.store.runs` |
| `argus.engine.hydrator` | `argus.core.enums`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.decisions`, `argus.engine.fsm`, `argus.engine.obligations`, `argus.engine.ports`, `argus.store.bugs`, `argus.store.cas`, `argus.store.db`, `argus.store.events`, `argus.store.pages`, `argus.store.research`, `argus.store.route_values`, `argus.store.runs` |
| `argus.engine.leases` | `argus.core.config`, `argus.core.enums`, `argus.core.models`, `argus.core.observability`, `argus.core.sanitize`, `argus.engine.build_change`, `argus.engine.decisions`, `argus.engine.fsm`, `argus.engine.hydrator`, `argus.engine.obligations`, `argus.engine.ports`, `argus.engine.triage`, `argus.store.bugs`, `argus.store.db`, `argus.store.events`, `argus.store.grafana`, `argus.store.navigation`, `argus.store.observed`, `argus.store.pages`, `argus.store.research`, `argus.store.route_values`, `argus.store.run_pages`, `argus.store.runs` |
| `argus.engine.obligations` | `argus.core.enums`, `argus.core.models`, `argus.engine.unverified`, `argus.store.coverage`, `argus.store.db`, `argus.store.events`, `argus.store.research`, `argus.store.run_pages` |
| `argus.engine.planner` | `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.decisions`, `argus.engine.fsm`, `argus.engine.hydrator`, `argus.engine.obligations`, `argus.engine.ports`, `argus.engine.unverified`, `argus.store.cas`, `argus.store.coverage`, `argus.store.db`, `argus.store.events`, `argus.store.pages`, `argus.store.research`, `argus.store.route_values`, `argus.store.run_pages`, `argus.store.runs` |
| `argus.engine.ports` | `argus.core.models` |
| `argus.engine.prepass` | `argus.core.enums`, `argus.core.models`, `argus.engine.build_change`, `argus.engine.decisions`, `argus.engine.fsm`, `argus.engine.hydrator`, `argus.engine.leases`, `argus.engine.obligations`, `argus.engine.ports`, `argus.engine.triage`, `argus.store.coverage`, `argus.store.db`, `argus.store.events`, `argus.store.navigation`, `argus.store.research`, `argus.store.run_pages`, `argus.store.runs` |
| `argus.engine.spec_compiler` | `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.ports`, `argus.store.cas`, `argus.store.navigation`, `argus.store.pages`, `argus.store.runs`, `argus.store.signals` |
| `argus.engine.summary` | `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.fsm`, `argus.engine.leases`, `argus.engine.obligations`, `argus.engine.ports`, `argus.engine.sweeps`, `argus.engine.triage`, `argus.engine.unverified`, `argus.store.bugs`, `argus.store.coverage`, `argus.store.db`, `argus.store.drafts`, `argus.store.events`, `argus.store.research`, `argus.store.route_values`, `argus.store.run_pages`, `argus.store.signals` |
| `argus.engine.sweeps` | `argus.core.config`, `argus.core.enums`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.observability`, `argus.engine.build_change`, `argus.engine.fsm`, `argus.engine.obligations`, `argus.engine.ports`, `argus.engine.triage`, `argus.engine.unverified`, `argus.store.coverage`, `argus.store.db`, `argus.store.events`, `argus.store.fixtures`, `argus.store.grafana`, `argus.store.run_pages`, `argus.store.runs` |
| `argus.engine.triage` | `argus.core.enums`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.observability`, `argus.core.sanitize`, `argus.engine.decisions`, `argus.engine.fsm`, `argus.engine.obligations`, `argus.engine.ports`, `argus.store.bugs`, `argus.store.db`, `argus.store.drafts`, `argus.store.events`, `argus.store.pages`, `argus.store.route_values`, `argus.store.run_pages`, `argus.store.runs` |
| `argus.engine.unverified` | `argus.core.observability` |
| `argus.integrations.audits` | `argus.core.enums`, `argus.core.fingerprint`, `argus.core.models`, `argus.store.cas`, `argus.store.signals`, `argus.store.write_queue` |
| `argus.integrations.auth` | `argus.core.auth`, `argus.core.config`, `argus.core.jsondoc`, `argus.core.sanitize`, `argus.integrations.browser_pool`, `argus.integrations.macros`, `argus.integrations.netlayer`, `argus.integrations.vault` |
| `argus.integrations.browser_pool` | `argus.core.config`, `argus.integrations.netlayer`, `argus.integrations.recorder`, `argus.store.fs` |
| `argus.integrations.env_seed` | `argus.core.config`, `argus.core.enums`, `argus.core.fingerprint`, `argus.core.ids`, `argus.core.jsondoc`, `argus.core.models`, `argus.integrations.browser_pool`, `argus.integrations.netlayer`, `argus.store.cas`, `argus.store.db`, `argus.store.events`, `argus.store.fixtures`, `argus.store.runs`, `argus.store.signals`, `argus.store.write_queue` |
| `argus.integrations.envcheck` | `argus.core.config`, `argus.core.jsondoc`, `argus.core.models` |
| `argus.integrations.jira` | `argus.core.config`, `argus.core.enums`, `argus.core.ids`, `argus.core.models`, `argus.store.approvals`, `argus.store.db`, `argus.store.drafts`, `argus.store.fs` |
| `argus.integrations.locators` | `argus.core.enums`, `argus.core.models`, `argus.store.events`, `argus.store.navigation`, `argus.store.signals`, `argus.store.write_queue` |
| `argus.integrations.lookup` | `argus.store.research` |
| `argus.integrations.macros` | `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.integrations.browser_pool`, `argus.integrations.locators`, `argus.integrations.netlayer`, `argus.integrations.reach`, `argus.store.events`, `argus.store.navigation`, `argus.store.pages`, `argus.store.route_values`, `argus.store.write_queue` |
| `argus.integrations.monitors` | `argus.core.enums`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.sanitize`, `argus.integrations.audits`, `argus.integrations.browser_pool`, `argus.integrations.locators`, `argus.integrations.netlayer`, `argus.store.cas`, `argus.store.db`, `argus.store.events`, `argus.store.observed`, `argus.store.pages`, `argus.store.route_values`, `argus.store.signals` |
| `argus.integrations.netlayer` | `argus.core.config`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.sanitize`, `argus.core.traceparent`, `argus.integrations.lookup`, `argus.store.cas`, `argus.store.db`, `argus.store.events`, `argus.store.pages`, `argus.store.signals`, `argus.store.write_queue` |
| `argus.integrations.page_check` | `argus.core.enums`, `argus.core.models`, `argus.integrations.audits`, `argus.integrations.browser_pool`, `argus.integrations.locators`, `argus.integrations.macros`, `argus.integrations.monitors`, `argus.integrations.netlayer`, `argus.integrations.probes`, `argus.integrations.reach`, `argus.store.cas`, `argus.store.navigation`, `argus.store.pages`, `argus.store.route_values`, `argus.store.write_queue` |
| `argus.integrations.probes` | `argus.core.enums`, `argus.core.fingerprint`, `argus.core.jsondoc`, `argus.core.models`, `argus.integrations.audits`, `argus.integrations.browser_pool`, `argus.integrations.env_seed`, `argus.integrations.locators`, `argus.integrations.macros`, `argus.integrations.monitors`, `argus.integrations.netlayer`, `argus.integrations.session`, `argus.store.db`, `argus.store.navigation` |
| `argus.integrations.reach` | `argus.integrations.browser_pool`, `argus.integrations.netlayer`, `argus.store.pages`, `argus.store.route_values`, `argus.store.write_queue` |
| `argus.integrations.recorder` | `argus.core.models`, `argus.core.sanitize`, `argus.integrations.netlayer`, `argus.store.cas`, `argus.store.db` |
| `argus.integrations.runtime` | `argus.core.auth`, `argus.core.config`, `argus.core.enums`, `argus.core.jsondoc`, `argus.core.models`, `argus.core.sanitize`, `argus.integrations.browser_pool`, `argus.integrations.env_seed`, `argus.integrations.envcheck`, `argus.integrations.macros`, `argus.integrations.monitors`, `argus.integrations.netlayer`, `argus.integrations.page_check`, `argus.integrations.probes`, `argus.integrations.session`, `argus.store.cas`, `argus.store.db`, `argus.store.events`, `argus.store.fixtures`, `argus.store.research`, `argus.store.run_pages`, `argus.store.runs`, `argus.store.write_queue` |
| `argus.integrations.session` | `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.integrations.browser_pool`, `argus.integrations.locators`, `argus.integrations.macros`, `argus.integrations.netlayer`, `argus.integrations.reach`, `argus.integrations.snapshot`, `argus.store.cas`, `argus.store.db`, `argus.store.navigation`, `argus.store.pages`, `argus.store.research`, `argus.store.route_values`, `argus.store.write_queue` |
| `argus.integrations.snapshot` | `argus.core.enums`, `argus.core.sanitize`, `argus.store.events` |
| `argus.integrations.vault` | `argus.core.config`, `argus.store.fs` |
| `argus.store.agents` | `argus.core.subagents`, `argus.store.fs` |
| `argus.store.approvals` | `argus.core.enums`, `argus.core.ids`, `argus.core.models`, `argus.core.policy`, `argus.store.db`, `argus.store.fs` |
| `argus.store.bugs` | `argus.core.enums`, `argus.core.fingerprint`, `argus.core.ids`, `argus.core.minhash`, `argus.core.models`, `argus.store.db`, `argus.store.pages` |
| `argus.store.cas` | `argus.core.fingerprint`, `argus.store.db`, `argus.store.fs` |
| `argus.store.coverage` | `argus.core.enums`, `argus.core.models`, `argus.store.db` |
| `argus.store.db` | `argus.store.preflight` |
| `argus.store.decisions` | `argus.core.models`, `argus.store.db` |
| `argus.store.drafts` | `argus.core.enums`, `argus.core.ids`, `argus.core.models`, `argus.store.db` |
| `argus.store.events` | `argus.core.enums`, `argus.core.models`, `argus.store.db` |
| `argus.store.fixtures` | `argus.core.enums`, `argus.core.models`, `argus.store.db` |
| `argus.store.grafana` | `argus.core.models`, `argus.store.db` |
| `argus.store.navigation` | `argus.core.models`, `argus.store.db`, `argus.store.research` |
| `argus.store.observed` | `argus.store.db`, `argus.store.research` |
| `argus.store.pages` | `argus.core.fingerprint`, `argus.core.models`, `argus.store.decisions`, `argus.store.research` |
| `argus.store.research` | `argus.core.fingerprint`, `argus.core.models`, `argus.store.fs` |
| `argus.store.route_values` | `argus.core.models`, `argus.store.db`, `argus.store.pages`, `argus.store.research` |
| `argus.store.run_pages` | `argus.core.enums`, `argus.core.ids`, `argus.core.models` |
| `argus.store.runs` | `argus.core.enums`, `argus.core.ids`, `argus.core.models`, `argus.store.db`, `argus.store.pages` |
| `argus.store.signals` | `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.store.db` |
| `argus.store.write_queue` | `argus.store.db` |
| `argus.surface.admin` | `argus.codemap.discover`, `argus.codemap.impact`, `argus.core.auth`, `argus.core.config`, `argus.core.models`, `argus.core.observability`, `argus.core.policy`, `argus.core.sandbox`, `argus.core.sanitize`, `argus.core.subagents`, `argus.integrations.vault`, `argus.store.agents`, `argus.store.bugs`, `argus.store.db`, `argus.store.fs`, `argus.store.grafana`, `argus.store.navigation`, `argus.store.pages`, `argus.surface.cli`, `argus.surface.context`, `argus.surface.workspace`, `argus.views.setup` |
| `argus.surface.browser` | `argus.codemap.impact`, `argus.core.config`, `argus.core.enums`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.fsm`, `argus.engine.hydrator`, `argus.engine.prepass`, `argus.engine.triage`, `argus.integrations.auth`, `argus.integrations.browser_pool`, `argus.integrations.netlayer`, `argus.integrations.runtime`, `argus.integrations.session`, `argus.store.pages`, `argus.store.runs`, `argus.surface.context`, `argus.views.run`, `argus.views.setup` |
| `argus.surface.cmd_misc` | `argus.codemap.explain`, `argus.codemap.impact`, `argus.codemap.research`, `argus.codemap.sync`, `argus.core.enums`, `argus.core.ids`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.ci_triage`, `argus.engine.feedback`, `argus.engine.hydrator`, `argus.engine.triage`, `argus.integrations.jira`, `argus.store.approvals`, `argus.store.bugs`, `argus.store.db`, `argus.store.drafts`, `argus.store.events`, `argus.store.navigation`, `argus.store.pages`, `argus.store.runs`, `argus.store.signals`, `argus.surface.context`, `argus.views.dossier`, `argus.views.explain`, `argus.views.inbox`, `argus.views.setup`, `argus.views.tables` |
| `argus.surface.cmd_run` | `argus.codemap.impact`, `argus.codemap.research`, `argus.core.config`, `argus.core.enums`, `argus.core.fingerprint`, `argus.core.ids`, `argus.core.models`, `argus.core.policy`, `argus.engine.build_change`, `argus.engine.decisions`, `argus.engine.fsm`, `argus.engine.hydrator`, `argus.engine.leases`, `argus.engine.planner`, `argus.engine.spec_compiler`, `argus.engine.summary`, `argus.engine.sweeps`, `argus.engine.triage`, `argus.engine.unverified`, `argus.integrations.envcheck`, `argus.integrations.jira`, `argus.integrations.vault`, `argus.store.bugs`, `argus.store.coverage`, `argus.store.db`, `argus.store.pages`, `argus.store.research`, `argus.store.runs`, `argus.surface.context`, `argus.views.inbox`, `argus.views.run` |
| `argus.surface.context` | `argus.core.config`, `argus.core.enums`, `argus.core.ids`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.hydrator`, `argus.engine.summary`, `argus.integrations.envcheck`, `argus.integrations.jira`, `argus.integrations.vault`, `argus.store.agents`, `argus.store.cas`, `argus.store.db`, `argus.store.events`, `argus.store.fs`, `argus.store.preflight`, `argus.surface.cli` |
| `argus.surface.daemon` | `argus.core.enums`, `argus.core.sanitize`, `argus.store.db`, `argus.store.events`, `argus.store.fixtures`, `argus.store.write_queue`, `argus.surface.cli`, `argus.surface.context` |
| `argus.surface.workspace` | `argus.codemap.sources`, `argus.core.channels`, `argus.core.subagents`, `argus.store.agents`, `argus.store.preflight` |
| `argus.views.dossier` | `argus.codemap.impact`, `argus.core.sanitize`, `argus.store.bugs`, `argus.store.decisions`, `argus.store.navigation`, `argus.store.pages`, `argus.store.signals` |
| `argus.views.explain` | `argus.codemap.explain`, `argus.core.fingerprint`, `argus.core.models`, `argus.core.sanitize` |
| `argus.views.inbox` | `argus.core.models`, `argus.core.sanitize`, `argus.engine.fsm`, `argus.store.drafts`, `argus.store.runs` |
| `argus.views.run` | `argus.core.config`, `argus.core.models`, `argus.core.observability`, `argus.core.sanitize`, `argus.engine.summary`, `argus.engine.unverified` |
| `argus.views.setup` | `argus.core.auth`, `argus.core.models`, `argus.core.policy` |
| `argus.views.tables` | `argus.codemap.impact`, `argus.codemap.sync`, `argus.core.models`, `argus.core.sanitize`, `argus.engine.ci_triage`, `argus.engine.triage`, `argus.store.approvals`, `argus.store.drafts`, `argus.store.events`, `argus.store.navigation`, `argus.store.pages`, `argus.store.signals` |

## Operations (`surface/cli.py` OPS)

| Op | Handler | Daemon only | Reads stdin | Body word | Unbooked | Daemon form |
|---|---|---|---|---|---|---|
| `admin clean-diag` | `argus.surface.cmd_misc:admin_clean_diag` |  |  |  | yes |  |
| `admin daemon-stop` | `argus.surface.daemon:admin_daemon_stop` | yes |  |  | yes |  |
| `admin doctor` | `argus.surface.admin:admin_doctor` |  |  |  | yes |  |
| `admin gc` | `argus.surface.cmd_misc:admin_gc` |  |  |  | yes |  |
| `admin quota` | `argus.surface.cmd_misc:admin_quota` |  |  |  | yes |  |
| `admin setup` | `argus.surface.admin:admin_setup` |  | yes |  | yes |  |
| `auth login` | `argus.surface.browser:auth_login` | yes |  |  |  |  |
| `auth status` | `argus.surface.browser:auth_status` | yes |  |  |  |  |
| `browser batch` | `argus.surface.browser:browser_batch` | yes | yes | yes | yes |  |
| `browser click` | `argus.surface.browser:browser_click` | yes |  |  | yes |  |
| `browser eval` | `argus.surface.browser:browser_eval` | yes |  |  | yes |  |
| `browser fill` | `argus.surface.browser:browser_fill` | yes |  |  | yes |  |
| `browser goto` | `argus.surface.browser:browser_goto` | yes |  |  | yes |  |
| `browser press` | `argus.surface.browser:browser_press` | yes |  |  | yes |  |
| `browser screenshot` | `argus.surface.browser:browser_screenshot` | yes |  |  | yes |  |
| `browser select` | `argus.surface.browser:browser_select` | yes |  |  | yes |  |
| `browser snapshot` | `argus.surface.browser:browser_snapshot` | yes |  |  | yes |  |
| `browser wait` | `argus.surface.browser:browser_wait` | yes |  |  | yes |  |
| `bug attach-logs` | `argus.surface.cmd_misc:bug_attach_logs` |  | yes | yes |  |  |
| `bug publish` | `argus.surface.cmd_misc:bug_publish` |  |  |  |  |  |
| `bug reconcile` | `argus.surface.cmd_misc:bug_reconcile` |  |  |  |  |  |
| `bug reverify` | `argus.surface.browser:bug_reverify` | yes |  |  |  |  |
| `bug search` | `argus.surface.cmd_misc:bug_search` |  |  |  |  |  |
| `bug show` | `argus.surface.cmd_misc:bug_show` |  |  |  |  |  |
| `bug update` | `argus.surface.cmd_misc:bug_update` |  |  |  |  |  |
| `ci triage` | `argus.surface.cmd_misc:ci_triage` |  | yes |  |  |  |
| `env check` | `argus.surface.cmd_run:env_check` |  |  |  |  | yes |
| `feedback analyze` | `argus.surface.cmd_misc:feedback_analyze` |  |  |  |  |  |
| `inbox` | `argus.surface.cmd_run:inbox` |  |  |  |  |  |
| `map dossier` | `argus.surface.cmd_misc:map_dossier` |  |  |  |  |  |
| `map explain` | `argus.surface.cmd_misc:map_explain` |  |  |  | yes |  |
| `map impact` | `argus.surface.cmd_misc:map_impact` |  |  |  |  |  |
| `map sync` | `argus.surface.cmd_misc:map_sync` |  | yes |  |  |  |
| `nav stats` | `argus.surface.cmd_misc:nav_stats` |  |  |  |  |  |
| `ping` | `argus.surface.cmd_misc:ping` |  |  |  | yes |  |
| `plan hydrate` | `argus.surface.cmd_run:plan_hydrate` |  | yes |  |  |  |
| `probe` | `argus.surface.browser:probe` | yes |  |  | yes |  |
| `run abort` | `argus.surface.browser:run_abort` | yes |  |  |  |  |
| `run brief` | `argus.surface.cmd_run:run_brief` |  |  |  | yes |  |
| `run claim-page` | `argus.surface.cmd_run:run_claim_page` |  |  |  | yes |  |
| `run close` | `argus.surface.cmd_run:run_close` |  | yes |  |  |  |
| `run compile-spec` | `argus.surface.cmd_run:run_compile_spec` |  |  |  |  |  |
| `run plan` | `argus.surface.cmd_run:run_plan` |  | yes |  |  |  |
| `run prepass` | `argus.surface.browser:run_prepass` | yes |  |  |  |  |
| `run record-page` | `argus.surface.cmd_run:run_record_page` |  |  |  |  |  |
| `run report` | `argus.surface.cmd_run:run_report` |  |  |  |  |  |
| `run start` | `argus.surface.cmd_run:run_start` |  |  |  |  |  |
| `run status` | `argus.surface.cmd_run:run_status` |  |  |  |  |  |
| `seed setup` | `argus.surface.browser:seed_setup` | yes |  |  |  |  |
| `seed teardown` | `argus.surface.browser:seed_teardown` | yes |  |  |  |  |
| `seed verify-restore` | `argus.surface.browser:seed_verify_restore` | yes |  |  |  |  |

## Hook events (`hooks/hooks.json`)

| Event | Matcher | Command | Timeout (s) |
|---|---|---|---|
| PreToolUse | `*` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/gate.sh"` | 10 |
| PostToolUse | `Bash\|Read\|mcp__.*` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/gate.sh"` | 10 |
| PostToolUseFailure | `Bash\|Read\|mcp__.*` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/gate.sh"` | 10 |
| PermissionDenied | `*` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/gate.sh"` | 10 |
| SubagentStop | `^(argus:)?argus-explorer$` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/gate.sh"` | 30 |
