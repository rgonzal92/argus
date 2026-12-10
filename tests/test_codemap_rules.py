"""Per-rule match and miss counts of the code map (spec 9.2), for `admin clean-diag`: what each extractor counts,
how `map sync` keeps the counts per repo in meta, and that only integers under the allowed keys come out."""

import shutil
import sqlite3
from pathlib import Path

from argus.codemap import csharp, sync, typescript
from argus.core.allowlists import CLEAN_DIAG_KEYS, RULE_NAMES
from argus.core.config import CodemapNames, RepoConfig, parse_config
from argus.store import db
from conftest import ROOT

TWIN = ROOT / "tests" / "synthetic_twin"
CONFIG = parse_config((TWIN / "config.toml").read_text())
NAMES = CONFIG.codemap.names
REPOS = list(CONFIG.source_repos)

TSX = """
import { lazy } from 'react';
import { Badge } from './Badge';
const Lazy = lazy(() => import('./Lazy'));
const Broken = lazy(() => import(name));
export function Page() {
  const [params] = useSearchParams();
  const q = params.get('q');
  const r = params.get(key);
  localStorage.getItem('k');
  localStorage.getItem(k2);
  fetch('/api/x');
  fetch(url);
  useQuery(QUERY);
  useQuery(gql`query { a }`);
  return <div><Badge /><Unknown /></div>;
}
export const routes = [
  { path: '/a', element: <Page /> },
  { path: P, element: <Page /> },
  { path: '/lazy', element: <Lazy /> },
];
export default () => <p />;
"""

CS = """
[Route("api/things")]
public class ThingsController : ControllerBase
{
    [HttpGet] public IActionResult List() { mediator.Send(new ListThings()); return Ok(); }
    public IActionResult Helper() => Ok();
    [HttpPost] public IActionResult Create(Cmd c) { mediator.Send(c); return Ok(); }
}
public class ThingValidator : AbstractValidator<Cmd>
{
    public ThingValidator()
    {
        RuleFor(x => x.Name).NotEmpty().Must(Valid);
        RuleFor(x => Compute(x)).NotEmpty();
    }
}
public class ThingClient
{
    public Task Get() => _http.GetAsync("/api/things");
    public Task Fetch(string u) => _http.GetAsync(u);
}
"""


def _counts(counts: dict[str, int], rule: str) -> tuple[int, int]:
    return counts.get(f"rule.{rule}.matches", 0), counts.get(f"rule.{rule}.missed", 0)


def test_typescript_counts_each_match_and_each_trigger_it_could_not_read() -> None:
    ctx = typescript.TsContext(repo_id="web", root="/nowhere", names=CodemapNames())
    counts = typescript.extract(TSX, "src/Page.tsx", ctx).counts
    assert _counts(counts, "import") == (3, 1)  # react, ./Badge, ./Lazy; import(name)
    assert _counts(counts, "route-lazy") == (1, 1)
    assert _counts(counts, "route-object") == (2, 1)  # path: P
    assert _counts(counts, "component-def") == (1, 1)  # the anonymous default export
    assert _counts(counts, "component-use") == (1, 1)  # <Unknown /> is neither imported nor declared
    assert _counts(counts, "query-param") == (1, 1)
    assert _counts(counts, "storage-key") == (1, 1)
    assert _counts(counts, "rest-call") == (1, 1)
    assert _counts(counts, "gql-hook") == (1, 1)  # an inline document is not an identifier
    assert set(counts) <= CLEAN_DIAG_KEYS


def test_jsx_routes_and_their_nesting() -> None:
    src = """
import { Home } from './Home';
export const App = () => (
  <Routes>
    <Route path="/a" element={<Home />}>
      <Route path="b" element={<Home />} />
    </Route>
    <Route path={X} element={<Home />}>
      <Route path="c" element={<Home />} />
    </Route>
    <Route path="/d" element={<Nowhere />} />
  </Routes>
);
"""
    counts = typescript.extract(src, "src/App.tsx", typescript.TsContext(repo_id="web", root="/nowhere")).counts
    assert _counts(counts, "route-jsx") == (3, 2)  # path={X}; <Nowhere /> names nothing in scope
    assert _counts(counts, "route-nesting") == (2, 1)  # /a/b and c render in their parents; c's parent path is X


def test_csharp_counts_each_match_and_each_trigger_it_could_not_read() -> None:
    counts = csharp.extract(CS, "Things.cs", "svc:Things.cs").counts
    assert _counts(counts, "cs-controller") == (2, 1)  # Helper is public with no verb attribute
    assert _counts(counts, "cs-mediator") == (1, 1)  # Send(c): no command type to follow
    assert _counts(counts, "cs-fluent") == (1, 2)  # Must is not in the catalog; Compute(x) is not a member
    assert _counts(counts, "cs-rest-client") == (1, 1)
    assert set(counts) <= CLEAN_DIAG_KEYS


