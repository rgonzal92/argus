"""The five probes (spec section 8.6), each returning a ProbeResult.

`nav_resilience` and `network_fault` only read. `boundary_inputs`, `double_submit` and `auth_matrix` (which only
replays writes) can write: they report `ran=False` and why until the deny list is marked reviewed (D10), outside
the Run's tenant when seed.allowed_tenants is set, and unless a seed recipe covers the call they aim at (D16). They
then work on records the recipe seeded, and every record they create is in the fixtures ledger for
`env_seed.teardown`. With no seed recipe, `boundary_inputs` may instead change a restore recipe's designated record
in place: its baseline is captured (and ledgered) first and written back when the probe ends.

A write probe replays a captured call: the masked request sample the network layer keeps in the CAS for each
`sensitive` call shape, aimed at the seeded record. Constraints and the expected-denied oracles are passed in,
because integrations cannot import the code map: `BrowserRuntime` reads both through `PageIntel`. `dispatcher`
returns a `Session` probe runner for a `ProbeEnv`."""

import re
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, WebError

from argus.core.config import ANON, GuardPolicy, RestoreRecipe, SeedRecipe
from argus.core.enums import FixtureStatus, MacroOp, Severity
from argus.core.fingerprint import normalize_error_class, normalize_route
from argus.core.jsondoc import SeedError, leaf_keys, parse_json, value_at
from argus.core.models import ApiCall, BugObservation, JsonValue, NavMacro, ProbeResult, encode_json
from argus.integrations.audits import run_in_frames
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import (
    accepted,
    aenter,
    call_matches,
    capture_baseline,
    restore_finally,
    seed,
    send,
    target_lock,
    watch_creates,
)
from argus.integrations.locators import LocatorMiss, resolve
from argus.integrations.macros import first_line, page_id_of, replay, run_step
from argus.integrations.monitors import INVARIANTS_JS
from argus.integrations.netlayer import Blocked, FaultKind
from argus.integrations.session import ProbeRunner, Session, SessionError
from argus.store import runs
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.navigation import macro_for_page
from argus.store.signals import sensitive_calls

QUIET_MS = 300
SETTLE_MS = 10_000  # how long double_submit waits for its double click's calls before it gives up judging
DOUBLE_CLICK_MS = 1_500  # how long the second click waits for its control; a guarded one stays disabled or goes
NOT_IN_ENUM = "argus-not-in-enum"
NOT_MATCHING = ("!!!argus-invalid!!!", "argus invalid 0", "")  # the first a regex rule refuses is tried
BAD_FORMATS = {
    "email": "not-an-email",
    "uuid": "not-a-uuid",
    "date": "not-a-date",
    "date-time": "not-a-datetime",
    "uri": "not a uri",
    "url": "not a uri",
    "credit_card": "0000000000000000",
}
_NOT_A_PATTERN = re.compile(r'@?".*|[A-Za-z_][\w.]*', re.S)  # C# verbatim text or a named constant, as codemap keeps it
_RESTORED = re.compile(r'"((?:[^"\\]|\\.)*)":"(?:[^"\\]|\\.)*\{baseline')  # a JSON key whose string takes a baseline
Oracles = Mapping[str, frozenset[str]]  # call key (operation or 'METHOD /path') -> personas that must be refused


class Bound(Protocol):
    """A schema constraint shaped like codemap.impact.Constraint: rule min, max, min_length, max_length, enum,
    required, nullable, regex or type (a format: email, uuid, date, ...); a min or max value starting with '>' or
    '<' is exclusive."""

    @property
    def field(self) -> str: ...
    @property
    def rule(self) -> str: ...
    @property
    def value(self) -> str: ...


@dataclass(frozen=True)
class Writes:
    """What a write probe needs: the store, the policy it checks for D10, the recipes for D16 (restore recipes for
    records changed in place), the tenants writes may go to (none: any) and the Run's tenant (None: read from the
    Run), and the Run whose ledger takes the records it creates."""

    conn: sqlite3.Connection
    cas: CAS
    policy: GuardPolicy
    recipes: Sequence[SeedRecipe]
    base_url: str
    run_id: str | None
    restores: Sequence[RestoreRecipe] = ()
    allowed_tenants: Sequence[str] = ()
    tenant: str | None = None


