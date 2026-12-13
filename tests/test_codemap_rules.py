"""Per-rule match and miss counts of the code map (spec 9.2), for `admin clean-diag`: what each extractor counts,
how `map sync` keeps the counts per repo in meta, and that only integers under the allowed keys come out."""

import json
import shutil
import sqlite3
from pathlib import Path

from argus.codemap import csharp, openapi, sync, typescript
from argus.codemap.facts import rest_key, ver_wildcard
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
    assert _counts(counts, "component-def") == (2, 0)  # the anonymous default export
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
    assert _counts(counts, "cs-mediator") == (2, 0)  # Send(c): typed by the action's parameter `Cmd c`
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


def test_rest_key_reads_a_parameter_inside_a_segment() -> None:
    assert rest_key("get", "api/v{version:apiVersion}/Items/{id}") == "GET /api/v:p/items/:p"
    assert rest_key("GET", "/api/v${v}/items") == "GET /api/v:p/items"
    assert rest_key("GET", "/api/v1/items/:id?x=1") == "GET /api/v1/items/:p"
    assert ver_wildcard("GET /api/v1/items/:p") == "GET /api/v:p/items/:p"
    assert ver_wildcard("GET /api/v1") == "GET /api/v:p"
    assert ver_wildcard("GET /api/v1x/items") == "GET /api/v1x/items"


def test_nswag_builders_chained_across_lines_a_constructor_literal_and_append_format() -> None:
    src = """
public partial class ThingClient
{
    public async Task GetThingAsync(int id)
    {
        var urlBuilder_ = new System.Text.StringBuilder();
        urlBuilder_
            .Append("api/v1/things/")
            .Append(System.Uri.EscapeDataString(id.ToString()));
        using var request_ = new HttpRequestMessage { Method = new HttpMethod("get") };
    }
    public async Task ListAsync()
    {
        var b = new StringBuilder("api/things");
        using var request_ = new HttpRequestMessage { Method = HttpMethod.Get };
    }
    public async Task MoveAsync(int id)
    {
        var urlBuilder_ = new StringBuilder();
        urlBuilder_.AppendFormat(CultureInfo.InvariantCulture, "api/things/{0}/move", id);
        using var request_ = new HttpRequestMessage { Method = new HttpMethod("Post") };
    }
}
"""
    got = {n.name for n in csharp.extract(src, "ThingClient.g.cs", "svc:ThingClient.g.cs").nodes}
    assert got == {"GET /api/v1/things/:p", "GET /api/things", "POST /api/things/:p/move"}


def test_controller_routes_overrides_extra_verbs_and_client_calls() -> None:
    src = """
[ApiController]
[Route("api/v{version:apiVersion}/[Controller]")]
public class ItemsController : ControllerBase
{
    private readonly IStockClient _stock;
    private readonly HttpClient _http;
    [HttpGet("{id}")] public IActionResult Get(int id) => Ok(_stock.GetLevel(id));
    [HttpGet("~/api/raw")] public IActionResult Raw() => Ok(_http.GetAsync("x"));
    [HttpGet("/api/root")] public IActionResult Root() => Ok();
    [HttpPut("{id}")] [HttpPatch("{id}/[Action]")] public IActionResult Save(int id) => Ok();
}
[Route("~/api/legacy")]
public class LegacyController : ControllerBase
{
    [HttpGet] public IActionResult List() => Ok();
}
"""
    handlers = {n.name: n for n in csharp.extract(src, "Items.cs", "svc:Items.cs").nodes if n.kind == "handler"}
    rests = {k: (n.attrs["rest"], n.attrs.get("rest_extra")) for k, n in handlers.items()}
    assert rests == {
        "ItemsController.Get": ("GET /api/v:p/items/:p", None),
        "ItemsController.Raw": ("GET /api/raw", None),
        "ItemsController.Root": ("GET /api/root", None),
        "ItemsController.Save": ("PUT /api/v:p/items/:p", ["PATCH /api/v:p/items/:p/save"]),
        "LegacyController.List": ("GET /api/legacy", None),
    }
    assert handlers["ItemsController.Get"].refs == [("invokes", "?csclient:IStockClient.GetLevel", "")]  # soft
    assert handlers["ItemsController.Raw"].refs == []  # HttpClient itself is not a typed client


