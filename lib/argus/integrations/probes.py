"""The five probes (spec section 8.6), each returning a ProbeResult.

`nav_resilience` and `network_fault` only read. `boundary_inputs`, `double_submit` and `auth_matrix` (which only
replays writes) can write: they report `ran=False` and why until the deny list is marked reviewed (D10), and unless
a seed recipe covers the call they aim at (D16). They then work on records the recipe seeded, and every record they
create is in the fixtures ledger for `env_seed.teardown`.

A write probe replays a captured call: the masked request sample the network layer keeps in the CAS for each
`sensitive` call shape, aimed at the seeded record. Constraints and the expected-denied oracles are passed in,
because integrations cannot import the code map: `BrowserRuntime` reads both through `PageIntel`. `dispatcher`
returns a `Session` probe runner for a `ProbeEnv`."""

import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, WebError

from argus.core.config import ANON, GuardPolicy, SeedRecipe
from argus.core.enums import MacroOp, Severity
from argus.core.fingerprint import normalize_error_class, normalize_route
from argus.core.models import ApiCall, BugObservation, JsonValue, NavMacro, ProbeResult
from argus.integrations.audits import run_in_frames
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import (
    SeedError,
    accepted,
    call_matches,
    enter,
    parse_json,
    seed,
    send,
    value_at,
    watch_creates,
)
from argus.integrations.locators import LocatorMiss, resolve
from argus.integrations.macros import first_line, page_id_of, replay, run_step
from argus.integrations.monitors import INVARIANTS_JS
from argus.integrations.netlayer import Blocked, FaultKind
from argus.integrations.session import ProbeRunner, Session, SessionError
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.navigation import macro_for_page
from argus.store.signals import sensitive_calls

QUIET_MS = 300
SETTLE_MS = 10_000  # how long double_submit waits for its double click's calls before it gives up judging
NOT_IN_ENUM = "argus-not-in-enum"
Oracles = Mapping[str, frozenset[str]]  # call key (operation or 'METHOD /path') -> personas that must be refused


class Bound(Protocol):
    """A schema constraint shaped like codemap.impact.Constraint: rule min, max, min_length, max_length or enum;
    a min or max value starting with '>' or '<' is exclusive."""

    @property
    def field(self) -> str: ...
    @property
    def rule(self) -> str: ...
    @property
    def value(self) -> str: ...


@dataclass(frozen=True)
class Writes:
    """What a write probe needs: the store, the policy it checks for D10, the recipes for D16, and the Run whose
    ledger takes the records it creates."""

    conn: sqlite3.Connection
    cas: CAS
    policy: GuardPolicy
    recipes: Sequence[SeedRecipe]
    base_url: str
    run_id: str | None


# ---------------------------------------------------------------- shared


def _not_run(probe: str, reason: str, created: tuple[str, ...] = ()) -> ProbeResult:
    return ProbeResult(probe=probe, ran=False, reason=reason, created_ids=created)


def _gate(probe: str, w: Writes) -> ProbeResult | str:
    """D10: the Run id a write probe may go on with, or why it must not run."""
    if w.policy.deny.reviewed_ms <= 0:
        return _not_run(probe, "the deny list has not been reviewed (admin setup --deny-reviewed); no write probe runs")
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


def _covering(recipes: Sequence[SeedRecipe], cap: _Captured, creates: bool = True) -> tuple[SeedRecipe, str] | None:
    """The recipe a write may aim at, and its entry: one it stands in for, or (`creates`) one that creates it."""
    for r in recipes:
        for key in (*r.stands_in_for, *(r.created_by if creates else ())):
            if call_matches(key, cap.call.method, cap.url, cap.call.operation):
                return r, key
    return None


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