# ---------------------------------------------------------------- shared


def _not_run(probe: str, reason: str, created: tuple[str, ...] = ()) -> ProbeResult:
    return ProbeResult(probe=probe, ran=False, reason=reason, created_ids=created)


def _tenant(w: Writes) -> str | None:
    run = runs.get(w.conn, w.run_id) if w.tenant is None and w.run_id else None
    return run.tenant if run else w.tenant


def _gate(probe: str, w: Writes) -> ProbeResult | str:
    """D10 and the tenant allowlist: the Run id a write probe may go on with, or why it must not run. Checked
    before anything is read, seeded or sent."""
    if w.policy.deny.reviewed_ms <= 0:
        return _not_run(probe, "the deny list has not been reviewed (admin setup --deny-reviewed); no write probe runs")
    # shortcut: this compares the Run's --tenant label to the allowlist; nothing proves the session is that tenant.
    if w.allowed_tenants and w.run_id and (tenant := _tenant(w)) not in w.allowed_tenants:
        return _not_run(probe, f"tenant {tenant or '(none)'!r} is not in seed.allowed_tenants; no write probe runs")
    return w.run_id or _not_run(probe, "a write probe needs a Run to ledger its records")


def _bug(
    route: str, title: str, symptom: str, severity: Severity, status: int | None = None, error: str | None = None
) -> BugObservation:
    return BugObservation(
        route_pattern=route, title=title, symptom=symptom, severity=severity, http_status=status, error_class=error
    )


@dataclass(frozen=True)
class _Captured:
    call: ApiCall
    url: str
    body: JsonValue

    @property
    def key(self) -> str:
        return self.call.operation or f"{self.call.method} {self.call.path_pattern}"


def _covering[R: SeedRecipe | RestoreRecipe](
    recipes: Sequence[R], cap: _Captured, creates: bool = True
) -> tuple[R, str] | None:
    """The recipe a write may aim at, and its entry: one it stands in for, or (`creates`) one that creates it."""
    for r in recipes:
        for key in (*r.stands_in_for, *(r.created_by if creates and isinstance(r, SeedRecipe) else ())):
            if call_matches(key, cap.call.method, cap.url, cap.call.operation):
                return r, key
    return None


def _cover(w: Writes, cap: _Captured) -> tuple[SeedRecipe, str] | tuple[RestoreRecipe, str] | None:
    """What boundary_inputs aims a call at: a seed recipe's temporary record first, else a restore recipe's
    designated one; never through a call that creates (the records each value adds could not all be ledgered)."""
    return _covering(w.recipes, cap, creates=False) or _covering(w.restores, cap)


def _captured(conn: sqlite3.Connection, cas: CAS, page_id: int | None, target: str = "") -> list[_Captured]:
    out = []
    for c in sensitive_calls(conn, page_id):
        sample = parse_json(cas.get(c.request_cas)) if c.request_cas else None
        if isinstance(sample, dict) and isinstance(url := sample.get("url"), str):
            body = parse_json(sample["body"].encode()) if isinstance(sample.get("body"), str) else None
            if not target or call_matches(target, c.method, url, c.operation):
                out.append(_Captured(c, url, body))
    return out


def _set_key(doc: JsonValue, key: str, value: JsonValue) -> JsonValue:
    """A copy of `doc` with every value under `key` (any depth, case-insensitive) replaced."""
    if isinstance(doc, dict):
        return {k: value if k.lower() == key.lower() else _set_key(v, key, value) for k, v in doc.items()}
    return [_set_key(v, key, value) for v in doc] if isinstance(doc, list) else doc


def _has_key(doc: JsonValue, key: str) -> bool:
    if isinstance(doc, dict):
        return any(k.lower() == key.lower() or _has_key(v, key) for k, v in doc.items())
    return isinstance(doc, list) and any(_has_key(v, key) for v in doc)


