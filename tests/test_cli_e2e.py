"""A whole VERIFY Run driven only through the real CLI: every step is `python -m argus.surface.cli ...` in a
subprocess, on a temp workspace over the synthetic twin, as the verify skill and an explorer would type it.

The workspace holds the twin's config (its ports filled in) and git copies of its sources with a commit naming the
ticket; `admin setup` writes the guard policy, `admin setup --grafana @<file>` stores the Loki source and `map sync`
builds the code map. The runtime folder (the daemon's socket) is short and private; XDG_DATA_HOME and HOME are temp
folders; the test login goes into the vault through the Vault API; the fake acli serves the ticket and
records every Jira write in writes.jsonl. The first command starts the real daemon, which serves the rest; the test
stops it with `admin daemon-stop` and checks that no daemon process is left.

The Run: start, hydrate, plan, pre-pass, then each page claimed and explored with browser goto, snapshot and click
under the lease; the zone reports' NaN drift badge is recorded as a failed check with a bug, `bug reverify` confirms it,
the sweep's MCP calls are answered by grafana_stub over the twin's logs, the Run closes FAILED, the report stages
the verification comment, and preview, mint and publish post it: the one Jira write. Skips without Chrome or Edge,
and fails instead under ARGUS_REQUIRE_BROWSER=1. A browser-free variant runs the store ops with --no-daemon."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path

import msgspec
import pytest
from playwright.async_api import StorageState

import twin_workspace as tw
from argus.core.config import AppConfig, AuthConfig, GrafanaConfig, WorkspaceConfig, parse_config
from argus.engine.ports import ac_macro_name
from argus.integrations.vault import Vault
from argus.store import coverage, db, navigation
from argus.surface import cli
from synthetic_twin.app.server import Twin
from synthetic_twin.grafana_stub import query_loki
from twin_browser import BROWSER

acli = tw.acli  # the fake acli, serving the ticket KEY
KEY = tw.KEY
LOKI_UID = "loki-e2e"
DATASOURCES = [{"uid": LOKI_UID, "type": "loki", "name": "Loki"}, {"uid": "prom", "type": "prometheus"}]
BARE = r"^- #\d+ acceptance_criterion (\S+):"  # a criterion in a brief: the fixture ticket's need no particular data
RUN_OPS = ("run ", "plan ")  # every op of these families ends its output with `next: <step>`


class Workspace:
    """A workspace and the environment its CLI runs in; `argus(...)` runs one command there."""

    def __init__(self, root: Path, env: dict[str, str], writes: Path) -> None:
        self.root, self.env, self.writes = root, env, writes
        self.outputs: list[tuple[str, str]] = []  # (command, stdout) of every command that succeeded

    def argus(self, *argv: str, stdin: str | None = None, exit: int = 0) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            [sys.executable, "-m", "argus.surface.cli", *argv],
            cwd=self.root,
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        assert done.returncode == exit, f"argus {' '.join(argv)}: exit {done.returncode}\n{done.stdout}\n{done.stderr}"
        if exit == 0:
            self.outputs.append((" ".join(a for a in argv if a != "--no-daemon"), done.stdout))
        return done

    def out(self, *argv: str, stdin: str | None = None) -> str:
        return self.argus(*argv, stdin=stdin).stdout

    def jira_writes(self) -> list[dict[str, object]]:
        lines = self.writes.read_text(encoding="utf-8").splitlines() if self.writes.exists() else []
        return [json.loads(line) for line in lines]


def next_step(text: str) -> str:
    """The command on the output's last line, `next: <command>`."""
    last = text.rstrip("\n").splitlines()[-1]
    assert last.startswith("next: "), text
    return last.removeprefix("next: ")


def daemons(root: Path) -> list[int]:
    """Pids of argus daemons serving `root`."""
    found = []
    for proc in Path("/proc").iterdir():
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if proc.name.isdigit() and b"argus.surface.daemon" in argv and str(root).encode() in argv:
            found.append(int(proc.name))
    return found


