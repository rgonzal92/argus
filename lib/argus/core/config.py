"""Workspace configuration, parsed from the text of `.argus/config.toml`, and the network sections of
`guard_policy.json` (spec section 11.3). Reading either file is the caller's job."""

import re
import time
import tomllib
from collections.abc import Callable
from typing import Any, Literal, Protocol
from urllib.parse import unquote, urlsplit

import msgspec

from argus.core import subagents
from argus.core.channels import CHANNELS as CHANNELS
from argus.core.channels import Channel as Channel
from argus.core.channels import channel_installed as channel_installed
from argus.core.channels import find_channel as find_channel
from argus.core.enums import BudgetMode
from argus.core.fingerprint import content_hash
from argus.core.models import JsonValue, Struct, encode_json

HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"})
SESSION = "login"  # single encrypted session in this Workspace
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]+")
_SERVER = re.compile(r"[A-Za-z0-9_-]+")
_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FIELD_ID = re.compile(r"customfield_[0-9]+|[a-z][a-zA-Z]*")  # a custom field's id, or a system one: 'fixVersions'


def _split_host(text: str) -> tuple[str, int | None]:
    """'host', 'host:port' or '[v6]:port', with any user info dropped. Raises ValueError when malformed."""
    parts = urlsplit("//" + text)
    host = (parts.hostname or "").rstrip(".")
    port = parts.port  # raises ValueError for a port that is not a number in range
    if not host or parts.path or parts.query or parts.fragment:
        raise ValueError(f"not a host or host:port: {text!r}")
    return host, port


def host_allowed(entry: str, netloc: str) -> bool:
    """Does a staging_hosts or auth_hosts entry admit a URL's netloc? Hosts compare case-insensitively and
    exactly (no implied subdomains). An entry without a port admits any port; one with a port admits only it.
    Anything malformed is refused."""
    try:
        want_host, want_port = _split_host(entry)
        host, port = _split_host(netloc)
    except ValueError:
        return False
    return "@" not in entry and host == want_host and (want_port is None or port == want_port)


def ambiguous_url(url: str) -> bool:
    """Could the browser's WHATWG parser read this URL differently from urlsplit? True for a control character, a
    backslash before the query (the browser reads it as '/'), or a '.' or '..' path segment, literal or
    percent-encoded (the browser resolves it away). Such a URL is refused rather than interpreted."""
    if _CONTROL.search(url) or "\\" in url.partition("#")[0].partition("?")[0]:
        return True
    return any(s in (".", "..") for s in re.split(r"[/\\]", unquote(urlsplit(url).path)))


def _check_hosts(field: str, entries: tuple[str, ...]) -> None:
    for e in entries:
        if not host_allowed(e, e):  # an entry is well formed when it admits itself
            raise ValueError(f"{field}: {e!r} is not a host or host:port")


def _check_origins(field: str, origins: tuple[str, ...]) -> None:
    """Each an unambiguous 'http(s)://host[:port]', with nothing after it but an optional '/'."""
    for o in origins:
        parts = urlsplit(o)
        if (
            parts.scheme not in ("http", "https")
            or not host_allowed(parts.netloc, parts.netloc)
            or parts.path not in ("", "/")
            or "?" in o
            or "#" in o
            or ambiguous_url(o)
        ):
            raise ValueError(f"{field}: {o!r} is not an origin")


def _check_url(field: str, url: str, staging_hosts: tuple[str, ...]) -> None:
    """An absolute, unambiguous http(s) URL whose host a staging_hosts entry admits."""
    if ambiguous_url(url):
        raise ValueError(f"{field}: {url!r} is ambiguous (a backslash, control character or dot segment)")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{field}: {url!r} is not an http(s) URL")
    if not any(host_allowed(e, parts.netloc) for e in staging_hosts):
        raise ValueError(f"{field}: {parts.netloc!r} is not in app.staging_hosts")


class RepoConfig(Struct, frozen=True):
    id: str
    root: str
    role: Literal["frontend", "backend", "tests", "other"]
    service_name: str | None = None


class Redirect(Struct, frozen=True):
    source: str
    destination: str


