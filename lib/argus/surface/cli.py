"""`argus`, the thin client (spec section 12.2). It imports standard-library modules only (socket, struct, json, os,
sys, zlib, time, importlib; a test pins the list) and nothing else of argus, so a command the daemon serves starts
fast. Without a daemon it loads the op's handler named in OPS through importlib, the one place that is allowed."""

import importlib

DAEMON_ONLY = 1  # needs the daemon's browser: refused, exit 3, when no daemon can serve it
READS_STDIN = 2  # can read standard input (the `-` value of --results, --resolve, --paste, --grafana, or the body)

_RUN, _MISC, _BROWSER = "argus.surface.cmd_run:", "argus.surface.cmd_misc:", "argus.surface.browser:"
_ADMIN, _DAEMON = "argus.surface.admin:", "argus.surface.daemon:"

# op -> ("module:function", flags). An op is one or two words of argv; `run close --abort` is the op `run abort`.
OPS: dict[str, tuple[str, int]] = {
    "env check": (_RUN + "env_check", 0),
    "seed setup": (_BROWSER + "seed_setup", DAEMON_ONLY),
    "seed teardown": (_BROWSER + "seed_teardown", DAEMON_ONLY),
    "plan hydrate": (_RUN + "plan_hydrate", READS_STDIN),
    "run start": (_RUN + "run_start", 0),
    "run plan": (_RUN + "run_plan", 0),
    "run prepass": (_BROWSER + "run_prepass", DAEMON_ONLY),
    "run claim-page": (_RUN + "run_claim_page", 0),
    "run record-page": (_RUN + "run_record_page", 0),
    "run close": (_RUN + "run_close", READS_STDIN),
    "run abort": (_BROWSER + "run_abort", DAEMON_ONLY),
    "run status": (_RUN + "run_status", 0),
    "run report": (_RUN + "run_report", 0),
    "run compile-spec": (_RUN + "run_compile_spec", 0),
    "inbox": (_RUN + "inbox", 0),
    "browser goto": (_BROWSER + "browser_goto", DAEMON_ONLY),
    "browser snapshot": (_BROWSER + "browser_snapshot", DAEMON_ONLY),
    "browser click": (_BROWSER + "browser_click", DAEMON_ONLY),
    "browser fill": (_BROWSER + "browser_fill", DAEMON_ONLY),
    "browser select": (_BROWSER + "browser_select", DAEMON_ONLY),
    "browser press": (_BROWSER + "browser_press", DAEMON_ONLY),
    "browser wait": (_BROWSER + "browser_wait", DAEMON_ONLY),
    "browser eval": (_BROWSER + "browser_eval", DAEMON_ONLY),
    "browser screenshot": (_BROWSER + "browser_screenshot", DAEMON_ONLY),
    "probe": (_BROWSER + "probe", DAEMON_ONLY),
    "map sync": (_MISC + "map_sync", READS_STDIN),
    "map impact": (_MISC + "map_impact", 0),
    "map dossier": (_MISC + "map_dossier", 0),
    "bug search": (_MISC + "bug_search", 0),
    "bug attach-logs": (_MISC + "bug_attach_logs", READS_STDIN),
    "bug reverify": (_BROWSER + "bug_reverify", DAEMON_ONLY),
    "bug update": (_MISC + "bug_update", 0),
    "bug publish": (_MISC + "bug_publish", 0),
    "ci triage": (_MISC + "ci_triage", READS_STDIN),
    "nav stats": (_MISC + "nav_stats", 0),
    "nav heal": (_BROWSER + "nav_heal", DAEMON_ONLY),
    "auth login": (_BROWSER + "auth_login", DAEMON_ONLY),
    "auth status": (_BROWSER + "auth_status", DAEMON_ONLY),
    "feedback analyze": (_MISC + "feedback_analyze", 0),
    "admin quota": (_MISC + "admin_quota", 0),
    "admin gc": (_MISC + "admin_gc", 0),
    "admin migrate-v1": (_MISC + "admin_migrate_v1", 0),
    "admin clean-diag": (_MISC + "admin_clean_diag", 0),
    "admin setup": (_ADMIN + "admin_setup", READS_STDIN),
    "admin doctor": (_ADMIN + "admin_doctor", 0),
    "admin daemon-stop": (_DAEMON + "daemon_stop", DAEMON_ONLY),
    "ping": (_MISC + "ping", 0),
}


def daemon_only(op: str) -> bool:
    return bool(OPS[op][1] & DAEMON_ONLY)


def reads_stdin(op: str) -> bool:
    return bool(OPS[op][1] & READS_STDIN)


def split(argv: list[str]) -> tuple[str, list[str]]:
    """argv after the program name -> (op, the op's own arguments). ValueError for an unknown command."""
    if argv and argv[0] in OPS:
        op, rest = argv[0], argv[1:]
    elif len(argv) > 1 and f"{argv[0]} {argv[1]}" in OPS:
        op, rest = f"{argv[0]} {argv[1]}", argv[2:]
    else:
        raise ValueError(f"unknown command: {' '.join(argv[:2]) or '(none)'}")
    options = rest[: rest.index("--")] if "--" in rest else rest
    if op == "run close" and "--abort" in options:
        rest.remove("--abort")
        op = "run abort"
    return op, rest


def resolve(op: str) -> object:
    """The op's handler, imported now. KeyError for an unknown op; callers narrow the result with callable()."""
    target = OPS[op][0]
    module, _, name = target.partition(":")
    fn = getattr(importlib.import_module(module), name)
    if not callable(fn):
        raise TypeError(f"{target} is not callable")
    return fn
