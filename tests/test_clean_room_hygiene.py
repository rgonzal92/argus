"""Clean-room rules (ADR 0004) on every file git would track: reserved hosts only, no ticket keys,
addresses, private IPs or home paths, and, when the Brain's deny-term list is on this machine, no deny term.
Findings name the file and line, never the matched text."""

import os
import re
import subprocess
from pathlib import Path

import pytest

from conftest import ROOT

DENY_TERMS = Path(os.environ.get("ARGUS_DENY_TERMS", "~/.local/share/qa-sdet-brain/deny-terms.txt")).expanduser()
SKIP = {"uv.lock", "tests/synthetic_twin/package-lock.json"}  # public package index URLs only
URL_HOST = re.compile(r"\b(?:https?|wss?)://(?:[^/\s@]*@)?([A-Za-z0-9.-]+)")
BARE_HOST = re.compile(
    r"(?<![\w./-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:com|net|org|io|dev|cloud|internal|corp|local|test|ai|co|us))\b",
    re.I,
)
EMAIL = re.compile(r"\b[\w.+-]+@([\w-]+(?:\.[\w-]+)+)\b")
IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
TICKET = re.compile(r"\b([A-Z][A-Z0-9]{1,14})-\d+\b")
# UNIT: the synthetic twin's live-command unit, TEST-UNIT-01
PUBLIC_KEY_PREFIXES = {"ADR", "SHA", "UTF", "ISO", "RFC", "PEP", "CVE", "DEMO", "PROJ", "TOOL", "UNIT"}
HOME = re.compile(r"/(?:home|Users)/(?!you\b)[^\s/`'\")]+")
OK_IPS = {"127.0.0.1", "127.0.0.2", "0.0.0.0"}  # loopback: the redirect tests need a second origin
RESERVED_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0"})
RESERVED_HOST_SUFFIXES = (".example.com", ".example.org", ".example.net", ".test", ".localhost", ".invalid")


def is_reserved_host(host: str) -> bool:
    h = host.lower().rstrip(".")
    return (
        h in RESERVED_HOSTS or h in {"example.com", "example.org", "example.net"} or h.endswith(RESERVED_HOST_SUFFIXES)
    )


def _files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return [ROOT / f for f in out.split("\0") if f and f not in SKIP and (ROOT / f).is_file()]


def _text(path: Path) -> str | None:
    data = path.read_bytes()
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace")


def _deny_patterns() -> list[re.Pattern[str]]:
    pats = []
    for raw in DENY_TERMS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if len(line) > 2 and line.startswith("/") and line.endswith("/"):
            pats.append(re.compile(line[1:-1], re.I))
        else:
            pats.append(re.compile(re.escape(line), re.I))
    return pats


def structural_findings(text: str) -> list[tuple[int, str]]:
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        hosts = URL_HOST.findall(line) + BARE_HOST.findall(line) + EMAIL.findall(line)
        if any(not is_reserved_host(h) for h in hosts):
            found.append((n, "host outside the reserved set"))
        if any(ip not in OK_IPS for ip in IPV4.findall(line)):
            found.append((n, "IP address"))
        if any(k not in PUBLIC_KEY_PREFIXES for k in TICKET.findall(line)):
            found.append((n, "ticket-key-shaped string"))
        if HOME.search(line):
            found.append((n, "home directory path"))
    return found


def test_structural_rules() -> None:
    problems = []
    for path in _files():
        rel = str(path.relative_to(ROOT))
        problems += [f"{rel}: file path: {why}" for _, why in structural_findings(rel.replace("/", " "))]
        text = _text(path)
        if text is not None and path != Path(__file__).resolve():  # this file holds bad samples on purpose
            problems += [f"{rel}:{n}: {why}" for n, why in structural_findings(text)]
    assert not problems, "\n".join(problems)


def test_no_brain_deny_term() -> None:
    if not DENY_TERMS.is_file():
        pytest.skip("no deny-term list on this machine")
    pats = _deny_patterns()
    problems = []
    for path in _files():
        if any(p.search(str(path.relative_to(ROOT))) for p in pats):
            problems.append(f"{path.relative_to(ROOT)} (file path)")
        text = _text(path)
        if text is None:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if any(p.search(line) for p in pats):
                problems.append(f"{path.relative_to(ROOT)}:{n}")
    assert not problems, "deny term found (terms not shown):\n" + "\n".join(problems)


def test_no_brain_files_in_the_repo() -> None:
    names = [p.name for p in ROOT.rglob("*") if ".venv" not in p.parts and ".git" not in p.parts]
    assert not [n for n in names if n.startswith("brain.db") or n == "deny-terms.txt"]


def test_the_rules_fire() -> None:
    bad = "see https://intranet.corp-site.com and 10.1.2.3 and ABC-12 at /home/someone/x and me@corp-site.com"
    kinds = {why for _, why in structural_findings(bad)}
    assert kinds == {"host outside the reserved set", "IP address", "ticket-key-shaped string", "home directory path"}
    assert structural_findings("https://app.staging.example.com/x PROJ-1 127.0.0.1 /home/you") == []
