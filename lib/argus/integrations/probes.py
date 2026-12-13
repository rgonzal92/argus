"""The five probes (spec section 8.6), each returning a ProbeResult.

`nav_resilience` and `network_fault` only read. `boundary_inputs`, `double_submit` write through
`env_seed.WriteEnv`, which owns the single Staging write gate (Deny list review, Tenant allowlist, Run id), Seed
vs Restore recipe provisioning, and Fixture/Baseline cleanup."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, WebError

from argus.core.enums import MacroOp, Severity
from argus.core.fingerprint import normalize_error_class, normalize_route
from argus.core.jsondoc import parse_json
from argus.core.models import BugObservation, JsonValue, NavMacro, ProbeResult
from argus.integrations.audits import run_in_frames
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import ProvisionedTarget, WriteEnv, WriteRefused, accepted, send
from argus.integrations.locators import LocatorMiss, resolve
from argus.integrations.macros import first_line, page_id_of, replay, run_step
from argus.integrations.monitors import INVARIANTS_JS
from argus.integrations.netlayer import Blocked, FaultKind
from argus.integrations.session import ProbeRunner, Session, SessionError
from argus.store.db import now_ms
from argus.store.navigation import macro_for_page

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


class Bound(Protocol):
    """A schema constraint shaped like codemap.impact.Constraint."""

    @property
    def field(self) -> str: ...
    @property
    def rule(self) -> str: ...
    @property
    def value(self) -> str: ...


def _not_run(probe: str, reason: str, created: tuple[str, ...] = ()) -> ProbeResult:
    return ProbeResult(probe=probe, ran=False, reason=reason, created_ids=created)


def _bug(
    route: str, title: str, symptom: str, severity: Severity, status: int | None = None, error: str | None = None
) -> BugObservation:
    return BugObservation(
        route_pattern=route, title=title, symptom=symptom, severity=severity, http_status=status, error_class=error
    )


# ---------------------------------------------------------------- read-only probes


async def _load(lease: Lease, url: str) -> None:
    await (await lease.page()).goto(url)
    await lease.network.idle(QUIET_MS)


class _Errors:
    """Uncaught errors in any frame of the Lease while the block runs."""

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
    """Open `via` then `route`, then go back, forward and reload: each must load, end on `route`, and not throw."""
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
    """Open `route` with the first call matching `match` failed (500, 429 or a timeout)."""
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


def _outside(b: Bound, skipped: list[str] | None = None) -> Sequence[tuple[JsonValue, str]]:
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
        if _NOT_A_PATTERN.fullmatch(b.value):
            return []
        return [(v, f"regex {b.value}") for v in NOT_MATCHING if pattern.search(v) is None][:1]
    n = parse_json(b.value.lstrip("<>").encode())
    if isinstance(n, bool) or not isinstance(n, int if b.rule.endswith("_length") else int | float):
        return []
    exclusive, step = b.value.startswith(("<", ">")), 1 if isinstance(n, int) else 0.01
    if b.rule == "min":
        return [(n if exclusive else round(n - step, 6), f"min {b.value}")]
    if b.rule == "max":
        return [(n if exclusive else round(n + step, 6), f"max {b.value}")]
    if b.rule not in ("min_length", "max_length") or n < 0:
        return []
    size = int(n) + (1 if b.rule == "max_length" else -1)
    if size > 65536:
        if skipped is not None:
            skipped.append(f"{b.field} {b.rule} skipped, test value exceeds 65536 characters")
        return []
    return [("x" * size, f"{b.rule} {n}")] if size >= 0 else []


async def _fuzz(
    lease: Lease, aimed: ProvisionedTarget, tries: Sequence[tuple[str, JsonValue, str]]
) -> tuple[list[BugObservation], list[str]]:
    """Send the aimed call once per (field, value, why): accepted is a Bug."""
    findings, notes = list[BugObservation](), list[str]()
    for name, value, why in tries:
        try:
            status, raw = await send(lease.network, aimed.call.method, aimed.url, aimed.with_field(name, value))
        except (Blocked, Error) as e:
            notes.append(f"{name}={value!r} not sent ({first_line(e)})")
            continue
        ok = accepted(status, raw)
        notes.append(f"{name}={value!r} {'accepted' if ok else 'refused'}")
        if ok:
            title, symptom = f"{aimed.key} accepts {name} outside {why}", f"{name} = {value} ({why}) was accepted"
            findings.append(_bug(aimed.call.path_pattern, title, symptom, Severity.MEDIUM, status))
    return findings, notes


async def boundary_inputs(
    writes: WriteEnv, lease: Lease, *, target: str, constraints: Sequence[Bound], page_id: int | None = None
) -> ProbeResult:
    """Replay the captured `target` call once per value just outside each constraint on a mutable body field."""
    nullable = {b.field.lower() for b in constraints if b.rule == "nullable"}
    skipped: list[str] = []
    cands = sorted(
        {
            (b.field, v, why)
            for b in constraints
            for v, why in _outside(b, skipped)
            if v is not None or b.field.lower() not in nullable
        },
        key=str,
    )
    if not cands and skipped:
        return _not_run("boundary_inputs", "; ".join(skipped))
    try:
        async with writes.provision(lease, target, page_id=page_id, fields={f for f, _, _ in cands}) as aimed:
            tries = [t for t in cands if t[0].lower() in aimed.mutable_fields]
            findings, notes = await _fuzz(lease, aimed, tries)
    except WriteRefused as e:
        return _not_run("boundary_inputs", str(e), e.created_ids)
    notes.extend(skipped)
    notes.extend(aimed.warnings)
    return ProbeResult(
        probe="boundary_inputs",
        ran=True,
        reason="; ".join(notes),
        findings=tuple(findings),
        created_ids=aimed.created_ids,
    )


async def double_submit(writes: WriteEnv, lease: Lease, macro: NavMacro, *, build: str | None = None) -> ProbeResult:
    """Under `writes.watch_creates`: verify a write Macro creates one undoable record, then double-click its submit."""
    last = max((i for i, st in enumerate(macro.steps) if st.op is MacroOp.CLICK), default=-1)
    submit, pid, once, why, blocked = macro.steps[last].target if last >= 0 else "", macro.target_page_id, 0, "", ""
    try:
        async with writes.watch_creates(lease) as watch:
            if not macro.writes or last < 0:
                reason = "does not write" if not macro.writes else "has no click"
                return _not_run("double_submit", f"macro {macro.name!r} {reason}")
            try:
                first = await replay(
                    writes.conn,
                    lease,
                    macro,
                    base_url=writes.base_url,
                    build=build,
                    run_id=watch.run_id,
                    allow_writes=True,
                )
                await watch.settle()
                once = len(watch.created)
                why = first.error or ("" if once else "its last click created no record a seed recipe undoes")
                if not why and not watch.missed:
                    t0 = now_ms()
                    for step in macro.steps[:last]:
                        await run_step(
                            writes.conn, lease, step, base_url=writes.base_url, fallback_page_id=pid, build=build
                        )
                        await lease.network.idle(QUIET_MS)
                    await watch.settle()
                    if len(watch.created) > once or any(c.is_write for c in lease.network.calls if c.ts_ms >= t0):
                        why = "a step before its last click writes"
                if not why and not watch.missed:
                    page = await lease.page()
                    found = await resolve(writes.conn, page, page_id_of(writes.conn, page) or pid, submit, build=build)
                    await found.target.click()
                    try:  # shortcut: a second render slower than DOUBLE_CLICK_MS also reads as blocked (a pass)
                        await found.target.click(timeout=DOUBLE_CLICK_MS)
                    except Error:
                        blocked = "second click blocked (control disabled or gone); "
                    if not await lease.network.idle(QUIET_MS, SETTLE_MS):
                        watch.missed.append(f"{macro.name}: the double click was still in flight after {SETTLE_MS} ms")
            except (LocatorMiss, Error, TimeoutError) as e:
                why = f"replay of {macro.name!r} failed: {first_line(e)}"
    except WriteRefused as e:
        return _not_run("double_submit", str(e))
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
    """What the `probe` command needs beyond its Session: a `WriteEnv` builder plus Page oracles and constraints."""

    writes: Callable[[Session], WriteEnv]
    constraints: Callable[[int], Sequence[Bound]] = lambda _page_id: ()


PROBE_NAMES = ("nav_resilience", "network_fault", "boundary_inputs", "double_submit")


def dispatcher(lease: Lease, env: ProbeEnv) -> ProbeRunner:
    """Return a `Session` probe runner bound to `env`."""

    async def here(s: Session) -> str:
        return urlsplit((await lease.page()).url).path or "/"

    async def run(s: Session, name: str, form: str | None) -> str:
        match name:
            case "nav_resilience":
                return render(await nav_resilience(lease, base_url=s.base_url, route=form or await here(s)))
            case "network_fault":
                if not form:
                    why = "name the call to fail: an operation or 'METHOD /path-glob'"
                    return render(_not_run("network_fault", why))
                return render(await network_fault(lease, base_url=s.base_url, route=await here(s), match=form))
            case "boundary_inputs":
                if not form or s.page_id is None:
                    return render(_not_run("boundary_inputs", "name the call to aim at, on a stored page"))
                return render(
                    await boundary_inputs(
                        env.writes(s), lease, target=form, page_id=s.page_id, constraints=env.constraints(s.page_id)
                    )
                )
            case "double_submit":
                macro = (
                    macro_for_page(s.conn, s.page_id, submission=True, run_id=s.run_id)
                    if s.page_id is not None
                    else None
                )
                if macro is None:
                    return render(_not_run("double_submit", "no macro leads to this page"))
                return render(await double_submit(env.writes(s), lease, macro, build=s.build))
            case _:
                raise SessionError(f"unknown probe {name!r}; registered: {', '.join(sorted(PROBE_NAMES))}")

    return run