def _aim(cap: _Captured, recipe: SeedRecipe, key: str, remote_id: str) -> tuple[str, JsonValue] | None:
    """The captured call aimed at the seeded record: the seeded id in the path parameters the recipe entry names
    ('DELETE /api/members/:memberId') and the body under bind_var, 'id' and '<kind>Id', the create call's scalar
    variables (its scope, a branch say) over the captured ones. None unless no captured id is left in the call."""
    parts, (_, sep, route) = urlsplit(cap.url), key.partition(" ")
    segs, want = parts.path.split("/"), route.split("/") if sep and route.startswith("/") else []
    params = {i for i, part in enumerate(want) if part[:1] == ":" and i < len(segs)}
    old, body = {segs[i] for i in params}, cap.body
    url = parts._replace(path="/".join(remote_id if i in params else s for i, s in enumerate(segs))).geturl()
    for k in {recipe.bind_var, "id", f"{recipe.kind}Id"} - {""}:
        old, body = old | _scalars(body, k), _set_key(body, k, remote_id)
    scope = recipe.create.body.get("variables") if isinstance(recipe.create.body, dict) else None
    for k, v in scope.items() if isinstance(scope, dict) else ():
        body = body if isinstance(v, dict | list) else _set_key(body, k, v)
    now = _scalars(body) | set(urlsplit(url).path.split("/"))
    return (url, body) if remote_id in now and not old & now else None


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
                created.append(enter(w.conn, recipe, rid, w.base_url, run).remote_id)
            elif ok and creates:
                notes.append(f"{cap.key} as {persona}: created a record with no readable id; remove it by hand")
            if ok and (persona == ANON or persona in denied):
                symptom = f"{method} {endpoint} as {persona} returned {status}; it must be refused (401 or 403)"
                findings.append(_bug(endpoint, f"{persona} can {cap.key}", symptom, Severity.HIGH, status))
    reason = "; ".join(notes)
    return ProbeResult(
        probe="auth_matrix", ran=replays > 0, reason=reason, findings=tuple(findings), created_ids=tuple(created)
    )


def _outside(b: Bound) -> list[tuple[JsonValue, str]]:
    """Values just outside one constraint, each with how it is outside."""
    if b.rule == "enum":
        return [(NOT_IN_ENUM, f"enum {b.value}")]
    exclusive = b.value.startswith(("<", ">"))
    try:
        n = int(b.value.lstrip("<>"))
    except ValueError:
        return []
    out: dict[str, list[tuple[JsonValue, str]]] = {
        "min": [(n if exclusive else n - 1, f"min {b.value}")],
        "max": [(n if exclusive else n + 1, f"max {b.value}")],
        "max_length": [("x" * (n + 1), f"max_length {n}")],
        "min_length": [("x" * (n - 1), f"min_length {n}")] if n > 0 else [],
    }
    return out.get(b.rule, [])


async def boundary_inputs(
    w: Writes, lease: Lease, *, target: str, constraints: Sequence[Bound], seeder: Lease | None = None
) -> ProbeResult:
    """Replay the captured `target` call (an operation or 'METHOD /path') on a seeded record, once per value just
    outside each constraint on one of its body fields. An accepted value is a finding. `seeder` is a lease of the
    recipe's persona when `lease` is not one."""
    run = _gate("boundary_inputs", w)
    if isinstance(run, ProbeResult):
        return run
    caps = _captured(w.conn, w.cas, None, target)
    if not caps:
        return _not_run("boundary_inputs", f"no captured call for {target!r}")
    cap = caps[-1]
    cover = _covering(w.recipes, cap, creates=False)
    if cover is None:  # never a call that creates: the records each value adds could not all be ledgered
        return _not_run("boundary_inputs", f"no seed recipe stands in for {cap.key}; its writes could not be undone")
    recipe, key = cover
    tries = sorted(
        {(b.field, v, why) for b in constraints if _has_key(cap.body, b.field) for v, why in _outside(b)}, key=str
    )
    if not tries:
        return _not_run("boundary_inputs", f"no constraint names a field of {cap.key}")
    try:
        fx = await seed(w.conn, seeder or lease, recipe, base_url=w.base_url, run_id=run)
    except SeedError as e:
        return _not_run("boundary_inputs", str(e))
    if (aimed := _aim(cap, recipe, key, fx.remote_id)) is None:
        return _not_run("boundary_inputs", f"{cap.key}: the seeded id cannot replace the captured one", (fx.remote_id,))
    url, body = aimed
    findings: list[BugObservation] = []
    notes: list[str] = []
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
    reason = "; ".join(notes)
    return ProbeResult(
        probe="boundary_inputs", ran=True, reason=reason, findings=tuple(findings), created_ids=(fx.remote_id,)
    )