def test_a_request_message_the_client_builds_is_a_cs_rest_client_match_or_miss() -> None:
    src = """
public partial class ThingClient
{
    public async Task<Thing> GetThingAsync(int id, CancellationToken ct)
    {
        using var request_ = new HttpRequestMessage();
        request_.Method = new HttpMethod("PATCH");
        var urlBuilder_ = new System.Text.StringBuilder();
        urlBuilder_.Append("api/things/").Append(id).Append("/state");
        return await Send(request_, urlBuilder_, ct);
    }
    public Task Move(string path)
    {
        var b = new StringBuilder();
        b.Append(path);
        return _http.SendAsync(new HttpRequestMessage { Method = HttpMethod.Put });
    }
    public Task Ping() => _http.SendAsync(new HttpRequestMessage(HttpMethod.Head, "api/ping"));
    public Task Plain() => _http.SendAsync(request);
    public virtual async Task PurgeAsync(string tenant)
    {
        var urlBuilder_ = new System.Text.StringBuilder();
        if (!string.IsNullOrEmpty(_baseUrl)) urlBuilder_.Append(_baseUrl);
        urlBuilder_.Append(System.Uri.EscapeDataString(ConvertToString(tenant, CultureInfo.InvariantCulture)));
        urlBuilder_.Append("/things");
        using var request_ = new HttpRequestMessage { Method = new HttpMethod("DELETE") };
        await client_.SendAsync(request_);
    }
    public Task<Thing> GetAsync(int id) => GetAsync(id, CancellationToken.None);
}
"""
    facts = csharp.extract(src, "ThingClient.g.cs", "svc:ThingClient.g.cs")
    nodes = {(n.name, tuple(n.attrs["cs_method"])) for n in facts.nodes}
    assert nodes == {
        ("PATCH /api/things/:p/state", ("ThingClient.GetThing",)),
        ("DELETE /:p/things", ("ThingClient.Purge",)),  # the base URL is no part of the path; a parameter is
    }
    assert _counts(facts.counts, "cs-rest-client") == (2, 2)  # Move: no literal path; Ping: HEAD is not read


def test_graphql_files_count_documents_and_inputs() -> None:
    facts = sync._graphql_facts("query Q { a }\nquery { b }\ninput In { x: Int! }\n")
    assert _counts(facts.counts, "gql-document") == (1, 1)
    assert _counts(facts.counts, "gql-input") == (1, 0)


def test_graphql_bodyless_extensions_do_not_swallow_following_inputs() -> None:
    sdl = (
        'extend scalar DateTime @specifiedBy(url: "https://example.com")\n'
        "extend union SearchResult = Item | Member\n"
        'extend schema @link(url: "https://example.com/fed")\n'
        "enum Status { OPEN }\n"
        "extend enum Status { CLOSED }\n"
        "input FilterInput { status: Status! }\n"
    )
    facts = sync._graphql_facts(sdl)
    assert [(n.kind, n.name, n.constraints) for n in facts.nodes] == [
        ("validator", "FilterInput", [("status", "required", ""), ("status", "enum", "OPEN|CLOSED")]),
    ]


def test_typescript_reads_call_style_flag_accessors() -> None:
    src = """
export function Banner() {
  const on = useFeatureFlag('dark_mode');
  const dyn = useFeatureFlag(flagName);
  const prop = useFeatureFlag().betaBanner;
  return <div>{on}{dyn}{prop}</div>;
}
"""
    ctx = typescript.TsContext(repo_id="web", root="/nowhere", names=CodemapNames(flag_accessors=("useFeatureFlag",)))
    facts = typescript.extract(src, "src/Banner.tsx", ctx)
    assert {n.name for n in facts.nodes if n.kind == "flag"} == {"dark_mode", "betaBanner"}
    assert _counts(facts.counts, "flag-read") == (2, 1)


def _copy(tmp_path: Path) -> sqlite3.Connection:
    shutil.copytree(TWIN / "src", tmp_path / "src")
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, REPOS, tmp_path, NAMES)
    return conn


def test_sync_keeps_the_counts_per_repo_and_rule_counts_sums_them(tmp_path: Path) -> None:
    conn = _copy(tmp_path)
    counts = sync.rule_counts(conn)
    assert set(counts) == {f"rule.{r}.{c}" for r in RULE_NAMES for c in ("matches", "missed")}
    assert set(counts) <= CLEAN_DIAG_KEYS and all(type(v) is int for v in counts.values())
    for rule in ("route-jsx", "route-object", "component-def", "component-use", "import", "gql-document"):
        assert counts[f"rule.{rule}.matches"] > 0, rule
    for rule in ("cs-resolver", "cs-controller", "cs-rest-client", "cs-mediator", "cs-fluent", "gql-input"):
        assert counts[f"rule.{rule}.matches"] > 0, rule
    assert all(counts[f"rule.{r}.matches"] == 0 for r in ("store-zustand", "store-redux", "schema-zod"))
    keys = {r[0] for r in conn.execute("SELECT key FROM meta WHERE key GLOB 'rule_counts:*'")}
    assert keys == {f"rule_counts:{r.id}" for r in REPOS}

    extra = tmp_path / "src" / "web" / "src" / "Extra.tsx"
    extra.write_text("export function Extra() { fetch(url); return <p />; }\n")
    sync.sync(conn, REPOS, tmp_path, NAMES)
    after = sync.rule_counts(conn)
    assert after["rule.rest-call.missed"] == counts["rule.rest-call.missed"] + 1
    assert after["rule.component-def.matches"] == counts["rule.component-def.matches"] + 1
    extra.unlink()
    sync.sync(conn, REPOS, tmp_path, NAMES)
    assert sync.rule_counts(conn) == counts

    web = [r for r in REPOS if r.id == "web"]
    sync.sync(conn, web, tmp_path, NAMES)  # the other repos are dropped from the config: their counts go
    assert {r[0] for r in conn.execute("SELECT key FROM meta WHERE key GLOB 'rule_counts:*'")} == {"rule_counts:web"}
    conn.close()


def test_rule_counts_of_an_empty_map_are_zero(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "s.db")
    assert set(sync.rule_counts(conn).values()) == {0}
    sync.sync(conn, [RepoConfig(id="empty", root="nothing-here", role="frontend")], tmp_path, NAMES)
    assert set(sync.rule_counts(conn).values()) == {0}
    conn.close()