def _scalars(doc: JsonValue, key: str = "") -> set[str]:
    """The scalar values in `doc` as text: all of them, or those under `key` (any depth, case-insensitive)."""
    if isinstance(doc, dict):
        return set[str]().union(*(_scalars(v, "" if k.lower() == key.lower() else key) for k, v in doc.items()))
    if isinstance(doc, list):
        return set[str]().union(*(_scalars(v, key) for v in doc))
    return {str(doc)} if not key and isinstance(doc, str | int) and not isinstance(doc, bool) else set()


def _scope(recipe: SeedRecipe | RestoreRecipe) -> dict[str, JsonValue]:
    """The scalar variables of the call that creates (or reads) the record but its own id: its scope, a branch say."""
    made = recipe.create.body if isinstance(recipe, SeedRecipe) else recipe.read.body
    scope = made.get("variables") if isinstance(made, dict) else None
    items = scope.items() if isinstance(scope, dict) else ()
    return {k: v for k, v in items if not isinstance(v, dict | list) and "{id}" not in str(v)}


def _aim(cap: _Captured, recipe: SeedRecipe | RestoreRecipe, key: str, remote_id: str) -> tuple[str, JsonValue] | None:
    """The captured call aimed at the record: its id in the path parameters the recipe entry names
    ('DELETE /api/members/:memberId') and the body under bind_var, 'id' and '<kind>Id', the recipe's scope over the
    captured one. None while a captured id other than the record's is left in the call, or, for a designated record
    (whose short pinned id any value may equal), when the call had no position to bind its id in."""
    parts, (_, sep, route) = urlsplit(cap.url), key.partition(" ")
    segs, want = parts.path.split("/"), route.split("/") if sep and route.startswith("/") else []
    params = {i for i, part in enumerate(want) if part[:1] == ":" and i < len(segs)}
    old, body = {segs[i] for i in params}, cap.body
    url = parts._replace(path="/".join(remote_id if i in params else s for i, s in enumerate(segs))).geturl()
    for k in {recipe.bind_var, "id", f"{recipe.kind}Id"} - {""}:
        old, body = old | _scalars(body, k), _set_key(body, k, remote_id)
    for k, v in _scope(recipe).items():
        body = _set_key(body, k, v)
    now = _scalars(body) | set(urlsplit(url).path.split("/"))
    bound = old or isinstance(recipe, SeedRecipe)
    return (url, body) if bound and remote_id in now and not (old - {remote_id}) & now else None


# ---------------------------------------------------------------- read-only probes


async def _load(lease: Lease, url: str) -> None:
    await (await lease.page()).goto(url)
    await lease.network.idle(QUIET_MS)


class _Errors:
    """Uncaught errors in any frame of the lease while the block runs."""

    def __init__(self, lease: Lease) -> None:
        self.lease = lease
        self.seen: list[str] = []

    def _on(self, err: WebError) -> None:
        self.seen.append(f"{err.error.name or 'Error'}: {err.error.message}")

    def __enter__(self) -> "_Errors":
        self.lease.context.on("weberror", self._on)
        return self

    def __exit__(self, *_: object) -> None:
        self.lease.context.remove_listener("weberror", self._on)

    @property
    def error_class(self) -> str | None:
        return (normalize_error_class(self.seen[0]) or None) if self.seen else None


async def nav_resilience(lease: Lease, *, base_url: str, route: str, via: str = "") -> ProbeResult:
    """Open `via` then `route`, then go back, forward and reload: each must load, the page must end on `route`,
    and nothing may throw."""
    problems: list[str] = []
    with _Errors(lease) as errors:
        try:
            for path in (via, route) if via else (route,):
                await _load(lease, urljoin(base_url, path))
            page = await lease.page()
            target = page.url
            for name, step in (("back", page.go_back), ("forward", page.go_forward), ("reload", page.reload)):
                resp = await step()
                await lease.network.idle(QUIET_MS)
                if resp is not None and resp.status >= 400:
                    problems.append(f"{name} loaded HTTP {resp.status}")
            if page.url != target:
                problems.append(f"ended on {normalize_route(page.url)}, not {route}")
        except Error as e:
            problems.append(f"navigation failed: {first_line(e)}")
    problems += [f"uncaught {e}" for e in errors.seen]
    if not problems:
        return ProbeResult(probe="nav_resilience", ran=True, reason="back, forward and reload held")
    reason = "; ".join(problems)
    bug = _bug(normalize_route(route), f"{route} breaks on back, forward or reload", reason, Severity.MEDIUM)
    return ProbeResult(probe="nav_resilience", ran=True, reason=reason, findings=(bug,))


