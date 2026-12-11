"""The Python side of the synthetic twin "Atlas Ops" (tests/synthetic_twin/README.md): a thin bridge to its Node
server. `running()` starts `node server/dist/index.js --ephemeral`, which binds five 127.0.0.1:0 origins
(app = the shell, main, config_tool, analytics, login) and prints them as one JSON line; `Twin` reads and changes
the server's in-memory state through its loopback-only `/__test__/*` endpoints.

`ensure_built()` installs (`npm ci`) and builds (`npm run build`) the workspace once, under a file lock, when either
is missing or older than its sources, so a fresh checkout needs only Node and npm on PATH.

Planted defects, one per capability that must find it (spec section 14, README "Planted defects"):
  hydration-mismatch console error on /zone-reports                       -> monitor
  drift badge shows NaN on /zone-reports                                  -> monitor
  readonly persona can DELETE /api/config-transfers/:id                   -> probe_auth_matrix
  CreateUnitCheck has no idempotency: a double submit books twice         -> probe_double_submit
  RunUnitDiagnostics returns accepted, then fails in the background, logging the trace id -> pre-close sweep
  build b renames the schedule-check button's test id                     -> locator heal
  UpdateUnitSettings accepts airflowLimit 201..299 the validator forbids  -> probe_boundary_inputs
  table.wide-report on /zone-reports overflows at 390 px                  -> pre-pass layout check
  a failed ZoneReportStats throws an uncaught TypeError on /zone-reports -> probe_network_fault

CreateUnit / DeleteUnit and CreateUnitCheck / DeleteUnitCheck (admin only) give the write probes seed recipes.
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

TWIN_DIR = Path(__file__).resolve().parent.parent

ROUTES = (
    "/",
    "/activity",
    "/admin/alerts",
    "/admin/devices",
    "/admin/organization",
    "/admin/users",
    "/admin/users/:userId",
    "/alerts",
    "/analytics",
    "/analytics/energy",
    "/analytics/overview",
    "/config-tool",
    "/config-tool/presets",
    "/config-tool/transfer",
    "/detached/devices/:deviceId/:tabId",
    "/devices/groups",
    "/devices/groups/:groupId/:tabId",
    "/devices/units",
    "/devices/units/:unitId/:tabId",
    "/logout",
    "/map",
    "/profile",
    "/reports",
    "/schedule/day-plans",
    "/schedule/day-plans/:dayPlanId/:tabId",
    "/schedule/tasks",
    "/system/banners",
    "/system/organizations",
    "/system/users",
    "/zone-reports",
)
GRAPHQL_OPERATIONS = (
    # queries
    "Me",
    "Organizations",
    "ActiveBanners",
    "Units",
    "UnitDetail",
    "SharedViews",
    "Groups",
    "GroupDetail",
    "ScheduledTasks",
    "DayPlans",
    "DayPlanDetail",
    "Alerts",
    "ReportPreview",
    "ZoneReportStats",
    "ActivityHistory",
    "CommandHistory",
    "AdminOrganization",
    "AdminAlertRules",
    "AdminUsers",
    "SystemOrganizations",
    "SystemUsers",
    "SystemBanners",
    "AnalyticsSummary",
    # mutations
    "UpdateUnitSettings",
    "CreateUnit",
    "DeleteUnit",
    "BulkUpdateUnits",
    "BulkDecommissionUnits",
    "CreateUnitCheck",
    "DeleteUnitCheck",
    "RunUnitDiagnostics",
    "SaveSharedView",
    "RenameSharedView",
    "DeleteSharedView",
    "CreateGroup",
    "UpdateGroupMode",
    "CreateScheduledTask",
    "CreateDayPlan",
    "AcknowledgeAlert",
    "SendCommand",
    "UpdateOrganizationField",
    "SaveAdminAlertRules",
    "SaveSystemBanner",
    "UpdateProfilePreferences",
    "ChangePassword",
    # subscriptions
    "UnitStatusUpdated",
    "CommandUpdated",
)
REST_ENDPOINTS = (
    "GET /me",
    "GET /api/token",
    "GET /api/config-transfers",
    "GET /api/config-transfers/:p",
    "POST /api/config-transfers",
    "DELETE /api/config-transfers/:p",
    "GET /api/config-presets",
    "POST /api/reports/pdf",
)
PERSONAS = ("admin", "readonly")
PASSWORDS = {"admin": "atlas-admin", "readonly": "atlas-readonly"}
ORGANIZATIONS = ("org-central", "org-utc", "org-coastal")
SERVICES = ("atlas-gateway", "atlas-device-service")
ROLES = ("app", "main", "config_tool", "analytics", "login")
LIVE_UNIT = "TEST-UNIT-01"

_APPS = ("shell", "main", "config-tool", "analytics")
_SKIP = {"node_modules", "dist"}


def _newest_source() -> float:
    newest = (TWIN_DIR / "package-lock.json").stat().st_mtime
    for top in (TWIN_DIR / "web", TWIN_DIR / "server"):
        for d, dirs, files in os.walk(top):
            dirs[:] = [x for x in dirs if x not in _SKIP]
            for f in files:
                newest = max(newest, os.stat(os.path.join(d, f)).st_mtime)
    return newest


def _outputs() -> list[Path]:
    return [TWIN_DIR / "web" / "dist" / a / "index.html" for a in _APPS] + [TWIN_DIR / "server" / "dist" / "index.js"]


def ensure_built() -> None:
    """`npm ci` when node_modules is missing or older than the lockfile, `npm run build` when an output is missing or
    older than the newest source; once, under an exclusive lock shared by every process on this machine."""
    npm = shutil.which("npm")
    if npm is None or shutil.which("node") is None:
        raise RuntimeError("the synthetic twin needs Node and npm on PATH (see tests/synthetic_twin/README.md)")
    lock_path = (
        Path(tempfile.gettempdir())
        / f"argus-atlas-build-{hashlib.sha256(str(TWIN_DIR).encode()).hexdigest()[:12]}.lock"
    )
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        modules = TWIN_DIR / "node_modules" / ".package-lock.json"
        if not modules.exists() or modules.stat().st_mtime < (TWIN_DIR / "package-lock.json").stat().st_mtime:
            subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=TWIN_DIR, check=True, capture_output=True)
        outputs = _outputs()
        if any(not o.exists() for o in outputs) or min(o.stat().st_mtime for o in outputs) < _newest_source():
            subprocess.run([npm, "run", "build"], cwd=TWIN_DIR, check=True, capture_output=True)


class Twin:
    """One running Atlas Ops server. State lives in the Node process: every read is a fresh snapshot (a copy; edit
    it through `patch`), and the setters change the server at once."""

    def __init__(self, proc: "subprocess.Popen[str]", ports: dict[str, int]) -> None:
        self._proc = proc
        self.ports = ports

    def origin(self, role: str) -> str:
        return f"http://127.0.0.1:{self.ports[role]}"

    # ---------------------------------------------------------------- the /__test__ API
    def _call(self, method: str, path: str, body: object = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self.origin('app')}/__test__/{path}",
            data=data,
            method=method,
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read() or b"null")

    def state(self) -> dict[str, Any]:
        """The whole server state (README / server/src/testApi.ts): settings, logs, sessions and every collection."""
        result: dict[str, Any] = self._call("GET", "state")
        return result

    def _set(self, **fields: object) -> None:
        self._call("POST", "state", fields)

    def patch(self, collection: str, id_: str, fields: dict[str, Any] | None) -> Any:
        """Merge `fields` into a record (creating it if absent); None deletes it."""
        return self._call("POST", "patch", {"collection": collection, "id": id_, "fields": fields})

    def drop_sessions(self) -> None:
        self._call("POST", "drop-sessions", {})

    def disconnect_websockets(self) -> int:
        closed: int = self._call("POST", "disconnect-ws", {})["closed"]
        return closed

    def emit_status(self, unit_id: str, status: str) -> dict[str, Any]:
        unit: dict[str, Any] = self._call("POST", "emit-status", {"unitId": unit_id, "status": status})
        return unit

    # ---------------------------------------------------------------- settings
    @property
    def build(self) -> str:
        return str(self.state()["build"])

    @build.setter
    def build(self, value: str) -> None:
        self._set(build=value)

    @property
    def cookie_max_age(self) -> int | None:
        value = self.state()["cookieMaxAge"]
        return None if value is None else int(value)

    @cookie_max_age.setter
    def cookie_max_age(self, value: int | None) -> None:
        self._set(cookieMaxAge=value)

    @property
    def env_gated(self) -> bool:
        return bool(self.state()["envGated"])

    @env_gated.setter
    def env_gated(self, value: bool) -> None:
        self._set(envGated=value)

    # ---------------------------------------------------------------- snapshots
    @property
    def logs(self) -> list[dict[str, object]]:
        """What the fake Loki serves: [{ts_ms, service_name, line}]."""
        logs: list[dict[str, object]] = self.state()["logs"]
        return logs

    def __getattr__(self, name: str) -> dict[str, Any]:
        """Any other state key as a snapshot, snake_case for camelCase: sessions, idp_sessions, tokens, units,
        unit_checks, config_transfers, groups, tasks, alerts, activity, commands, users, organizations, …"""
        if name.startswith("_"):
            raise AttributeError(name)
        key = re.sub(r"_([a-z])", lambda m: m.group(1).upper(), name)
        state = self.state()
        if key not in state:
            raise AttributeError(name)
        value: dict[str, Any] = state[key]
        return value


def route_of(path: str) -> str | None:
    """The route pattern a concrete path belongs to."""
    for route in ROUTES:
        pattern = "^" + re.sub(r":\w+", r"[^/]+", route) + "/?$"
        if re.match(pattern, path):
            return route
    return None


@contextlib.contextmanager
def running(build: str = "a") -> Iterator[Twin]:
    """Serve the twin on five ephemeral ports for the duration of a test."""
    ensure_built()
    proc = subprocess.Popen(
        ["node", "server/dist/index.js", "--ephemeral", "--build", build],
        cwd=TWIN_DIR,
        stdin=subprocess.PIPE,  # the server exits when its stdin closes, so it never outlives this process
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line: list[str] = []
        reader = threading.Thread(target=lambda: line.append(proc.stdout.readline() if proc.stdout else ""))
        reader.start()
        reader.join(10)
        if not line or not line[0]:
            raise RuntimeError("the Atlas Ops server did not print its ports within 10 s")
        yield Twin(proc, {k: int(v) for k, v in json.loads(line[0])["ports"].items()})
    finally:
        with contextlib.suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the synthetic twin on ephemeral ports")
    parser.add_argument("--build", choices=("a", "b"), default="a")
    args = parser.parse_args()
    with running(args.build) as twin:
        print("  ".join(f"{r} {twin.origin(r)}" for r in ROLES), flush=True)
        threading.Event().wait()


if __name__ == "__main__":
    main()