class AppConfig(Struct, frozen=True):
    # 'host' or 'host:port' (see host_allowed). Unset: base_url's host and those of auth.origins (see _derive).
    staging_hosts: tuple[str, ...]
    auth_hosts: tuple[str, ...] | None = None  # unset: learned at `auth login`; set (even []): exactly these
    # First-party API origins: trace capture and fault injection apply here only. Unset: every origin on a staging host.
    api_origins: tuple[str, ...] | None = None
    base_url: str = ""  # where routes are opened, e.g. 'https://app.staging.example.com'
    ignore_noise: tuple[str, ...] = ()  # '/path-glob' or 'METHOD /path-glob': background calls no page waits on
    qa_tenant_id: str | None = None
    expected_redirects: tuple[Redirect, ...] = ()
    # values for a route's ':name' parts (see sample_path): name = "value", or '/a/route/:pattern' = its own table
    route_params: dict[str, str | dict[str, str]] = msgspec.field(default_factory=dict)
    telemetry_hosts: tuple[str, ...] = ()

    def check_telemetry(self, protected: tuple[str, ...]) -> None:
        for host in self.telemetry_hosts:
            if any(host_allowed(host, p) or host_allowed(p, host) for p in protected):
                raise ValueError("app.telemetry_hosts must exclude staging, API and sign-in hosts")

    def __post_init__(self) -> None:
        if self.qa_tenant_id is not None and not self.qa_tenant_id.strip():
            raise ValueError("app.qa_tenant_id must be nonempty")
        for pair in self.expected_redirects:
            for path in (pair.source, pair.destination):
                if not path.startswith("/") or "//" in path or set(path) & set("*?#:") or ambiguous_url(path):
                    raise ValueError("app.expected_redirects requires exact local paths")
        _check_hosts("app.staging_hosts", self.staging_hosts)
        _check_hosts("app.auth_hosts", self.auth_hosts or ())
        _check_origins("app.api_origins", self.api_origins or ())
        _check_hosts("app.telemetry_hosts", self.telemetry_hosts)
        for host in self.telemetry_hosts:
            if not re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?::[0-9]+)?", host, re.I | re.ASCII
            ):
                raise ValueError("app.telemetry_hosts needs exact host names")
        self.check_telemetry(
            (*self.staging_hosts, *(self.auth_hosts or ()), *(urlsplit(o).netloc for o in self.api_origins or ()))
        )
        for e in self.ignore_noise:
            verb, _, path = e.rpartition(" ")
            if _CONTROL.search(e) or not path.startswith("/") or verb.upper() not in {"", "*", *HTTP_METHODS}:
                raise ValueError(f"app.ignore_noise: {e!r} is not '/path-glob' or 'METHOD /path-glob'")
        if self.base_url:
            _check_url("app.base_url", self.base_url, self.staging_hosts)
        if bad := [  # the error names the key, never the value (it may be a record id)
            k
            for k, v in self.route_params.items()
            for s in (v.values() if isinstance(v, dict) else (v,))
            if isinstance(v, dict) != k.startswith("/") or not s or {*"/?#"} & {*s} or ambiguous_url(f"/{s}")
        ]:
            raise ValueError(f"app.route_params: {bad[0]!r} needs one path segment for each name, a route its table")


class AuthConfig(Struct, frozen=True):
    origins: tuple[str, ...] = ()  # signed into at `auth login`, each checked by `auth status`; unset: base_url's
    # Unset: an origin is signed in when the browser loads it without landing on a sign-in page. Set: a
    # cheap authenticated request made on each origin instead, read with check_method, check_body, check_expect.
    check_path: str = ""
    check_method: Literal["GET", "POST"] = "GET"
    check_body: str = ""  # sent with a POST check, e.g. a read-only GraphQL query as JSON
    # What a 2xx check reply must hold to count as signed in: a dotted key with a value in a JSON body, else text.
    check_expect: str = ""
    keep_warm_hours: int = 10  # the daemon keeps the browser warm this long after its last sign-in or use

    def __post_init__(self) -> None:
        if self.check_path:
            _check_path("auth.check_path", self.check_path)
        if self.check_body and self.check_method != "POST":
            raise ValueError("auth.check_body: only a POST check sends a body (set check_method = 'POST')")
        if self.check_expect != self.check_expect.strip():
            raise ValueError("auth.check_expect: must not be blank or start or end with a space")
        if not 1 <= self.keep_warm_hours <= 24:
            raise ValueError("auth.keep_warm_hours: must be 1 to 24")
        _check_origins("auth.origins", self.origins)