async def network_fault(lease: Lease, *, base_url: str, route: str, match: str, kind: FaultKind = 500) -> ProbeResult:
    """Open `route` with the first call matching `match` failed (500, 429 or a timeout). The page handled it when
    nothing threw and no broken text shows afterwards."""
    fault = lease.network.arm_fault(match, kind)
    with _Errors(lease) as errors:
        try:
            await _load(lease, urljoin(base_url, route))
            broken = [f.message for f in await run_in_frames(await lease.page(), INVARIANTS_JS)]
        finally:
            lease.network.disarm()
    if not fault.hits:
        return _not_run("network_fault", f"no call matched {match!r} on {route}")
    symptoms = [f"uncaught {e}" for e in errors.seen] + broken
    if not symptoms:
        return ProbeResult(probe="network_fault", ran=True, reason=f"handled: {match} -> {kind}")
    title, symptom = f"{route} does not handle a failed {match}", f"{match} -> {kind}: " + "; ".join(symptoms)
    bug = _bug(normalize_route(route), title, symptom, Severity.MEDIUM, error=errors.error_class)
    return ProbeResult(probe="network_fault", ran=True, reason=f"unhandled: {symptoms[0]}", findings=(bug,))


# ---------------------------------------------------------------- write probes


async def auth_matrix(
    w: Writes, leases: Mapping[str, Lease], *, captured_as: str, oracles: Oracles, page_id: int | None = None
) -> ProbeResult:
    """Replay each captured sensitive call as every persona in `leases` but `captured_as` (include anon), each
    time on a freshly seeded record. A success for anon, or for a persona an oracle says must be refused, is a
    finding. The recipe's persona must be in `leases`: it seeds the records."""
    run = _gate("auth_matrix", w)
    if isinstance(run, ProbeResult):
        return run
    caps = _captured(w.conn, w.cas, page_id)
    if not caps:
        return _not_run("auth_matrix", "no sensitive call has been captured here")
    findings: list[BugObservation] = []
    created: list[str] = []
    notes: list[str] = []
    replays = 0
    for cap in caps:
        cover = _covering(w.recipes, cap)
        if cover is None:
            notes.append(f"{cap.key}: skipped, no seed recipe covers it")
            continue
        recipe, key = cover
        creates, method, endpoint = key in recipe.created_by, cap.call.method, cap.call.path_pattern
        denied = {p for k, ps in oracles.items() if call_matches(k, method, cap.url, cap.call.operation) for p in ps}
        for persona, lease in leases.items():
            if persona == captured_as:
                continue
            url, body = cap.url, cap.body
            try:
                if not creates:
                    fx = await seed(w.conn, leases[recipe.persona], recipe, base_url=w.base_url, run_id=run)
                    created.append(fx.remote_id)
                    if (aimed := _aim(cap, recipe, key, fx.remote_id)) is None:
                        raise SeedError("the seeded id could not replace the captured one")
                    url, body = aimed
                if recipe.warm_route:
                    await _load(lease, urljoin(w.base_url, recipe.warm_route))
                status, raw = await send(lease.network, method, url, body)
            except (SeedError, Blocked, Error, KeyError) as e:
                notes.append(f"{cap.key} as {persona}: not replayed ({first_line(e)})")
                continue
            replays += 1
            notes.append(f"{cap.key}: {persona} {status}")
            ok = accepted(status, raw)
            if ok and creates and (rid := value_at(parse_json(raw), recipe.id_path)):
                created.append((await aenter(w.conn, recipe, rid, w.base_url, run)).remote_id)
            elif ok and creates:
                notes.append(f"{cap.key} as {persona}: created a record with no readable id; remove it by hand")
            if ok and (persona == ANON or persona in denied):
                symptom = f"{method} {endpoint} as {persona} returned {status}; it must be refused (401 or 403)"
                findings.append(_bug(endpoint, f"{persona} can {cap.key}", symptom, Severity.HIGH, status))
    reason = "; ".join(notes)
    return ProbeResult(
        probe="auth_matrix", ran=replays > 0, reason=reason, findings=tuple(findings), created_ids=tuple(created)
    )


