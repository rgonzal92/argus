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
  prepass_started_ms INTEGER,               -- start of the window the backend sweep covers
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
  sensitive    INTEGER NOT NULL DEFAULT 0 CHECK(sensitive IN (0,1)),  -- replayed by probe_auth_matrix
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