class SeedCall(Struct, frozen=True):
    method: str
    url: str  # a path on app.base_url, or an absolute URL on a staging host
    body: JsonValue = None  # JSON request body; none when absent

    def __post_init__(self) -> None:
        if self.method not in HTTP_METHODS:
            raise ValueError(f"seed.recipes: method {self.method!r} is not an upper-case HTTP method")
        if not self.url or ambiguous_url(self.url):
            raise ValueError(f"seed.recipes: url {self.url!r} is empty or ambiguous")


class SeedRecipe(Struct, frozen=True):
    """How to create one kind of fixture and remove it again (spec section 8.6). App-specific: it lives in the
    untracked `.argus/config.toml` only."""

    kind: str  # fixtures_ledger.kind, e.g. 'item'
    create: SeedCall
    id_path: str  # dotted path to the new record's id in the create response's JSON, e.g. 'data.createItem.id'
    teardown: SeedCall  # '{id}' in its url or body is replaced by the created id
    warm_route: str = ""  # a route to open before creating, so the session is fresh
    created_by: tuple[str, ...] = ()  # operation names or 'METHOD /path' that create this kind from the UI
    stands_in_for: tuple[str, ...] = ()  # operation names or 'METHOD /path' a write probe may aim at this record
    bind_var: str = ""  # body key holding the created id, e.g. 'itemId'

    def __post_init__(self) -> None:
        if not self.kind:
            raise ValueError("seed.recipes: kind is empty")
        if not self.id_path or "" in self.id_path.split("."):
            raise ValueError(f"seed.recipes[{self.kind}]: id_path must be a dotted path such as 'data.x.id'")
        if "{id}" not in self.teardown.url and b"{id}" not in encode_json(self.teardown.body):
            raise ValueError(f"seed.recipes[{self.kind}]: teardown must name the record with '{{id}}'")


class RestoreRecipe(Struct, frozen=True):
    """How to probe a designated record that cannot be created: read a baseline, let the probe change the record,
    write the baseline back (spec section 8.6). App-specific: it lives in the untracked `.argus/config.toml` only."""

    kind: str  # fixtures_ledger.kind of the restore row
    target_id: str  # the designated test record; '{id}' in read and restore
    read: SeedCall  # GET or POST that returns the record
    baseline_path: str  # dotted path to the baseline in the read response's JSON ('.': all of it)
    restore: SeedCall  # a JSON object body writing each field back: '"maxLoans": "{baseline.maxLoans}"'
    tenant: str = ""  # the tenant the record belongs to; one of seed.allowed_tenants when that is set
    warm_route: str = ""
    stands_in_for: tuple[str, ...] = ()  # operation names or 'METHOD /path' a write probe may aim at this record
    bind_var: str = ""  # body key holding the record's id, e.g. 'itemId'

    def __post_init__(self) -> None:
        where = f"seed.restores[{self.kind}]"
        if not self.kind or not self.target_id or _CONTROL.search(self.target_id + self.tenant):
            raise ValueError(f"{where}: kind and target_id are required, without control characters")
        if self.read.method not in ("GET", "POST"):
            raise ValueError(f"{where}: read must be a GET or POST")
        if not self.baseline_path or (self.baseline_path != "." and "" in self.baseline_path.split(".")):
            raise ValueError(f"{where}: baseline_path must be '.' or a dotted path such as 'data.item'")
        body = encode_json(self.restore.body)  # per field, so a probe knows which fields the restore undoes
        if (
            not isinstance(self.restore.body, dict)
            or b"{baseline." not in body
            or b"{baseline}" in body
            or "{baseline" in self.restore.url
        ):
            raise ValueError(f"{where}: restore must write each field back in its body ('{{baseline.<path>}}')")
        if not self.stands_in_for:
            raise ValueError(f"{where}: stands_in_for names the calls a probe may aim at the record")