def _outside(b: Bound) -> Sequence[tuple[JsonValue, str]]:
    """Values just outside one constraint, each with how it is outside."""
    if b.rule in ("enum", "required", "type"):
        bad = BAD_FORMATS.get(b.value.lower())
        values: dict[str, list[JsonValue]] = {
            "enum": [NOT_IN_ENUM],
            "required": ["", None],
            "type": [bad] if bad else [],
        }
        return [(v, f"{b.rule} {b.value}".strip()) for v in values[b.rule]]
    if b.rule == "regex":
        try:
            pattern = re.compile(b.value)
        except re.error:
            return []
        if _NOT_A_PATTERN.fullmatch(b.value):  # not the validator's real pattern: every probe value would "pass"
            return []
        return [(v, f"regex {b.value}") for v in NOT_MATCHING if pattern.search(v) is None][:1]
    n = parse_json(b.value.lstrip("<>").encode())  # a JSON number: an integer stays one; no 'inf' or 'nan'
    if isinstance(n, bool) or not isinstance(n, int if b.rule.endswith("_length") else int | float):
        return []
    exclusive, step = b.value.startswith(("<", ">")), 1 if isinstance(n, int) else 0.01
    bounds: dict[str, list[tuple[JsonValue, str]]] = {
        "min": [(n if exclusive else round(n - step, 6), f"min {b.value}")],
        "max": [(n if exclusive else round(n + step, 6), f"max {b.value}")],
        "max_length": [("x" * (int(n) + 1), f"max_length {n}")],
        "min_length": [("x" * (int(n) - 1), f"min_length {n}")] if n > 0 else [],
    }
    return bounds.get(b.rule, [])


async def _fuzz(
    lease: Lease, cap: _Captured, aimed: tuple[str, JsonValue], tries: Sequence[tuple[str, JsonValue, str]]
) -> tuple[list[BugObservation], list[str]]:
    """Send the aimed call once per (field, value, why), the value in place of the field's: accepted is a finding."""
    (url, body), findings, notes = aimed, list[BugObservation](), list[str]()
    for name, value, why in tries:
        try:
            status, raw = await send(lease.network, cap.call.method, url, _set_key(body, name, value))
        except (Blocked, Error) as e:
            notes.append(f"{name}={value!r} not sent ({first_line(e)})")
            continue
        ok = accepted(status, raw)
        notes.append(f"{name}={value!r} {'accepted' if ok else 'refused'}")
        if ok:
            title, symptom = f"{cap.key} accepts {name} outside {why}", f"{name} = {value} ({why}) was accepted"
            findings.append(_bug(cap.call.path_pattern, title, symptom, Severity.MEDIUM, status))
    return findings, notes