def test_hot_chocolate_qualified_attributes_graphql_name_and_ignore() -> None:
    src = """
[HotChocolate.Types.ExtendObjectType("Query")]
public class Catalog
{
    [GraphQLName("featured")] public Task<Item> GetTopItemAsync() => null;
    [GraphQLIgnore] public Task<Item> GetHiddenAsync() => null;
    public Task<Item> GetItemAsync() => null;
}
"""
    facts = csharp.extract(src, "Catalog.cs", "gw:Catalog.cs")
    fields = {n.name: n.attrs["graphql_field"] for n in facts.nodes if n.kind == "handler"}
    assert fields == {"Catalog.GetTopItemAsync": "featured", "Catalog.GetItemAsync": "item"}
    assert _counts(facts.counts, "cs-resolver") == (2, 0)


def test_fluent_chains_read_through_modifiers_nesting_and_child_validators() -> None:
    src = """
public class OrderValidator : AbstractValidator<Order>
{
    public OrderValidator()
    {
        RuleFor(x => x.Email)
            .Cascade(CascadeMode.Stop)
            .NotEmpty().WithMessage(string.Format("{0} is required", "Email"))
            .EmailAddress()
            .When(x => x.Contact != null);
        RuleFor(x => x.Address.Zip).Length(5, 10).WithErrorCode("zip");
        RuleFor(x => x.Card).CreditCard().Unless(x => x.Free);
        RuleForEach(x => x.Lines).NotNull();
        RuleFor(x => x.Address).SetValidator(new AddrValidator());
        RuleFor(x => x.Name).Must(Valid);
        RuleForEach(x => Compute(x)).NotEmpty();
    }
}
"""
    facts = csharp.extract(src, "Order.cs", "svc:Order.cs")
    (v,) = [n for n in facts.nodes if n.kind == "validator"]
    assert set(v.constraints) == {
        ("Email", "required", ""),
        ("Email", "type", "email"),
        ("Address.Zip", "min_length", "5"),
        ("Address.Zip", "max_length", "10"),
        ("Card", "type", "credit_card"),
        ("Lines", "required", ""),
    }
    assert v.refs == [("validates", "?validator:AddrValidator", "")]
    assert _counts(facts.counts, "cs-fluent") == (6, 2)  # Must(Valid); RuleForEach(x => Compute(x))


def test_a_send_outside_mediatr_is_not_a_mediator_miss() -> None:
    src = (
        "public class Pinger { public Task Ping() => httpClient.Send(req); public void Go() => bus.Send(msg); }\n"
        "public class ThingsController : ControllerBase {\n"
        "  [HttpPost] public IActionResult Create(Cmd c) { mediator.Send(c); return Ok(); }\n}\n"
    )
    assert _counts(csharp.extract(src, "P.cs", "svc:P.cs").counts, "cs-mediator") == (1, 0)
    with_mediatr = "using MediatR;\n" + src.replace("mediator.Send(c)", "_m.Send(c)")
    assert _counts(csharp.extract(with_mediatr, "P.cs", "svc:P.cs").counts, "cs-mediator") == (1, 2)