class SeedConfig(Struct, frozen=True):
    allowed_tenants: tuple[str, ...] = ()  # when set, write probes run only in a Run of one of these tenants
    recipes: tuple[SeedRecipe, ...] = ()
    restores: tuple[RestoreRecipe, ...] = ()
    # Recipes `admin setup --discover` built from the tests repo (.argus/discovered.json). They are used only while
    # guard_policy.json carries a deny review made with exactly these recipes (`digest`).
    found: tuple[SeedRecipe, ...] = ()

    @property
    def digest(self) -> str:
        """Names the discovered recipes exactly; '' when there are none."""
        return content_hash(msgspec.json.encode(self.found)) if self.found else ""

    def __post_init__(self) -> None:
        both: tuple[SeedRecipe | RestoreRecipe, ...] = (*self.recipes, *self.restores, *self.found)
        kinds = [r.kind for r in both]
        if len(kinds) != len(set(kinds)):
            raise ValueError("seed.recipes, seed.restores: each kind may have one recipe")
        if any(not t or _CONTROL.search(t) for t in self.allowed_tenants):
            raise ValueError("seed.allowed_tenants: an entry is empty or has a control character")
        if self.allowed_tenants and (bad := [r.kind for r in self.restores if r.tenant not in self.allowed_tenants]):
            raise ValueError(f"seed.restores{bad}: tenant must be one of seed.allowed_tenants")


class BrowserConfig(Struct, frozen=True):
    channel: Literal["chrome", "msedge"] = "chrome"
    max_explorers: int = 3


class CodemapNames(Struct, frozen=True):
    """App-specific identifiers the public rule catalog takes as parameters (spec section 9.2)."""

    flag_accessors: tuple[str, ...] = ()  # e.g. the object or hook capability booleans are read from
    guard_components: tuple[str, ...] = ()  # permission wrapper components
    guard_hooks: tuple[str, ...] = ()  # permission hooks


class CodemapConfig(Struct, frozen=True):
    names: CodemapNames = CodemapNames()


def _check_path(field: str, path: str) -> None:
    if not path.startswith("/") or ambiguous_url(path):
        raise ValueError(f"{field}: {path!r} must be an unambiguous path starting with '/'")


class EnvConfig(Struct, frozen=True):
    """Read the Build from manual entries or a version path. The health path is independent."""

    version_path: str = ""
    build_key: str = "build"  # dotted path to the Build id in the version response's JSON
    health_path: str = ""
    manual_builds: dict[str, str] | None = None

    def __post_init__(self) -> None:
        for field, path in (("env.version_path", self.version_path), ("env.health_path", self.health_path)):
            if path:
                _check_path(field, path)
        if self.manual_builds is not None:
            if self.version_path:
                raise ValueError("Use either [env.manual_builds] or env.version_path, not both.")
            if not self.manual_builds:
                raise ValueError("[env.manual_builds] needs at least one entry.")
            for name, version in self.manual_builds.items():
                if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
                    raise ValueError(f"Invalid [env.manual_builds] name {name!r}. Use letters, digits, dots, _ or -.")
                if re.search(r"[,=\x00-\x1f\x7f-\x9f\u2028\u2029]", version):
                    raise ValueError(f"env.manual_builds.{name} must be one line without commas, = or controls.")
        elif "" in self.build_key.split("."):
            raise ValueError(f"env.build_key: {self.build_key!r} is not a dotted path such as 'build'")


class JiraFields(Struct, frozen=True):
    """Where the team keeps these in Jira, by field id: 'customfield_<n>' or a system id such as 'environment'.
    Never a field's name: names repeat (two fields may both be called 'Severity'). Empty: not mapped."""

    acceptance_criteria: str = ""
    steps_to_reproduce: str = ""
    environment: str = ""
    severity: str = ""
    build: str = ""

    def __post_init__(self) -> None:
        for role, field_id in self.mapped().items():
            if not FIELD_ID.fullmatch(field_id):
                raise ValueError(
                    f"jira.fields.{role}: {field_id!r} is not a field id such as 'customfield_10042' or "
                    "'environment' (names are not accepted: they repeat)"
                )

    def mapped(self) -> dict[str, str]:
        """Role -> field id, for the roles mapped."""
        return {r: getattr(self, r) for r in self.__struct_fields__ if getattr(self, r)}