async def double_submit(w: Writes, lease: Lease, macro: NavMacro, *, build: str | None = None) -> ProbeResult:
    """Under `watch_creates`: replay a write macro once (booked, so verified), which must create what a recipe's
    `created_by` lists; replay it up to its last click, which must write nothing; click that twice in quick
    succession. More than one record is a finding. A create whose id cannot be read fails the probe, and so does a
    double click whose calls are still in flight after SETTLE_MS: both are logged as fixture.orphaned."""
    run = _gate("double_submit", w)
    if isinstance(run, ProbeResult):
        return run
    creating = [r for r in w.recipes if r.created_by]
    last = max((i for i, st in enumerate(macro.steps) if st.op is MacroOp.CLICK), default=-1)
    if not macro.writes or last < 0 or not creating:
        why = "does not write" if not macro.writes else "has no click" if last < 0 else "has no recipe to undo it"
        return _not_run("double_submit", f"macro {macro.name!r} {why}")
    submit, pid, once, why = macro.steps[last].target, macro.target_page_id, 0, ""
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
                await found.target.click()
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
    reason = f"{len(twice)} record(s) created by the double click, {once} by the check"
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
    personas to replay as (anon included), a lease for each, and how to give that lease back after the probe."""

    recipes: Sequence[SeedRecipe] | Callable[[], Sequence[SeedRecipe]] = ()
    oracles: Callable[[int], Oracles] = lambda _page_id: {}
    constraints: Callable[[int], Sequence[Bound]] = lambda _page_id: ()
    personas: Sequence[str] | Callable[[], Sequence[str]] = (ANON,)
    lease_for: Callable[[str], Awaitable[Lease]] | None = None
    release: Callable[[Lease], Awaitable[None]] | None = None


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


def dispatcher(env: ProbeEnv) -> ProbeRunner:
    """Return a `Session` probe runner bound to `env`. The form argument names: for nav_resilience the route
    (default: the current one); for network_fault the call to fail; for boundary_inputs the call to aim at.
    auth_matrix and double_submit work on the current page's captured calls and its macro."""

    async def here(s: Session) -> str:
        return urlsplit((await s.lease.page()).url).path or "/"

    def writes(s: Session) -> Writes:
        recipes = env.recipes() if callable(env.recipes) else env.recipes
        return Writes(s.conn, s.cas, s.lease.network.cfg.policy, recipes, s.base_url, s.run_id)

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
                personas = env.personas() if callable(env.personas) else env.personas
                due = env.oracles(s.page_id) if s.page_id is not None else {}
                return render(
                    await run_auth_matrix(
                        writes(s),
                        s.lease,
                        personas=personas,
                        lease_for=env.lease_for,
                        release=env.release,
                        oracles=due,
                        page_id=s.page_id,
                    )
                )
            case "boundary_inputs":
                if not form or s.page_id is None:
                    return render(_not_run("boundary_inputs", "name the call to aim at, on a stored page"))
                bounds = env.constraints(s.page_id)
                return render(await boundary_inputs(writes(s), s.lease, target=form, constraints=bounds))
            case "double_submit":
                macro = macro_for_page(s.conn, s.page_id) if s.page_id is not None else None
                if macro is None:
                    return render(_not_run("double_submit", "no macro leads to this page"))
                return render(await double_submit(writes(s), s.lease, macro, build=s.build))
            case _:
                raise SessionError(f"unknown probe {name!r}; registered: {', '.join(sorted(PROBE_NAMES))}")

    return run