async def boundary_inputs(
    w: Writes, lease: Lease, *, target: str, constraints: Sequence[Bound], seeder: Lease | None = None
) -> ProbeResult:
    """Replay the captured `target` call (an operation or 'METHOD /path') once per value just outside each
    constraint on one of its body fields: on a record a seed recipe seeds, else in place on a restore recipe's
    designated record, captured first and written back when the probe ends, changing only fields its restore
    writes back. Never a bound id or scope field, nor null for a nullable one. An accepted value is a finding.
    `seeder` is a lease of the recipe's persona when `lease` is not one."""
    run = _gate("boundary_inputs", w)
    if isinstance(run, ProbeResult):
        return run
    caps = _captured(w.conn, w.cas, None, target)
    if not caps:
        return _not_run("boundary_inputs", f"no captured call for {target!r}")
    cap, cover = caps[-1], _cover(w, caps[-1])
    if cover is None:
        return _not_run("boundary_inputs", f"no seed recipe stands in for {cap.key}; its writes could not be undone")
    recipe, key = cover
    if isinstance(recipe, RestoreRecipe) and recipe.tenant and recipe.tenant != _tenant(w):
        return _not_run("boundary_inputs", f"{recipe.kind} belongs to tenant {recipe.tenant!r}, not the Run's")
    ids = {k.lower() for k in (recipe.bind_var, "id", f"{recipe.kind}Id") if k}
    fixed = ids | {k.lower() for k in _scope(recipe)}
    nullable = {b.field.lower() for b in constraints if b.rule == "nullable"}
    only = (  # on a designated record: only fields its restore writes back
        {k.lower() for k in _RESTORED.findall(encode_json(recipe.restore.body).decode())}
        if isinstance(recipe, RestoreRecipe)
        else None
    )
    tries = sorted(
        {
            (b.field, v, why)
            for b in constraints
            if _has_key(cap.body, b.field) and (f := b.field.lower()) not in fixed and (only is None or f in only)
            for v, why in _outside(b)
            if v is not None or f not in nullable
        },
        key=str,
    )
    if not tries:
        return _not_run("boundary_inputs", f"no constraint names a field of {cap.key} the probe may change")
    on = seeder or lease
    if isinstance(recipe, RestoreRecipe):
        if (aimed := _aim(cap, recipe, key, recipe.target_id)) is None:
            return _not_run("boundary_inputs", f"{cap.key}: {recipe.kind} {recipe.target_id} cannot replace its record")
        # every value the call sends lands on the record: each must be one the restore writes back, and one id only
        leaves = leaf_keys(aimed[1])
        if (extra := set(leaves) - (only or set()) - fixed - {"operationname", "query"}) or sum(
            map(ids.__contains__, leaves)
        ) > 1:
            why = f"also writes {sorted(extra)}" if extra else "names another record's id too"
            return _not_run("boundary_inputs", f"{cap.key} {why}, which {recipe.kind}'s restore does not undo")
        async with target_lock(recipe.kind, recipe.target_id):
            try:
                fx = await capture_baseline(w.conn, on, recipe, base_url=w.base_url, run_id=run)
            except SeedError as e:
                return _not_run("boundary_inputs", str(e))
            try:
                findings, notes = await _fuzz(lease, cap, aimed, tries)
            finally:
                restored = await restore_finally(w.conn, on.network, fx)
        notes += [] if restored is FixtureStatus.TORN_DOWN else [f"{fx.kind} {fx.remote_id} not restored: {restored}"]
    else:
        try:
            fx = await seed(w.conn, on, recipe, base_url=w.base_url, run_id=run)
        except SeedError as e:
            return _not_run("boundary_inputs", str(e))
        if (aimed := _aim(cap, recipe, key, fx.remote_id)) is None:
            return _not_run(
                "boundary_inputs", f"{cap.key}: the seeded id cannot replace the captured one", (fx.remote_id,)
            )
        findings, notes = await _fuzz(lease, cap, aimed, tries)
    created = () if isinstance(recipe, RestoreRecipe) else (fx.remote_id,)  # a designated record is not created
    return ProbeResult(
        probe="boundary_inputs", ran=True, reason="; ".join(notes), findings=tuple(findings), created_ids=created
    )