class JiraConfig(Struct, frozen=True):
    project_key: str = ""  # project for new bugs and number-only tickets in `run start`
    inbox_jql: str = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"
    fields: JiraFields = JiraFields()

    def __post_init__(self) -> None:
        if self.project_key and not _PROJECT_KEY.fullmatch(self.project_key):
            raise ValueError(f"jira.project_key: {self.project_key!r} is not a project key such as 'ABC'")
        if not self.inbox_jql.strip():
            raise ValueError("jira.inbox_jql: must not be empty")


class GrafanaTools(Struct, frozen=True):
    """Tool names and argument keys of the installed Grafana MCP server (spec section 10.3)."""

    list_datasources: str = "list_datasources"
    query_loki: str = "query_loki_logs"
    datasource: str = "datasourceUid"
    logql: str = "logql"
    start: str = "startRfc3339"
    end: str = "endRfc3339"
    limit: str = "limit"
    direction: str = "direction"

    def __post_init__(self) -> None:
        for name in self.__struct_fields__:
            if not getattr(self, name):
                raise ValueError(f"grafana.tools.{name}: must not be empty")


class GrafanaConfig(Struct, frozen=True):
    server: str = "grafana"  # the MCP server name: its tools are called mcp__<server>__<tool>
    service_label: str = "service_name"  # the Loki label carrying the service name
    tools: GrafanaTools = GrafanaTools()
    sweep: bool = True  # false: no backend log sweep is planned, and the report says no log check ran

    def __post_init__(self) -> None:
        if not _SERVER.fullmatch(self.server):
            raise ValueError(f"grafana.server: {self.server!r} is not an MCP server name")
        if not _LABEL.fullmatch(self.service_label):
            raise ValueError(f"grafana.service_label: {self.service_label!r} is not a Loki label name")

    def mcp_name(self, tool: str) -> str:
        return f"mcp__{self.server}__{tool}"


class HttpDeny(Struct, frozen=True):
    method: str  # upper case, or '*' for any
    path: str  # '*' matches any run of characters


class DenyConfig(Struct, frozen=True):
    """The app's deny list (spec section 11.3). `admin setup` copies it into guard_policy.json."""

    routes: tuple[str, ...] = ()  # route patterns with '*'
    graphql_operations: tuple[str, ...] = ()  # exact operation names
    http: tuple[HttpDeny, ...] = ()

    def __post_init__(self) -> None:
        for r in self.routes:
            if not r.startswith("/"):
                raise ValueError(f"deny.routes: {r!r} must start with '/'")
        for h in self.http:
            if h.method != "*" and h.method not in HTTP_METHODS:
                raise ValueError(f"deny.http: method {h.method!r} is not '*' or an upper-case HTTP method")
            if h.path[:1] not in ("/", "*"):  # '*' matches across '/': '*/delete' is a working rule
                raise ValueError(f"deny.http: path {h.path!r} must start with '/' or '*'")


class WorkspaceConfig(Struct, frozen=True):
    app: AppConfig
    source_repos: tuple[RepoConfig, ...] = ()
    browser: BrowserConfig = BrowserConfig()
    codemap: CodemapConfig = CodemapConfig()
    auth: AuthConfig = AuthConfig()
    seed: SeedConfig = SeedConfig()
    env: EnvConfig = EnvConfig()
    jira: JiraConfig = JiraConfig()
    grafana: GrafanaConfig = GrafanaConfig()
    deny: DenyConfig = DenyConfig()
    budget: BudgetMode = BudgetMode.STANDARD
    retention_days: int = 14
    subagents: dict[str, dict[str, str]] = msgspec.field(default_factory=dict)

    def __post_init__(self) -> None:
        ids = [r.id for r in self.source_repos]
        if len(ids) != len(set(ids)):
            raise ValueError("source_repos: repo ids must be unique")
        if not self.app.staging_hosts:
            raise ValueError("app.staging_hosts: at least one host is required (or set app.base_url)")
        self.app.check_telemetry(tuple(urlsplit(o).netloc for o in self.auth.origins))
        if not 1 <= self.browser.max_explorers <= 8:
            raise ValueError("browser.max_explorers: must be 1 to 8")
        if self.retention_days < 1:
            raise ValueError("retention_days: must be at least 1")
        both: tuple[SeedRecipe | RestoreRecipe, ...] = (*self.seed.recipes, *self.seed.found, *self.seed.restores)
        for r in both:
            where = f"seed.{'recipes' if isinstance(r, SeedRecipe) else 'restores'}[{r.kind}]"
            for call in (r.create, r.teardown) if isinstance(r, SeedRecipe) else (r.read, r.restore):
                if not call.url.startswith("/"):
                    _check_url(where, call.url, self.app.staging_hosts)