OPENAPI3 = {
    "openapi": "3.0.1",
    "servers": [{"url": "https://api.example.com"}],
    "paths": {
        "/api/v1/orders/{id}": {
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer", "minimum": 1}}],
            "get": {"operationId": "GetOrder"},
            "put": {
                "operationId": "UpdateOrder",
                "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Order"}}}},
            },
            "summary": "not an operation",
        },
        "/api/v1/orders": {
            "get": {"parameters": [{"name": "status", "in": "query", "schema": {"enum": ["open", "closed"]}}]},
        },
    },
    "components": {
        "schemas": {
            "Order": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 50, "pattern": "^[a-z]+$"},
                    "qty": {"type": "integer", "minimum": 0, "maximum": 100, "exclusiveMaximum": True},
                    "email": {"type": "string", "format": "email", "nullable": True},
                    "rate": {"type": "number", "exclusiveMinimum": 0},
                },
            }
        }
    },
}
SWAGGER2 = {
    "swagger": "2.0",
    "host": "api.example.com",
    "paths": {
        "/api/items": {
            "post": {
                "operationId": "CreateItem",
                "parameters": [
                    {"name": "body", "in": "body", "schema": {"$ref": "#/definitions/ItemInput"}},
                    {"name": "branch", "in": "query", "required": True, "type": "string", "maxLength": 8},
                ],
            }
        }
    },
    "definitions": {"ItemInput": {"required": ["title"], "properties": {"title": {"maxLength": 80}}}},
}


def _openapi(doc: object) -> dict[str, tuple[str, set[tuple[str, str, str]], list[tuple[str, str, str]], object]]:
    facts = openapi.extract(json.dumps(doc))
    return {n.name: (n.kind, set(n.constraints), n.refs, n.attrs.get("openapi_rest")) for n in facts.nodes}


def test_openapi_3_schemas_become_validators_and_operations_handlers() -> None:
    nodes = _openapi(OPENAPI3)
    assert nodes == {
        "openapi:Order": (
            "validator",
            {
                ("name", "required", ""),
                ("name", "min_length", "1"),
                ("name", "max_length", "50"),
                ("name", "regex", "^[a-z]+$"),
                ("qty", "min", "0"),
                ("qty", "max", "<100"),
                ("email", "type", "email"),
                ("email", "nullable", ""),
                ("rate", "min", ">0"),
            },
            [],
            None,
        ),
        "openapi:GetOrder": ("handler", {("id", "required", ""), ("id", "min", "1")}, [], "GET /api/v1/orders/:p"),
        "openapi:UpdateOrder": (
            "handler",
            {("id", "required", ""), ("id", "min", "1")},
            [("validates", "?validator:openapi:Order", "")],
            "PUT /api/v1/orders/:p",
        ),
        "openapi:GET /api/v1/orders": ("handler", {("status", "enum", "open|closed")}, [], "GET /api/v1/orders"),
    }
    counts = openapi.extract(json.dumps(OPENAPI3)).counts
    assert _counts(counts, "schema-openapi") == (4, 0) and set(counts) <= CLEAN_DIAG_KEYS


def test_swagger_2_body_parameters_and_definitions() -> None:
    assert _openapi(SWAGGER2) == {
        "openapi:ItemInput": ("validator", {("title", "required", ""), ("title", "max_length", "80")}, [], None),
        "openapi:CreateItem": (
            "handler",
            {("branch", "required", ""), ("branch", "max_length", "8")},
            [("validates", "?validator:openapi:ItemInput", "")],
            "POST /api/items",
        ),
    }


def test_a_bom_base_path_and_one_server_path_prefix_the_rest_key() -> None:
    swagger = {**SWAGGER2, "basePath": "/svc"}
    assert openapi.extract("\ufeff" + json.dumps(swagger)).nodes[1].attrs["openapi_rest"] == "POST /svc/api/items"
    one = {**SWAGGER2, "swagger": None, "openapi": "3.0.0", "servers": [{"url": "https://h.example.com/svc/"}]}
    assert openapi.extract(json.dumps(one)).nodes[1].attrs["openapi_rest"] == "POST /svc/api/items"
    two = {**one, "servers": [{"url": "https://a.example.com/x"}, {"url": "https://b.example.com/y"}]}
    assert openapi.extract(json.dumps(two)).nodes[1].attrs["openapi_rest"] == "POST /api/items"  # ambiguous: none