@pytest.fixture
def runtime() -> Iterator[Path]:
    """A short XDG_RUNTIME_DIR: a Unix socket path must fit in 108 bytes."""
    path = Path(tempfile.mkdtemp(prefix="ar-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _workspace(tmp_path: Path, mapped: tw.Mapped, acli: Path, runtime: Path, cfg: WorkspaceConfig | str) -> Workspace:
    """`cfg`: the config, or the config.toml text as a user would write it."""
    root = tmp_path / "ws"
    (root / ".argus").mkdir(parents=True)
    for repo in mapped.repos:  # the git repos, with the commit naming KEY
        shutil.copytree(mapped.base / repo.root, root / repo.root)
    text = cfg if isinstance(cfg, str) else tw.config_toml(cfg)
    (root / ".argus" / "config.toml").write_text(text, encoding="utf-8")
    (tmp_path / "home").mkdir()
    env = {k: v for k, v in os.environ.items() if k != "ARGUS_NO_DAEMON"}
    env |= {"XDG_RUNTIME_DIR": str(runtime), "XDG_DATA_HOME": str(tmp_path / "data"), "HOME": str(tmp_path / "home")}
    assert len(cli.socket_path(str(root)).encode()) < 108
    return Workspace(root, env, acli.parent / "writes.jsonl")


@pytest.fixture
def ws(tmp_path: Path, mapped: tw.Mapped, acli: Path, runtime: Path, twin_ws: WorkspaceConfig) -> Iterator[Workspace]:
    yield from _stopped(_workspace(tmp_path, mapped, acli, runtime, twin_ws))


# The whole config a user writes for the acceptance Run: base_url, the source checkouts. No host
# list, sign-in check, env path, route value or sandbox setting.
MINIMAL = """[app]
base_url = "{base}"


[[source_repos]]
id = "web"
root = "web"
role = "frontend"

[[source_repos]]
id = "gateway"
root = "gateway"
role = "backend"
service_name = "atlas-gateway"

[[source_repos]]
id = "services"
root = "services"
role = "backend"
service_name = "atlas-device-service"
"""


@pytest.fixture
def minimal(tmp_path: Path, mapped: tw.Mapped, acli: Path, runtime: Path, twin: Twin) -> Iterator[Workspace]:
    yield from _stopped(_workspace(tmp_path, mapped, acli, runtime, MINIMAL.format(base=twin.origin("app"))))


def _stopped(w: Workspace) -> Iterator[Workspace]:
    try:
        yield w
    finally:
        w.argus("admin", "daemon-stop")
        deadline = time.monotonic() + 15
        while daemons(w.root) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not daemons(w.root), "an argus daemon is still running after admin daemon-stop"
        log = w.root / ".argus" / "daemon.log"
        assert not [ln for ln in (log.read_text().splitlines() if log.exists() else []) if ln.startswith("argusd:")]


def _ms(rfc3339: str) -> int:
    return int(datetime.fromisoformat(rfc3339.replace("Z", "+00:00")).timestamp() * 1000)


def sweep_replies(out: str, logs: list[dict[str, object]], grafana: GrafanaConfig) -> str:
    """Make each printed query_loki_logs call against grafana_stub and return the raw replies, in order, as the
    MCP tool gives them back: text holding a JSON list of {timestamp, line, labels} entries."""
    t, tool = grafana.tools, grafana.mcp_name(grafana.tools.query_loki)
    replies = []
    for line in out.splitlines():
        if not line.startswith(tool + " "):
            continue
        a = json.loads(line.removeprefix(tool + " "))
        assert a[t.datasource] == LOKI_UID and a[t.direction] == "backward"
        found = query_loki(logs, str(a[t.logql]), _ms(a[t.start]), _ms(a[t.end]), int(a[t.limit]))
        replies.append(json.dumps([{"timestamp": a[t.end], "line": text, "labels": {}} for text in found]))
    return json.dumps(replies)


@BROWSER
async def test_a_verify_run_through_the_cli_and_the_daemon(
    ws: Workspace, twin: Twin, twin_ws: WorkspaceConfig, personas: dict[str, StorageState]
) -> None:
    vault = Vault(ws.root / ".argus" / "vault", Path(ws.env["XDG_DATA_HOME"]) / "argus")
    vault.put("login", json.dumps(personas["admin"]).encode())

    assert "wrote " in ws.out("admin", "setup")  # guard_policy.json from config.toml; starts the daemon
    assert daemons(ws.root), "the first command did not start a daemon"
    assert f"loki 'Loki' (uid {LOKI_UID})" in ws.out("admin", "setup", "--grafana", "-", stdin=json.dumps(DATASOURCES))
    ws.out("map", "sync")

    out = ws.out("run", "start", KEY)
    run_id = re.search(r"started (run_\w+)", out)[1]  # type: ignore[index]
    assert next_step(out) == f"argus plan hydrate {run_id}"
    assert next_step(ws.out("plan", "hydrate", run_id)) == f"argus run plan {run_id} --research @<private-file>"
    facts = ws.root.parent / "research.json"
    with closing(db.connect(ws.root / ".argus" / "argus.db")) as conn:
        facts.write_text(tw.screen_facts(conn))
    facts.chmod(0o600)
    assert next_step(ws.out("run", "plan", run_id, "--research", "@" + str(facts))) == f"argus run plan {run_id}"
    assert next_step(ws.out("run", "plan", run_id)) == f"argus run prepass {run_id}"
    out = ws.out("run", "prepass", run_id)
    assert f"run {run_id} DISPATCHED" in out and "/zone-reports QUEUED prepass anomaly" in out, out
    step = next_step(out)

    bug_id = ""
    while step == f"argus run claim-page {run_id}":
        out = ws.out("run", "claim-page", run_id)
        lease, route = re.search(r"claimed lease (\S+): page (\S+)", out).groups()  # type: ignore[union-attr]
        ids = ",".join(re.findall(r"^- #(\d+) ", out, re.M))
        # the code search's page, and the units page step (its criterion has a step of its own): pre-pass verified
        assert ids or (route in ("/devices/groups", "/devices/units") and ", criterion step " not in out), out
        assert next_step(out) in (f"argus run claim-page {run_id}", f"argus run record-page {lease}")
        ws.out("browser", "goto", route, "--lease", lease)
        # the shell's navs fill a capped snapshot: the module's page is read in its iframe, by the iframe's ref
        frame = tw.ref(ws.out("browser", "snapshot", "--depth", "3", "--lease", lease), "iframe")
        snap = ws.out("browser", "snapshot", "--scope", frame, "--lease", lease)
        if route == "/zone-reports":
            assert re.search(r": Sensor drift\n\s*- paragraph \[ref=\w+\]: NaN\n", snap), snap
            ws.out("browser", "click", tw.ref(snap, r'heading "Zone reports"'), "--lease", lease)
            fail = [
                "--missing" if "criterion step" in out else "--failed",
                "drift settings unavailable" if "criterion step" in out else ids,
                "--rule",
                "Drift is numeric",
                "--expected",
                "number",
                "--bug",
                "Drift badge shows NaN",
                "--severity",
                "high",
            ]
            fail += ["--symptom", "The sensor drift badge shows NaN, expected a number", "--expect-text", "NaN"]
            out = ws.out("run", "record-page", "--lease", lease, "--done", *fail)
            bug_id = re.search(r"bug (\S+) SUSPECTED", out)[1]  # type: ignore[index]
        else:
            if route == "/devices/units":
                ws.out("browser", "click", tw.ref(snap, r'searchbox "Search units"'), "--lease", lease)
            if "criterion step" not in out:
                ws.out("browser", "eval", "document.title.length > 0", "--lease", lease, "--scope", frame)
            said = ["--verified", ids, "--checked", "the page shows its heading and rows"] if ids else []
            said += ["--no-preconditions", ",".join(acs)] if (acs := re.findall(BARE, out, re.M)) and ids else []
            if route == "/devices/units" and f"AC-{2}" in acs:
                ws.out(
                    "browser",
                    "wait",
                    "Status: All",
                    "--scope",
                    tw.ref(snap, r'paragraph(?= \[ref=\w+\]: "Status: All")'),
                    "--lease",
                    lease,
                )
                ws.out("browser", "wait", "Units", "--scope", tw.ref(snap, r'heading "Units"'), "--lease", lease)
                said += [
                    "--assert-text",
                    f"AC-{2}=Units",
                    "--rule",
                    "Status=All | Units list has heading",
                    "--expected",
                    "Units",
                ]
                refused = ws.argus("run", "record-page", "--lease", lease, "--done", *said, exit=1)
                assert "unsupported setting rule" in refused.stderr
                said = ["--missing", "no rule for the grid"]
            elif ids:
                refused = ws.argus("run", "record-page", "--lease", lease, "--done", *said, exit=1)
                assert "missing final browser text wait" in refused.stderr
                said = ["--missing", "no scoped page check"]
            out = ws.out("run", "record-page", "--lease", lease, "--done", *said)
        step = next_step(out)

    assert bug_id and step == f"argus bug reverify {bug_id} --run {run_id}"
    with closing(db.connect(ws.root / ".argus" / "argus.db")) as conn:
        (ac2,) = [o for o in coverage.for_run(conn, run_id) if o.ref == f"AC-{2}"]
        macro = navigation.macro_by_name(conn, ac_macro_name(KEY, ac2.ref, ac2.text))
        # A heading in an undeclared frame cannot establish that a grid lists units.
        assert ac2.status == "UNVERIFIED" and macro is None
    out = ws.out("bug", "reverify", bug_id, "--run", run_id)
    assert f"bug {bug_id}: CONFIRMED, reproduced\n" in out, out
    assert next_step(out) == f"argus run close --sweep {run_id}"

    calls = ws.out("run", "close", "--sweep", run_id)
    pid = next_step(calls).split("--plan-id ")[1].split()[0]
    assert next_step(calls) == f"argus run close --sweep {run_id} --plan-id {pid} --results @<file>"
    replies = sweep_replies(calls, twin.logs, twin_ws.grafana)
    assert len(json.loads(replies)) >= 1, calls
    out = ws.out("run", "close", "--sweep", "--plan-id", pid, "--results", "-", run_id, stdin=replies)
    assert "sweep VERIFIED" in out and f"run {run_id} CLOSED" in out and "QA Status: FAILED" in out, out
    assert next_step(out) == f"argus run report {run_id}"
    again = ws.argus("run", "close", run_id, exit=1)  # closed already: refused, with the step that is left
    assert again.stderr.startswith("argus: ") and next_step(again.stderr) == f"argus run report {run_id}"

    out = ws.out("run", "report", run_id)
    report = ws.root / ".argus" / "views" / f"REPORT-{run_id}.md"
    assert out.splitlines()[0] == f"report: {report}" and "QA Status: FAILED" in report.read_text(encoding="utf-8")
    draft = re.search(r"draft (draft_\w+)", out)[1]  # type: ignore[index]
    assert next_step(out) == f"nothing: {run_id} is REPORTED"

    preview = ws.out("bug", "publish", "--preview", draft)
    assert "payload sha256 " in preview and "QA Status: FAILED" in preview
    assert f"argus bug publish --mint {draft} --sha " in next_step(preview)
    publish = next_step(ws.out(*next_step(preview).split("only on their go: ")[1].split()[1:]))
    assert publish.startswith(f"argus bug publish {draft} --approve-token ")
    assert ws.jira_writes() == [], "argus wrote to Jira before the publish"
    out = ws.out(*publish.split()[1:])
    assert out.strip() == f"published {draft}: {KEY}"
    (write,) = ws.jira_writes()
    assert write["argv"][:4] == ["jira", "workitem", "comment", "create"]  # type: ignore[index]
    assert "QA Status: FAILED" in str(write["body"])

    second = ws.out("run", "start", KEY).split()[1]
    assert second != run_id
    ws.out("plan", "hydrate", second)
    ws.out("run", "plan", second)
    ws.out("run", "prepass", second)
    with closing(db.connect(ws.root / ".argus" / "argus.db")) as conn:
        (reused,) = [o for o in coverage.for_run(conn, second) if o.ref == ac2.ref]
        # A recorded check lacks fresh rule and agency proof on this Run.
        assert reused.status == "OPEN" and reused.resolved_by is None

    for command, text in ws.outputs:
        if command.startswith(RUN_OPS) or command.startswith("bug reverify"):
            next_step(text)  # asserts the last line is `next: ...`


@BROWSER
async def test_a_minimal_config_reaches_a_report_after_the_build_is_configured(
    minimal: Workspace, twin: Twin, personas: dict[str, StorageState], tmp_path: Path, acli: Path
) -> None:
    """Start with only base_url, a saved login and the source checkouts. Supply the missing version path
    on the same Run. The ':groupId' page opens on a learned value without any route configuration."""
    ws = minimal
    ticket = json.loads(json.dumps(tw.TICKET))  # DEMO-7 names no page with a route parameter: AC3 adds one
    ticket["fields"]["description"] += "\nAC3: the overview tab on /devices/groups/:groupId/overview lists its units"
    (acli / f"{KEY}.json").write_text(json.dumps(ticket), encoding="utf-8")
    vault = Vault(ws.root / ".argus" / "vault", Path(ws.env["XDG_DATA_HOME"]) / "argus")
    vault.put("login", json.dumps(personas["admin"]).encode())
    before = (ws.root / ".argus" / "config.toml").read_text(encoding="utf-8")
    setup = ws.out("admin", "setup")
    assert "argus writes only to 127.0.0.1 (app.staging_hosts, or base_url's host)" in setup, setup
    (tmp_path / "datasources.json").write_text(json.dumps(DATASOURCES), encoding="utf-8")
    ws.out("admin", "setup", "--grafana", f"@{tmp_path / 'datasources.json'}")
    ws.out("map", "sync")

    out = ws.out("run", "start", KEY)
    run_id = re.search(r"started (run_\w+)", out)[1]  # type: ignore[index]
    ws.out("plan", "hydrate", run_id)
    ws.out("run", "plan", run_id, "--research", "[]")
    ws.out("run", "plan", run_id)
    failure = ws.argus("run", "prepass", run_id, exit=1)
    assert "VERIFY stopped" in failure.stderr and "version_path" in failure.stderr
    assert "VERIFY stopped" in ws.out("run", "status", run_id)
    config = ws.root / ".argus" / "config.toml"
    assert config.read_text() == before
    before += '\n[env]\nversion_path = "/version"\n'
    config.write_text(before)
    assert "build a" in ws.out("env", "check")
    out = ws.out("run", "prepass", run_id)
    assert f"run {run_id} DISPATCHED" in out, out
    assert "no value for :" not in out, out  # every ':name' page was opened on a learned value
    assert "route values learned:" in ws.out("run", "status", run_id)
    step, opened = next_step(out), []
    while step == f"argus run claim-page {run_id}":
        out = ws.out("run", "claim-page", run_id)
        lease = re.search(r"claimed lease (\S+): page", out)[1]  # type: ignore[index]
        assert "No path to open" not in out, out
        path = re.search(r"Open it: argus browser goto (\S+) --lease", out)[1]  # type: ignore[index]
        opened.append(path)
        ws.out("browser", "goto", path, "--lease", lease)
        if "criterion step" not in out:
            ws.out("browser", "eval", "document.title.length > 0", "--lease", lease)
        ids = ",".join(re.findall(r"^- #(\d+) ", out, re.M))
        said = ["--missing", "group details not asserted"] if ids else []
        out = ws.out("run", "record-page", "--lease", lease, "--done", *said)
        step = next_step(out)
    assert any(re.fullmatch(r"/devices/groups/[^/:]+/[^/:]+", p) for p in opened), opened

    calls = ws.out("run", "close", "--sweep", run_id)
    replies = tmp_path / "replies.json"
    replies.write_text(sweep_replies(calls, twin.logs, GrafanaConfig()), encoding="utf-8")
    out = ws.out(
        "run",
        "close",
        "--sweep",
        run_id,
        "--plan-id",
        next_step(calls).split("--plan-id ")[1].split()[0],
        "--results",
        f"@{replies}",
    )
    while (step := next_step(out)).startswith("argus run close --waive"):  # what explorers left open, waived
        out = ws.out(*step.split()[1:3], step.split()[3], step.split()[4], "covered", "by", "hand")
    assert step == f"argus run report {run_id}", out
    out = ws.out("run", "report", run_id)
    assert (ws.root / ".argus" / "views" / f"REPORT-{run_id}.md").exists(), out
    assert (ws.root / ".argus" / "config.toml").read_text(encoding="utf-8") == before, "argus edited config.toml"


# ---------------------------------------------------------------- without a browser or a daemon


def test_store_ops_run_without_a_daemon(tmp_path: Path, mapped: tw.Mapped, acli: Path, runtime: Path) -> None:
    base = parse_config((tw.TWIN_DIR / "config.toml").read_text(encoding="utf-8"))
    cfg = msgspec.structs.replace(
        base,
        app=AppConfig(staging_hosts=("127.0.0.1:1",), base_url="http://127.0.0.1:1"),
        auth=AuthConfig(),
    )
    ws = _workspace(tmp_path, mapped, acli, runtime, cfg)
    Vault(ws.root / ".argus" / "vault", tmp_path / "data" / "argus").put("login", b'{"cookies": [], "origins": []}')

    ws.out("--no-daemon", "admin", "setup")
    assert ws.out("--no-daemon", "map", "sync").startswith("map synced: ")
    out = ws.out("--no-daemon", "run", "start", KEY)
    run_id = re.search(r"started (run_\w+)", out)[1]  # type: ignore[index]
    ws.out("--no-daemon", "plan", "hydrate", run_id)
    ws.out("--no-daemon", "run", "plan", run_id, "--research", "[]")
    out = ws.out("run", "plan", run_id, "--no-daemon")  # the flag may come anywhere before `--`
    assert f"run {run_id} PREPASS_RUNNING" in out and next_step(out) == f"argus run prepass {run_id}"
    status = ws.out("--no-daemon", "run", "status")  # no run named: the newest open one
    assert status.splitlines()[0].startswith(f"run {run_id} PREPASS_RUNNING") and next_step(status) == next_step(out)

    refused = ws.argus("--no-daemon", "run", "prepass", run_id, exit=3)
    assert "runs on the daemon only" in refused.stderr and refused.stderr.rstrip().splitlines()[-1].startswith("next:")
    refused = ws.argus("--no-daemon", "run", "report", run_id, exit=1)
    assert refused.stderr.startswith("argus: ") and next_step(refused.stderr) == f"argus run prepass {run_id}"
    assert not (ws.root / ".argus" / "views").exists(), "a refused report wrote a file"

    for command, text in ws.outputs:
        if command.startswith(RUN_OPS):
            next_step(text)
    with closing(db.connect(ws.root / ".argus" / "argus.db")) as conn:
        count = "SELECT count(*) FROM token_ledger WHERE kind = 'cli_output'"
        booked = conn.execute(count).fetchone()[0]
        assert booked >= 5  # map sync, run start, plan hydrate, run plan, run status; never the refused report
        ws.out("--no-daemon", "ping")
        assert conn.execute(count).fetchone()[0] == booked
    assert not daemons(ws.root) and not os.path.exists(cli.socket_path(str(ws.root)))
    assert ws.jira_writes() == []