def _derive(doc: dict[str, Any]) -> dict[str, Any]:
    """Fill what base_url implies and the file leaves out: auth.origins, base_url's origin; app.staging_hosts,
    the hosts of base_url and of auth.origins (no port: any port on those hosts). A key that is set is kept as it is,
    so derivation never widens what a user wrote. Anything malformed is left for validation to name."""
    app, auth = doc.get("app"), doc.get("auth", {})
    if not (isinstance(app, dict) and isinstance(auth, dict)):
        return doc
    base = app.get("base_url")
    if not isinstance(base, str) or not urlsplit(base).hostname:
        return doc
    parts = urlsplit(base)
    origins = auth.get("origins", [f"{parts.scheme}://{parts.netloc}"])
    hosts = [urlsplit(o).hostname for o in [base, *origins] if isinstance(o, str)] if isinstance(origins, list) else []
    derived = {"staging_hosts": list(dict.fromkeys(h for h in hosts if h))}
    return doc | {"app": derived | app, "auth": {"origins": origins} | auth}


def parse_config(text: str, over: Callable[[dict[str, Any]], dict[str, Any]] = dict) -> WorkspaceConfig:
    """Raises ValueError naming the first bad field. `over` gets the file's document and returns the one to use
    (what `admin setup --discover` found, under what the file says)."""
    try:
        raw = tomllib.loads(text)
        doc = over(raw) | {"subagents": subagents.resolve(raw.get("subagents", {}))}
        auth, seed = doc.get("auth"), doc.get("seed")
        if (isinstance(auth, dict) and "personas" in auth) or (
            isinstance(seed, dict)
            and any(
                isinstance(item, dict) and "persona" in item
                for key in ("recipes", "restores", "found")
                if isinstance(seed.get(key), list)
                for item in seed[key]
            )
        ):
            raise ValueError("Legacy accounts in config. Run /argus:update before signing in.")
        return msgspec.convert(_derive(doc), WorkspaceConfig)
    except (tomllib.TOMLDecodeError, msgspec.ValidationError) as e:
        raise ValueError(f"config.toml: {e}") from None


# ---------------------------------------------------------------- guard_policy.json (network sections)


class DenyPolicy(DenyConfig, frozen=True):
    seed_digest: str = ""  # SeedConfig.digest at the time of the review: other discovered recipes are not used
    reviewed_ms: int = 0  # 0 until `admin setup --deny-reviewed`; probes that can write wait for it (D10)


class GuardPolicy(msgspec.Struct, frozen=True, kw_only=True):
    """Only the sections the network layer reads. The other sections belong to the guard and are ignored here,
    so unknown top-level keys are allowed; inside `deny` a typo is an error, never a silently dropped rule."""

    version: int
    staging_hosts: tuple[str, ...]
    auth_hosts: tuple[str, ...] = ()
    deny: DenyPolicy = DenyPolicy()

    def __post_init__(self) -> None:
        if self.version != 1:
            raise ValueError(f"version: {self.version} is not supported (expected 1)")
        if not self.staging_hosts:
            raise ValueError("staging_hosts: at least one host is required")
        _check_hosts("staging_hosts", self.staging_hosts)
        _check_hosts("auth_hosts", self.auth_hosts)


def parse_policy(text: str) -> GuardPolicy:
    """Raises ValueError naming the first bad field."""
    try:
        return msgspec.json.decode(text, type=GuardPolicy)
    except msgspec.DecodeError as e:  # ValidationError included
        raise ValueError(f"guard_policy.json: {e}") from None


# ---------------------------------------------------------------- system browser channels & shared Protocols


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def wall(self) -> float: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()


SYSTEM_CLOCK = SystemClock()


class WorkspaceSettings(Protocol):
    @property
    def config(self) -> WorkspaceConfig: ...
    @property
    def policy(self) -> GuardPolicy: ...