async def double_submit(w: Writes, lease: Lease, macro: NavMacro, *, build: str | None = None) -> ProbeResult:
    """Under `watch_creates`: replay a write macro once (booked, so verified), which must create what a recipe's
    `created_by` lists; replay it up to its last click, which must write nothing; click that twice in quick
    succession. More than one record is a finding; a second click that finds its control disabled or gone within
    DOUBLE_CLICK_MS is a guarded form (a pass). A create whose id cannot be read fails the probe, and so does a
    double click whose calls are still in flight after SETTLE_MS: both are logged as fixture.orphaned."""
    run = _gate("double_submit", w)
    if isinstance(run, ProbeResult):
        return run
    creating = [r for r in w.recipes if r.created_by]
    last = max((i for i, st in enumerate(macro.steps) if st.op is MacroOp.CLICK), default=-1)
    if not macro.writes or last < 0 or not creating:
        why = "does not write" if not macro.writes else "has no click" if last < 0 else "has no recipe to undo it"
        return _not_run("double_submit", f"macro {macro.name!r} {why}")
    submit, pid, once, why, blocked = macro.steps[last].target, macro.target_page_id, 0, "", ""
    async with watch_creates(w.conn, lease, creating, base_url=w.base_url, run_id=run) as watch:
        try:
            first = await replay(w.conn, lease, macro, base_url=w.base_url, build=build, run_id=run, allow_writes=True)
            await watch.settle()
            once = len(watch.created)
            why = first.error or ("" if once else "its last click created no record a seed recipe undoes")
            if not why and not watch.missed:
                t0 = now_ms()
                for step in macro.steps[:last]:
                    await run_step(w.conn, lease, step, base_url=w.base_url, fallback_page_id=pid, build=build)
                    await lease.network.idle(QUIET_MS)
                await watch.settle()
                if len(watch.created) > once or any(c.is_write for c in lease.network.calls if c.ts_ms >= t0):
                    why = "a step before its last click writes"
            if not why and not watch.missed:
                page = await lease.page()
                found = await resolve(w.conn, page, page_id_of(w.conn, page) or pid, submit, build=build)
                await found.target.click()
                try:  # shortcut: a second render slower than DOUBLE_CLICK_MS also reads as blocked (a pass)
                    await found.target.click(timeout=DOUBLE_CLICK_MS)
                except Error:
                    blocked = "second click blocked (control disabled or gone); "
                if not await lease.network.idle(QUIET_MS, SETTLE_MS):  # a create landing later would go unledgered
                    watch.missed.append(f"{macro.name}: the double click was still in flight after {SETTLE_MS} ms")
        except (LocatorMiss, Error, TimeoutError) as e:
            why = f"replay of {macro.name!r} failed: {first_line(e)}"
    ids = tuple(f.remote_id for f in watch.created)
    if watch.missed or why:
        why = f"argus cannot remove every record it created: {'; '.join(watch.missed)}" if watch.missed else why
        return _not_run("double_submit", why, ids)
    twice = watch.created[once:]
    title = f"submitting twice creates {len(twice)} {'/'.join(sorted({f.kind for f in twice}))} records"
    symptom = f"two quick clicks on {submit!r} created {', '.join(f.remote_id for f in twice)}"
    bug = _bug(normalize_route((await lease.page()).url), title, symptom, Severity.HIGH)
    reason = f"{blocked}{len(twice)} record(s) created by the double click, {once} by the check"
    findings = (bug,) if len(twice) > 1 else ()
    return ProbeResult(probe="double_submit", ran=True, reason=reason, findings=findings, created_ids=ids)


# ---------------------------------------------------------------- the probe command


def render(result: ProbeResult) -> str:
    head = f"probe {result.probe}: {'ran' if result.ran else 'not run'}"
    lines = [head + (f" ({result.reason})" if result.reason else "")]
    lines += [f"finding: {f.title}: {f.symptom}" for f in result.findings]
    if result.created_ids:
        lines.append(f"created (in the fixtures ledger): {', '.join(result.created_ids)}")
    return "\n".join(lines)


@dataclass(frozen=True)
class ProbeEnv:
    """What the `probe` command needs beyond its session: the recipes, a page's oracles and constraints, the
    personas to replay as (anon included), a lease for each, how to give that lease back after the probe, the
    restore recipes and the tenants writes may go to."""

    recipes: Sequence[SeedRecipe] | Callable[[], Sequence[SeedRecipe]] = ()
    oracles: Callable[[int], Oracles] = lambda _page_id: {}
    constraints: Callable[[int], Sequence[Bound]] = lambda _page_id: ()
    personas: Sequence[str] | Callable[[], Sequence[str]] = (ANON,)
    lease_for: Callable[[str], Awaitable[Lease]] | None = None
    release: Callable[[Lease], Awaitable[None]] | None = None
    restores: Sequence[RestoreRecipe] | Callable[[], Sequence[RestoreRecipe]] = ()
    allowed_tenants: Sequence[str] | Callable[[], Sequence[str]] = ()