def test_json_that_is_not_an_openapi_document_gives_nothing() -> None:
    for text in ("{not json", "[]", '{"name": "x"}', '{"openapi": "3.0.0", "paths": []}', '"openapi"'):
        assert openapi.extract(text).nodes == [], text
    odd = {"openapi": "3.1.0", "paths": {"/x": {"get": "nope", "post": {"parameters": [7, {"in": "query"}]}}}}
    assert [n.name for n in openapi.extract(json.dumps(odd)).nodes] == ["openapi:POST /x"]


def test_only_openapi_and_swagger_json_files_are_read() -> None:
    for rel in ("docs/openapi.json", "api/swagger.v1.json", "Api/Swagger.JSON", "spec/orders.openapi.json"):
        assert openapi.is_openapi(rel), rel
    for rel in ("tsconfig.json", "package.json", "openapi-lock.json", "openapi.yaml", "openapi/types.ts"):
        assert not openapi.is_openapi(rel), rel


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
    for repo in REPOS:  # each source repo's root, without its build output
        shutil.copytree(TWIN / repo.root, tmp_path / repo.root, ignore=shutil.ignore_patterns("node_modules", "dist"))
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
    assert all(counts[f"rule.{r}.matches"] == 0 for r in ("store-zustand", "store-redux"))
    assert counts["rule.schema-zod.matches"] > 0  # the twin's forms validate with zod
    keys = {r[0] for r in conn.execute("SELECT key FROM meta WHERE key GLOB 'rule_counts:*'")}
    assert keys == {f"rule_counts:{r.id}" for r in REPOS}

    extra = tmp_path / "web" / "apps" / "main" / "src" / "Extra.tsx"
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


def test_data_annotations_become_constraints_of_a_validator_named_like_the_type() -> None:
    src = """
    public static class CreateItem {
      public record Command([Required] string Name, [property: Range(1, 200)] int Limit) : IRequest<int>;
    }
    public class ItemDto {
      [Required, StringLength(50, MinimumLength = 2)] public string Name { get; set; }
      [System.ComponentModel.DataAnnotations.EmailAddress] public string? Owner { get; set; }
      [RegularExpression("^[A-Z]+$")] [JsonPropertyName("code")] public string Code { get; set; }
      [Range(typeof(decimal), "1", "2")] public decimal Price { get; set; }
      public void Save([Required] string reason) { }
    }
    public class Plain { public string Name { get; set; } }
    """
    facts = csharp.extract(src, "Item.cs", "svc:Item.cs")
    got = {n.name: (n.attrs["target"], sorted(n.constraints)) for n in facts.nodes if n.kind == "validator"}
    assert got == {
        "CreateItem.Command": (
            "CreateItem.Command",
            [("Limit", "max", "200"), ("Limit", "min", "1"), ("Name", "required", "")],
        ),
        "ItemDto": (
            "ItemDto",
            [
                ("Code", "regex", "^[A-Z]+$"),
                ("Name", "max_length", "50"),
                ("Name", "min_length", "2"),
                ("Name", "required", ""),
                ("Owner", "type", "email"),
            ],
        ),
    }
    assert _counts(facts.counts, "cs-fluent") == (6, 1)


def test_an_operation_names_the_fields_every_2xx_reply_must_carry() -> None:
    item = {
        "required": ["id", "name", "note"],
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "note": {"nullable": True}},
    }
    ok = {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}}}
    inline = {"schema": {"required": ["count"], "properties": {"count": {"type": "integer"}}}}  # Swagger 2 form
    doc = {
        "openapi": "3.0.1",
        "components": {"schemas": {"Item": item}},
        "paths": {
            "/api/items/{id}": {
                "get": {"operationId": "GetItem", "responses": {"200": ok, "404": inline}},
                "delete": {"responses": {"204": {"description": "gone"}}},
            },
            "/api/items/count": {"get": {"responses": {200: inline}}},
        },
    }
    got = {
        n.name: n.attrs.get("response_required") for n in openapi.extract(json.dumps(doc)).nodes if n.kind == "handler"
    }
    assert got == {
        "openapi:GetItem": {"200": ["id", "name"]},
        "openapi:DELETE /api/items/:p": None,
        "openapi:GET /api/items/count": {"200": ["count"]},
    }