PROBE_NAMES = ("nav_resilience", "network_fault", "auth_matrix", "boundary_inputs", "double_submit")


async def run_auth_matrix(
    w: Writes,
    primary: Lease,
    *,
    personas: Sequence[str],
    lease_for: Callable[[str], Awaitable[Lease]] | None,
    release: Callable[[Lease], Awaitable[None]] | None,
    oracles: Oracles,
    page_id: int | None = None,
) -> ProbeResult:
    """Run auth_matrix, opening extra Persona leases only when the deny list has been reviewed."""
    me, leases = primary.persona, {primary.persona: primary}
    others = list(dict.fromkeys(p for p in personas if p != me)) if w.policy.deny.reviewed_ms and lease_for else []
    try:
        for p in others:
            assert lease_for is not None
            leases[p] = await lease_for(p)
        return await auth_matrix(w, leases, captured_as=me, oracles=oracles, page_id=page_id)
    finally:
        for p, lease in leases.items():
            if p != me and release is not None:
                await release(lease)


def _now[T](value: Sequence[T] | Callable[[], Sequence[T]]) -> Sequence[T]:
    """A ProbeEnv setting as of now: a callable is read afresh, so a config reload reaches the next probe."""
    return value() if callable(value) else value


def dispatcher(env: ProbeEnv) -> ProbeRunner:
    """Return a `Session` probe runner bound to `env`. The form argument names: for nav_resilience the route
    (default: the current one); for network_fault the call to fail; for boundary_inputs the call to aim at.
    auth_matrix and double_submit work on the current page's captured calls and its macro."""

    async def here(s: Session) -> str:
        return urlsplit((await s.lease.page()).url).path or "/"

    def writes(s: Session) -> Writes:
        recipes, restores, tenants = _now(env.recipes), _now(env.restores), _now(env.allowed_tenants)
        return Writes(s.conn, s.cas, s.lease.network.cfg.policy, recipes, s.base_url, s.run_id, restores, tenants)

    async def boundary(s: Session, target: str, bounds: Sequence[Bound]) -> ProbeResult:
        """boundary_inputs, on a borrowed lease of the covering recipe's persona when the session is another."""
        w = writes(s)
        caps = _captured(w.conn, w.cas, None, target) if isinstance(_gate("boundary_inputs", w), str) else []
        persona = cover[0].persona if caps and (cover := _cover(w, caps[-1])) else s.lease.persona
        seeder = await env.lease_for(persona) if persona != s.lease.persona and env.lease_for else None
        try:
            return await boundary_inputs(w, s.lease, target=target, constraints=bounds, seeder=seeder)
        finally:
            if seeder is not None and env.release is not None:
                await env.release(seeder)

    async def run(s: Session, name: str, form: str | None) -> str:
        match name:
            case "nav_resilience":
                return render(await nav_resilience(s.lease, base_url=s.base_url, route=form or await here(s)))
            case "network_fault":
                if not form:
                    why = "name the call to fail: an operation or 'METHOD /path-glob'"
                    return render(_not_run("network_fault", why))
                return render(await network_fault(s.lease, base_url=s.base_url, route=await here(s), match=form))
            case "auth_matrix":
                due = env.oracles(s.page_id) if s.page_id is not None else {}
                return render(
                    await run_auth_matrix(
                        writes(s),
                        s.lease,
                        personas=_now(env.personas),
                        lease_for=env.lease_for,
                        release=env.release,
                        oracles=due,
                        page_id=s.page_id,
                    )
                )
            case "boundary_inputs":
                if not form or s.page_id is None:
                    return render(_not_run("boundary_inputs", "name the call to aim at, on a stored page"))
                return render(await boundary(s, form, env.constraints(s.page_id)))
            case "double_submit":
                macro = macro_for_page(s.conn, s.page_id) if s.page_id is not None else None
                if macro is None:
                    return render(_not_run("double_submit", "no macro leads to this page"))
                return render(await double_submit(writes(s), s.lease, macro, build=s.build))
            case _:
                raise SessionError(f"unknown probe {name!r}; registered: {', '.join(sorted(PROBE_NAMES))}")

    return run