def test_send_of_a_variable_is_typed_by_its_parameter_or_its_new() -> None:
    src = """
    [Route("api/items")]
    public class ItemsController : ControllerBase {
      [HttpPost] public Task Create(CreateItem.Command command) => _mediator.Send(command);
      [HttpPut("{id}")] public Task Update(string id) {
        var request = new UpdateItem.Command(id);
        return _mediator.Send(request, ct);
      }
      [HttpDelete("{id}")] public Task Delete(string id) => _mediator.Send(unknown);
    }
    """
    handlers = {n.name: n.refs for n in csharp.extract(src, "Items.cs", "svc:Items.cs").nodes if n.kind == "handler"}
    assert ("invokes", "cmd:CreateItem.Command", "") in handlers["ItemsController.Create"]
    assert ("invokes", "cmd:UpdateItem.Command", "") in handlers["ItemsController.Update"]
    assert not [r for r in handlers["ItemsController.Delete"] if r[0] == "invokes"]


def test_sync_persists_each_extractors_nodes_and_rules(tmp_path: Path) -> None:
    doc = {
        "openapi": "3.0.0",
        "paths": {},
        "components": {
            "schemas": {"Draft": {"type": "object", "properties": {"name": {"type": "string", "maxLength": 8}}}}
        },
    }
    inputs = {
        "Form.tsx": "export function Form(){return <form/>}",
        "api.cs": CS,
        "query.graphql": "input Filter { name: String! }",
        "openapi.json": json.dumps(doc),
        "form.spec.ts": "import {test} from '@playwright/test'; "
        "test('opens', async ({ page }) => { await page.goto('/form'); });",
    }
    root = tmp_path / "suite"
    root.mkdir()
    for file, text in inputs.items():
        (root / file).write_text(text)
    conn = db.connect(tmp_path / "contract.db")
    sync.sync(conn, [RepoConfig(id="suite", root="suite", role="tests")], tmp_path, NAMES)
    nodes = {tuple(row) for row in conn.execute("SELECT rel_path,kind FROM code_nodes")}
    assert {
        ("Form.tsx", "component"),
        ("api.cs", "validator"),
        ("query.graphql", "validator"),
        ("openapi.json", "validator"),
        ("form.spec.ts", "e2e_test"),
    } <= nodes
    rows = {
        tuple(row)
        for row in conn.execute("SELECT rel_path,field,rule FROM code_nodes JOIN schema_constraints USING(node_id)")
    }
    assert {("query.graphql", "name", "required"), ("openapi.json", "name", "max_length")} <= rows
    assert any(path == "api.cs" for path, _, _ in rows)
    conn.close()


def test_static_routes_require_resolved_parents_and_router_reachability(tmp_path: Path) -> None:
    (tmp_path / "App.tsx").write_text("""
const root='/orders';
const paths={details:'details'};
const Page=()=> <p>Ok</p>;
export const widget=[{path:'/unused',element:<Page/>}];
const items=[{path:root+'/list',Component:Page}];
useRoutes(items);
const app=<Routes>
<Route path={root}><Route path={paths.details} element={<Page/>}/></Route>
<Route path={dynamic()}><Route path="wrong" element={<Page/>}/></Route>
</Routes>;
""")
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, [RepoConfig(id="web", role="frontend", root=".")], tmp_path)
    assert {r[0] for r in conn.execute("SELECT route_pattern FROM pages")} == {
        "/orders",
        "/orders/details",
        "/orders/list",
    }
