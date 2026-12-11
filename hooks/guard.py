"""The argus guard (spec 11) for every hook event, via hooks/gate.sh; json, os, re, sys and time only (spec 12.4).
A malformed policy denies every fenced call, a guard error denies calls that look fenced, a command nested too
deep to read is denied whatever it looks like; it never approves."""

import json
import os
import re
import sys
import time

Hit = tuple[str, str, str]  # (pass | deny | ask, rule, reason)
Doc = tuple[str, list[list[str]]]  # a heredoc or here-string text, and the commands that may read it
PASS: Hit = ("pass", "", "")


# ----------------------------------------------- hook I/O: the only code that knows Claude Code's JSON shapes
def field(d: object, key: str) -> str:
    return v if isinstance(d, dict) and isinstance(v := d.get(key), str) else ""


def emit(decision: str, reason: str) -> None:
    out = {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}
    sys.stdout.write(json.dumps({"hookSpecificOutput": out}))


_ACLI = ["workitem view", "workitem search", "workitem list-watchers", "workitem comment list", "workitem link list"]
_ACLI += ["workitem attachment list", "project list", "project view", "auth status", "workitem create --generate-json"]
_MASKS = [r"(?i)(authorization|cookie|set-cookie|x-api-key)\s*[:=]\s*\S+", r"(?i)bearer\s+[a-z0-9._-]+"]  # setup's
_LOG_MASKS = [
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*",
    r"(?i)\b[a-z][a-z0-9+.-]{1,15}://[^/\s:@]+:[^/\s@]+@",
    r"(?<!\S)(?:-u|--user|--proxy-user|--password)[ =]+\S+",
]  # always on; a key is found inside a longer name (GITHUB_TOKEN=) and through JSON quotes ("password": "x")
_LOG_MASKS += [r"""(?i)(?:token|api_?key|passw(?:or)?d|pwd|secret)\w*["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|\S+)"""]
_LISTS = {
    "jira.acli_read_commands": _ACLI,
    "jira.mcp_tool_patterns": ["mcp__*jira*", "mcp__*atlassian*"],
    "jira.mcp_read_tools": [],
    "grafana.mcp_tool_patterns": ["mcp__*grafana*"],
    "grafana.read_tools": ["list_datasources", "query_loki_logs"],
    "grafana.bounded_tools": ["query_loki_logs"],  # tools whose calls need a limit and a time range
    "grafana.range_keys": ["startRfc3339", "endRfc3339"],
    "secrets.deny_paths": [".argus/vault/", ".argus/approvals/", "~/.local/share/argus/"],
    "secrets.mask_patterns": _MASKS,
}
_INTS = {"grafana.max_limit": 50, "grafana.max_range_s": 3600, "breaker.max_consecutive_failures": 5}
_TEXTS = {"grafana.limit_key": "limit", "approvals.dir": ".argus/approvals"}


class Policy:
    """guard_policy.json over the defaults; Policy(None) is the defaults with no staging host at all."""

    def __init__(self, raw: object) -> None:
        self.lists, self.ints, self.texts = dict(_LISTS), dict(_INTS), dict(_TEXTS)
        self.staging: list[str] = []
        if raw is None:
            return
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise ValueError("version: expected 1")
        hosts = raw.get("staging_hosts")
        self.staging = [h for h in hosts if isinstance(h, str) and split_host(h) and "@" not in h] if hosts else []
        if not self.staging or self.staging != hosts:
            raise ValueError("staging_hosts")
        for name in [*self.lists, *self.ints, *self.texts]:
            sec, key = name.split(".")
            if not isinstance(s := raw.get(sec, {}), dict):
                raise ValueError(sec)
            v = s.get(key)
            if name in self.lists and isinstance(v, list) and all(isinstance(x, str) for x in v):
                self.lists[name] = v
            elif name in self.ints and isinstance(v, int) and not isinstance(v, bool):
                self.ints[name] = v
            elif name in self.texts and isinstance(v, str) and v:
                self.texts[name] = v
            elif v is not None:
                raise ValueError(name)
        if len(self.lists["grafana.range_keys"]) != 2:
            raise ValueError("grafana.range_keys")


def glob(pat: str, s: str) -> bool:  # '*' any run, '?' one character; ok[j]: the pattern so far matches s[:j]
    if {"*", "?"}.isdisjoint(pat) or s[:1] == "." != pat[:1]:  # like the shell, only a dot matches a first dot
        return pat == s
    ok = [True] + [False] * len(s)
    for ch in pat:
        if ch == "*":
            ok = [True in ok[: j + 1] for j in range(len(s) + 1)]
        else:
            ok = [False] + [ok[j] and ch in ("?", s[j]) for j in range(len(s))]
    return ok[-1]


def split_host(text: str) -> tuple[str, int | None] | None:
    """(host, port) as urlsplit('//' + text) reads it in core.config._split_host; None when malformed."""
    hp = text.rpartition("@")[2]
    v6 = hp[:1] == "["
    host, br, port = hp[1:].partition("]") if v6 else hp.partition(":")
    port = (port[1:] if port[:1] == ":" else "x" if port or not br else "") if v6 else port
    host = host.lower().rstrip(".")
    if not host or any(c in text for c in "/?#") or (not v6 and ("[" in hp or "]" in hp)):
        return None
    if port and not (port.isdigit() and port.isascii() and int(port) <= 65535):
        return None
    return host, int(port) if port else None


def host_allowed(entry: str, netloc: str) -> bool:
    """core.config.host_allowed: same host, case-insensitive; an entry without a port admits any port."""
    want, got = split_host(entry), split_host(netloc)
    return bool(want and got and "@" not in entry and want[0] == got[0] and want[1] in (None, got[1]))


def rfc3339(v: object) -> float | None:
    """'2026-12-10T10:00:00.5+02:00' -> epoch seconds; None unless it is a full RFC 3339 date-time."""
    if not isinstance(v, str) or len(v) < 20 or v[4] + v[7] + v[13] + v[16] != "--::" or v[10] not in "Tt ":
        return None
    nums, rest = [v[0:4], v[5:7], v[8:10], v[11:13], v[14:16], v[17:19]], v[19:]
    frac = rest[1:].rstrip("Zz").partition("+")[0].partition("-")[0] if rest[:1] == "." else "0"
    rest = rest[1 + len(frac) :] if rest[:1] == "." else rest
    off = "0000" if rest in ("Z", "z") else rest[1:3] + rest[4:] if len(rest) == 6 and rest[3] == ":" else "x"
    if rest[:1] not in "+-Zz" or not all(n.isdigit() and n.isascii() for n in [*nums, frac, off]):
        return None
    y, mo, d, h, mi, s = map(int, nums)
    if not (1 <= mo <= 12 and 1 <= d <= 31 and h < 24 and mi < 60 and s < 61):
        return None
    era, yoe = divmod(y - (mo <= 2), 400)  # days from civil (H. Hinnant)
    days = era * 146097 + yoe * 365 + yoe // 4 - yoe // 100 + (153 * (mo + (-3 if mo > 2 else 9)) + 2) // 5 + d - 1
    off_s = (int(off[:2]) * 3600 + int(off[2:]) * 60) * (-1 if rest[:1] == "-" else 1)
    return (days - 719468) * 86400 + h * 3600 + mi * 60 + s + float("0." + frac) - off_s


def lex(text: str) -> tuple[list[list[str]], list[int], list[str], list[str], list[tuple[int, str]]]:
    """(commands, their pipelines, redirect targets, $(...) and `...` bodies, (pipeline, heredoc)); '$' is dynamic."""
    segs, words, cur, docs = list[list[str]](), list[str](), list[str](), list[tuple[str, bool, str, int]]()
    redirs, subs, texts, pids, pid = list[str](), list[str](), list[tuple[int, str]](), list[int](), 0
    redir, i, n, started, quoted = "", 0, len(text), False, False
    while i <= n:
        c = text[i] if i < n else "\n"
        if c in " \t<>;&|()\n":
            if started and not (c in "<>" and "".join(cur).isdigit()):  # not the 2 of 2>&1
                if redir in ("<<", "<<-"):  # a heredoc's delimiter: its body starts on the next line
                    docs.append(("".join(cur), quoted, redir, pid))
                elif redir == "<<<":
                    texts.append((pid, "".join(cur)))
                else:
                    (redirs if redir else words).append("".join(cur))
            cur, started, quoted, redir = ["$"] * (c == ")"), False, False, "" if started else redir  # $(..)x: dynamic
            if c in "<>":
                redir = re.findall(r"<<-|[<>][<>&|]*", text[i : i + 9])[0]  # <<- strips the body's leading tabs
                i += len(redir) - 1
            elif c not in " \t":
                segs, pids = segs + [words] * bool(words), pids + [pid] * bool(words)
                pid += c != "|" or "|" in text[max(i - 1, 0) : i + 2].replace("|", "", 1)  # a pipe (not ||) keeps it
                words, redir = [], ""
                for delim, q, op, p in docs if c == "\n" else []:  # each body runs to its delimiter's own line
                    m = re.compile(("^\t*" if op == "<<-" else "^") + re.escape(delim) + "$", re.M).search(text, i + 1)
                    body, i = (text[i + 1 : m.start()], m.end()) if m else (text[i + 1 :], n)
                    texts.append((p, body))  # an unquoted delimiter: the body's $(...) runs
                    subs += [body] if not q and ("$(" in body or "`" in body) else []
                docs = [] if c == "\n" else docs
            i += 1
        elif c == "#" and not started:
            i = n if (j := text.find("\n", i)) < 0 else j
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            body = text[i + 1 : j]
            cur.append(body.replace('\\"', '"'))
            subs += [body] if "$(" in body or "`" in body else []
            started, quoted, i = True, True, min(j + 1, n)
        elif c in "'`":
            j = n if (j := text.find(c, i + 1)) < 0 else j
            cur.append(text[i + 1 : j] if c == "'" else text[i : j + 1])
            subs += [text[i + 1 : j]] if c == "`" else []
            started, quoted, i = True, True, min(j + 1, n)
        elif c == "\\":
            cur.append(text[i + 1 : i + 2].strip("\n"))
            started, quoted, i = started or text[i + 1 : i + 2] != "\n", True, min(i + 2, n)
        else:
            cur.append(c)
            started, i = True, i + 1
    return segs, pids, redirs, subs, texts


def runs(c: list[str], *progs: str) -> list[list[str]]:
    """The words after every word naming one of these programs (or `-m argus...`): wrappers cannot hide them."""
    hits = [k + 1 for k, w in enumerate(c) if os.path.basename(w) in progs]
    hits += [k + 2 for k, w in enumerate(c[:-1]) if "argus" in progs and w == "-m" and c[k + 1].startswith("argus")]
    return [c[k:] for k in hits]


def parse(text: str, depth: int = 0) -> tuple[list[list[str]], list[str], list[Doc]]:
    """Commands, redirection targets and heredoc texts, four levels into sh -c, eval, $(...), `...` and shell input;
    a body nested deeper raises, so the call fails closed."""
    cmds, pids, redirs, subs, texts = lex(text)
    for c in cmds:
        subs += [" ".join(a) for a in runs(c, "eval")]
        for a in runs(c, *_SHELLS):
            at = [k for k, w in enumerate(a[:-1]) if w[:1] == "-" and w[1:2] != "-" and "c" in w]
            subs += [a[at[0] + 1]] if at else []
    own = {p: [c for c, q in zip(cmds, pids, strict=True) if q == p] for p, _ in texts}  # a heredoc's readers:
    own = {p: m if m and m[0][0] not in ("done", "fi", "}", "esac") else cmds for p, m in own.items()}  # its pipe
    fed = [t for p, t in texts if any(runs(c, *_SHELLS) or c[0] in (".", "source") for c in own[p])]  # shell input
    loose = [t for _, t in texts if t not in fed] if "((" in text or "$[" in text else []  # arithmetic: its << was one
    pairs = [(t, own[p]) for p, t in texts]  # (text, the commands that may read it)
    if (subs or fed) and depth >= 4:
        raise RecursionError("commands nested too deep to check")
    for s, d in [(s, depth + 1) for s in subs + fed] + [(s, depth) for s in loose]:  # a mis-read << nests nothing
        more, r, t = parse(s, d)
        cmds, redirs, pairs = cmds + more, redirs + r, pairs + t
    return cmds, redirs, pairs


def opt(a: list[str], name: str) -> str | None:
    for k, w in enumerate(a):
        if w == name or w.startswith(name + "="):
            return w[len(name) + 1 :] if w != name else a[k + 1] if k + 1 < len(a) else ""
    return None


def safe_id(s: str) -> bool:
    return 0 < len(s) <= 128 and s[0] != "." and all(ch.isascii() and (ch.isalnum() or ch in "_-.") for ch in s)


def _asks_help(a: list[str]) -> bool:
    """acli is cobra: a free --help or -h prints help and runs nothing (spec 11.2 fence 1 says when it is free)."""
    a = a[: a.index("--")] if "--" in a else a  # after `--` it is an argument
    free = any(w in ("--help", "-h") and (k == 0 or a[k - 1][:1] != "-" or "=" in a[k - 1]) for k, w in enumerate(a))
    return free and not any(set(w) & set("$`*?[{") for w in a)


def _operands(prog: str, a: list[str]) -> tuple[list[int], int]:
    """Indexes of the path operands of a grep, rg, ag, fd, tree or find, and of the pattern (-1: none, or -e, -f)."""
    if prog == "find":  # the paths come before the expression; -H, -L and -P may come first
        end = next((k for k, w in enumerate(a) if w[:1] in "-(!)," and w not in ("-H", "-L", "-P")), len(a))
        return [k for k in range(end) if a[k] not in ("-H", "-L", "-P")], -1
    kind = {"tree": "tree", "fdfind": "fd"}.get(prog, prog)  # fdfind: fd's name in Debian and Ubuntu
    s = {"rg": "ABCEMTdefgjmrt", "ag": "ABCGgmpW", "fd": "cdEejoStxX", "tree": "LIPoHT"}.get(kind, "ABCDdefgmtJKMNO")
    end, long = a.index("--") if "--" in a else len(a), _LONG + _OWN.get(kind, "")  # s, long: they take a value
    vals = {k + 1 for k, w in enumerate(a[:end]) if f" {w} " in long or re.fullmatch(f"-[^-{s}]*[{s}]", w)}  # -rnm 1
    pos = [k for k, w in enumerate(a) if k not in vals and (w[:1] != "-" or w == "-" or k > end)]
    given = kind not in ("ag", "fd") and any(re.match(f"--(regexp|files?)(=|$)|-[^-{s}]*[ef]", w) for w in a[:end])
    given = given or kind == "tree" or any(w in ("--search-path", "--base-directory") for w in a[:end])  # no pattern
    return (pos, -1) if given else (pos[1:], pos[0] if pos else -1)


def _resolve(base: str, path: str) -> str:  # $PWD is the folder the word is resolved from, not the hook's own
    path = path.replace("${PWD}", base).replace("$PWD", base)
    return os.path.normpath(os.path.join(base, os.path.expanduser(os.path.expandvars(path))))


_CURL_SHORT = "XdFTHouAebcKwmxrEDUYyzCPQt"  # curl short options that take a value
_VALUED = " --request --method --url --header --output --user --user-agent --referer --cookie --cookie-jar --config "
_VALUED += "--write-out --max-time --proxy --range --cert --key --cacert --dump-header --retry --connect-timeout "
_VALUED += "--output-document --output-file --auth --auth-type --session --timeout --tries --password --print -O -o "
_VALUED += "-a -t -T -w -U -e -P -i -B -A -p -s "  # options of curl (long), wget, httpie and xh that take a value
_DATA = " --json --form --form-string --upload-file --post-data --post-file --body-data --body-file --raw "
_LEAD_ONLY = {("run", v) for v in ("start", "plan", "prepass", "close", "report", "abort", "claim-page")}
_LEAD_ONLY |= {("bug", "update"), ("plan", "hydrate")}
_METHODS = {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}  # httpie and xh take them in any case
_MARKERS = ("acli", "argus", "curl", "wget", "http", "xh", "python", "vault", "approvals", "--lease", "eval", "mcp__")
_WALKS = ("grep", "egrep", "fgrep", "rg", "ag", "find", "fd", "fdfind", "tree")  # no path operand: where they run
_TREES = {"tar": "", "zip": "", "7z": "", "rsync": "", "find": "", "cp": "rRa", "scp": "r", "rg": "u.", "ag": "u."}
_TREES |= {"grep": "rR", "egrep": "rR", "fgrep": "rR"}  # recursive readers: always, or by one of these short options
_TREES |= {"tree": "a.", "fd": "Hu.", "fdfind": "Hu.", "mv": "", "ln": ""}  # mv, ln: their sources carry the tree
_WIDE = " --recursive --dereference-recursive recurse --archive --hidden --unrestricted --no-ignore-hidden "  # long
_LONG = " --after-context --before-context --context --devices --directories --regexp --file --max-count --include "
_LONG += "--exclude --exclude-dir --glob --iglob --type --type-not --replace --max-depth --ignore-dir --and --not "
_LONG += "--extension --exec --exec-batch --size --owner --changed-within --changed-before --min-depth --exact-depth "
_OWN = {"fd": "--color --max-results --threads --ignore-file --path-separator --batch-size --format --newer --older "}
_OWN |= {
    "tree": " --charset --filelimit --timefmt --sort --gitfile --infofile "
}  # theirs alone: grep --color takes none
_SHELLS = ("sh", "bash", "zsh", "dash", "ksh", "fish")
_CODE = "(python|pypy|ipython|perl|ruby|node(js)?|deno|bun|php|lua(jit)?|julia|Rscript|[gmn]?awk|g?sed|sqlite|duckdb|"
_CODE += "psql|mysql|n?vim|env|ssh|su|watch|xargs|parallel|read(array)?|mapfile|source|tar|cpio|rsync|zip|7z|sh|bash|"
_CODE += r"zsh|dash|ksh|fish)[\d.]*"  # with a version: python3.12; they run code or shell strings, or read file lists


class Call:
    """One hook event: who made the call, what it runs, and the fences that judge it."""

    def __init__(self, ev: dict[str, object], ws: str, pol: Policy) -> None:
        self.ev, self.ws, self.pol, self.raw = ev, ws, pol, ev.get("tool_input")
        self.tool, self.agent, self.cwd = field(ev, "tool_name"), field(ev, "agent_id"), field(ev, "cwd") or os.getcwd()
        self.inp: dict[str, object] = self.raw if isinstance(self.raw, dict) else {}
        self.text = field(self.inp, "command") if self.tool == "Bash" else ""

    def hits(self) -> list[Hit]:
        self.cmds, self.redirs, self.texts = parse(self.text)  # here, not in __init__: a lexer error reaches on_pre
        out = [self.fence_mcp()] + [h for c in self.cmds for h in (self.fence_jira(c), self.fence_staging(c))]
        progs = {w for c in self.cmds for w in c if "python" in os.path.basename(w)}
        code = set(self.text.replace(".argus", "").replace("-m argus", "").split()) - progs  # -m argus...: the CLI
        ops = self.agent or any(m in self.text for m in ("publish", "mint", "approvals", "setup", "vault"))
        if progs and ops and any("argus" in w for w in code):  # Python naming argus code, not the workspace folder
            out.append(("deny", "jira.python", "drive argus with the `argus` command, not Python: `argus bug publish`"))
        return [h for h in [*out, self.fence_secrets(), self.fence_breaker()] if h]

    def fence_mcp(self) -> Hit | None:
        """Fences 1 and 3 for MCP tools: Jira only through mcp_read_tools; Grafana reads only, and bounded."""
        tool, lists, names = self.tool, self.pol.lists, {self.tool, self.tool.split("__", 2)[-1]}
        if any(glob(p.lower(), tool.lower()) for p in lists["jira.mcp_tool_patterns"]):
            if names & set(lists["jira.mcp_read_tools"]):
                return PASS
            return "deny", "jira.mcp_write", f"{tool} may write to Jira; Jira writes go through `argus bug publish`"
        if not any(glob(p.lower(), tool.lower()) for p in lists["grafana.mcp_tool_patterns"]):
            return None
        if not names & set(lists["grafana.read_tools"]):
            return "deny", "grafana.tool", f"{tool} is not a Grafana read tool in guard_policy.json"
        ints, key = self.pol.ints, self.pol.texts["grafana.limit_key"]
        top, span = ints["grafana.max_limit"], ints["grafana.max_range_s"]
        if not names & set(lists["grafana.bounded_tools"]):
            return PASS
        if not isinstance(lim := self.inp.get(key), int) or isinstance(lim, bool) or not 1 <= lim <= top:
            return "deny", "grafana.limit", f"set {key} to a whole number from 1 to {top}"
        a, b = (rfc3339(self.inp.get(k)) for k in lists["grafana.range_keys"])
        if a is None or b is None or not 0 <= b - a <= span:
            keys = " and ".join(lists["grafana.range_keys"])
            return "deny", "grafana.range", f"set {keys} as RFC 3339 times at most {span} s apart"
        return PASS

    def fence_jira(self, c: list[str]) -> Hit | None:
        """Fence 1 for one shell command: raw acli writes, the agents' scope, mint, and the approval token."""
        words = [["jira", *r.split()] for r in self.pol.lists["jira.acli_read_commands"]]  # leaf commands
        reads = [(r, None if r[-1][:1] == "-" else len(r)) for r in words]  # ending in an option: those words only
        version = (["--version"], ["-V"], ["version"])  # exactly these words: it prints the version
        if any(all(a[:n] != r for r, n in reads) and not _asks_help(a) and a not in version for a in runs(c, "acli")):
            return "deny", "jira.acli_write", "only listed acli reads may run, written out; writes: argus bug publish"
        lane = field(self.ev, "agent_type").rpartition(":")[2] in ("argus-explorer", "argus-mapper")
        for a in runs(c, "argus"):  # (family, verb) is any two adjacent non-option words: options may come first
            nf, token = [w for w in a if w[:1] != "-"], opt(a, "--approve-token")
            ops = {(nf[k], nf[k + 1]) for k in range(len(nf) - 1)}
            publish = ("bug", "publish") in ops or any(set(w) & set("$`{*?[") for w in nf[:2])  # or the op is hidden
            if lane and ({"admin", "auth", "seed", "plan"} & set(nf[:2]) or ops & _LEAD_ONLY or publish):
                return "deny", "agent.scope", f"`argus {' '.join(nf[:2])}` is for the coordinator, not this agent"
            if ("admin", "setup") in ops:  # it rewrites guard_policy.json and the permission rules
                return "deny" if self.agent else "ask", "policy.setup", "`argus admin setup` rewrites the guard policy"
            if not publish or ("--preview" in a and "--mint" not in a and token is None):  # a shell word may hide one
                continue
            if self.agent:
                return "deny", "jira.subagent", "only the coordinator may mint or publish"
            if token is None:
                return "ask", "jira.mint", "approve this Jira write? The previewed draft may then be published once."
            if why := self.token_problem(token, a[a.index("publish") + 1 :]):
                return "deny", "jira.token", f"approval refused: {why}; preview again and ask the human for a new mint"
            return PASS
        return None

    def token_problem(self, token: str, rest: list[str]) -> str:
        """Why `bug publish <draft> --approve-token <token>` may not run, or '' (spec 7, step 4)."""
        drafts = [w for k, w in enumerate(rest) if w[:1] != "-" and (k == 0 or rest[k - 1] != "--approve-token")]
        if len(token) != 32 or any(ch not in "0123456789abcdef" for ch in token):
            return "malformed token id"
        if len(drafts) != 1:
            return "name exactly one draft"
        path = os.path.join(self.ws, self.pol.texts["approvals.dir"], f"{token}.json")
        try:
            with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                st, data = os.fstat(f.fileno()), json.loads(f.read(65536))
        except (OSError, ValueError):
            return "no such token: never minted, already used or swept"
        if st.st_mode & 0o170777 != 0o100600 or st.st_uid != os.getuid():
            return "the token file is not a private regular file owned by this user"
        if not isinstance(data, dict) or data.get("token_id") != token or not isinstance(data.get("expires_ms"), int):
            return "the token file is malformed"
        if data["expires_ms"] <= time.time() * 1000:
            return "the token expired"
        return "" if data.get("draft_id") == drafts[0] else "the token was minted for another draft"

    def fence_staging(self, c: list[str]) -> Hit | None:
        """Fence 2: a mutating request from a shell HTTP client or Python's goes to a staging host or nowhere."""
        hit, staging = self.fence_python_http(c), self.pol.staging
        for prog in ("curl", "wget", "http", "https", "xh", "xhs"):
            for a in runs(c, prog):
                for method, urls in self.http_request(prog, a):  # one per request: curl --next starts another
                    if method == "--config":
                        return "deny", "staging.dynamic", "curl -K / --config reads the URL and method from a file"
                    if method is None or (method in ("GET", "HEAD", "OPTIONS", "get", "head", "options")):
                        continue
                    if any("$" in w or "`" in w or w.startswith(("--resolve", "--connect-to")) for w in a):
                        return "deny", "staging.dynamic", f"a {method} request with a computed URL or host override"
                    for u in urls or [""]:
                        netloc = u.split("://", 1)[-1].split("/")[0].split("?")[0].split("#")[0]
                        if not any(host_allowed(e, netloc) for e in staging):
                            return "deny", "staging.host", f"{method} requests may only go to staging_hosts"
                    hit = hit or PASS
        return hit

    def fence_python_http(self, c: list[str]) -> Hit | None:
        """Python's code (-c, or stdin from a heredoc or here-string) naming an HTTP client names only staging_hosts
        URLs, each written out up to its path."""
        at = [k for k, w in enumerate(c) if re.fullmatch(r"(i?python|pypy)[\d.]*t?", os.path.basename(w))]
        a, flags = c[at[0] + 1 :] if at else [], "-[bBdEhiIOPqRsSuvVx]*"  # Python's short options that take no value
        opts = [(k, re.fullmatch(flags + "c(.*)", w, re.S)) for k, w in enumerate(a)]
        given = [m[1] or " ".join(a[k + 1 : k + 2]) for k, m in opts if m]  # -c's code, glued (-c'...') or next
        # stdin (a heredoc) is code only when the first script, -, -m or -c word is `-` or there is none
        named = [
            re.match(flags + "[cm]|-$", w) or (w[:1] != "-" and a[k - 1 : k] not in (["-W"], ["-X"]))
            for k, w in enumerate(a)
        ]
        words = (w for w, ok in zip(a, named, strict=True) if ok)
        stdin = at and next(words, "-") == "-"
        code = " ".join(given + [t for t, rs in self.texts if stdin and c in rs])
        if not re.search(r"\b(urllib3?(?!\.parse\b)|http\.client|from\s+http\s+import|requests|httpx)\b", code):
            return None
        hosts = re.findall(r"(?i)\bhttps?://([^/\s'\"?#]*)([/?#]?)", code)  # {host}, a + or a backslash: no host
        if hosts and all(end and any(host_allowed(e, h) for e in self.pol.staging) for h, end in hosts):
            return PASS
        return "deny", "staging.dynamic", "Python HTTP code may only name staging_hosts URLs, written out in full"

    def http_request(self, prog: str, args: list[str]) -> list[tuple[str | None, list[str]]]:
        """(method, URL candidates) of each request of a curl, wget, httpie or xh command; method --config: curl -K."""
        method, data, get, urls, k, httpie = None, False, False, list[str](), 0, prog not in ("curl", "wget")
        reqs = list[tuple[str | None, list[str]]]()
        while k < len(args):
            w, nxt = args[k] if args[k] != "--next" else "-:", args[k + 1] if k + 1 < len(args) else ""
            name, eq, val = w.partition("=")
            took, in_data = 0, f" {name} " in _DATA and (not httpie or name == "--raw")  # httpie --json is a flag
            if prog == "curl" and w[:1] == "-" and w[1:2] not in ("-", ""):  # a cluster such as -sSX POST
                for j, ch in enumerate(w[1:], 1):
                    if ch == ":":  # --next, also inside a cluster (-s:): the next request starts afresh
                        reqs.append((method or ("POST" if data and not get else None), urls))
                        method, data, get, urls = None, False, False, list[str]()
                    elif ch in _CURL_SHORT:
                        value, took = (w[j + 1 :], 0) if w[j + 1 :] else (nxt, 1)
                        method, data = value if ch == "X" else method, data or ch in "dFT"
                        reqs += [("--config", [])] if ch == "K" else []
                        break
                    get = get or ch == "G"
            elif w[:1] == "-" and (name.startswith("--data") or f" {name} " in _VALUED or in_data):
                took, value = (0, val) if eq else (1, nxt)
                method = value if name in ("--request", "--method") else method
                urls += [value] if name == "--url" else []
                data = data or name.startswith("--data") or in_data
                reqs += [("--config", [])] if prog == "curl" and name == "--config" else []
            elif w[:1] == "-":
                get = get or w == "--get"
            elif httpie and method is None and not urls and (w.isupper() or "$" in w or w.upper() in _METHODS):
                method = w
            elif httpie and urls:  # a request item: field=value, field:=json and field@file send a body
                data = data or ("=" in w and "==" not in w) or ("@" in w and ":" not in w)
            else:
                urls.append(w)
            k += 1 + took
        return [*reqs, (method or ("POST" if data and not get else None), urls)]

    def fence_secrets(self) -> Hit | None:
        """Fence 4: no path reaches the vault, approvals, data folder or guard policy, or walks a folder holding one."""
        deny, inp, self.bases = self.pol.lists["secrets.deny_paths"], self.inp, {self.cwd}
        dirs = [_resolve(self.ws, p) for p in [*deny, ".argus/guard_policy.json"]]  # the keyfile's folder: deny_paths
        dirs += list(map(os.path.realpath, dirs))
        for d in (cds := [a[-1] if a else "~" for c in self.cmds for a in runs(c, "cd", "pushd")]):  # every folder a
            self.bases |= {_resolve(b, d) for b in self.bases}  # later word may start in, from each: subshells undo cds
        lead = re.split(r";|\n|\|\||(?<![&>|])&(?![&>])", self.text)[0]  # cd D && a | b, up to a ;, ||, & or newline
        head, chain, rest = lead.partition("&&")  # the pipe's subshells start in D too
        alone = chain and not set(head + re.sub(r"&&|\d?>&\d|(?<!\|)\|(?![|&])", "", rest)) & set(";|&()\n$`")
        ok = self.cmds[:1] == [["cd", *cds]] and ((cds[0] + "/")[:2] == "~/" or cds[0][:1] not in "-~")  # D: ~ too
        d, sep = _resolve(self.cwd, cds[0]) if ok else "", re.search(r"&&|[;\n|&()]", self.text)
        sure = bool(ok and sep and sep[0] in ("&&", ";", "\n") and not set(self.text[: sep.start()]) & set("$`"))
        sure = sure and os.path.isdir(d) and os.access(d, os.X_OK)  # D is there, so the cd succeeds: all runs in D
        lone, first = (len(self.cmds) if sure else len(lex(lead)[0]) * bool(alone), {d}) if ok else (0, self.bases)
        if len(self.bases) > 64:
            return "deny", "secrets.path", "too many folder changes to check this command's paths; split it up"
        words = [field(inp, k) for k in ("file_path", "path", "notebook_path") if field(inp, k)] + self.redirs
        words += [os.path.join(field(inp, "path") or self.cwd, field(inp, "pattern"))] if self.tool == "Glob" else []
        pairs, firsts = [(w, 0) for w in words], list[tuple[str, int]]()  # (word, 0), or walked: (word, 1 | 2)
        pairs += [(field(inp, "path") or ".", 1)] if self.tool == "Grep" else []  # ripgrep: 1, it skips hidden ones
        for n, c in enumerate(self.cmds):  # the lead's commands run in D alone; after a ; or ||, D or where it was
            patterns, got = set(), list[tuple[str, int]]()  # a grep's pattern is no path
            for prog, o, a in ((p, o, a) for p, o in _TREES.items() for a in runs(c, p)):  # o: its short options
                on = any(f" {w.split('=')[-1]} " in _WIDE or (w[:1] == "-" != w[1:2] and set(w) & set(o)) for w in a)
                ps, pat = _operands(prog, a) if prog in _WALKS else ([k for k, w in enumerate(a) if w[:1] != "-"], -1)
                to = prog in ("mv", "ln") and len(ps) > 1 and not any(re.match("-[^-]*t|--t|--ex", w) for w in a)
                ps, up = ps[:-1] if to else ps, 1 + on if "." in o else 2 * (on or not o)  # a to is judged as a path
                patterns |= {len(c) - len(a) + pat} if pat >= 0 else set()
                got += [(a[k], up) for k in ps] + [(".", up)] * (prog in _WALKS and up > 0 and not ps)
            got += [(w, 0) for k, w in enumerate(c) if k not in patterns]
            (firsts if n < lone else pairs).extend(got)
        code = [c for c in self.cmds if c[0] == "." or any(re.fullmatch(_CODE, os.path.basename(w)) for w in c)]
        given = [w for c in code for w in c] + [t for t, rs in self.texts if any(c in code for c in rs)]  # theirs too
        names = [t for x in given for t in re.split(r"[^\w./~$*?@%-]+", x) if t.strip("*?")]  # the path-like runs
        pairs += [(n, 0) for n in names] + [("$/" + n, 0) for n in names]  # code may join a name to any folder
        judged = [(p, self.bases) for p in dict.fromkeys(pairs)] + [(p, first) for p in dict.fromkeys(firsts)]
        if any(self.is_secret(w, dirs, up, b) for (w, up), b in judged):
            return "deny", "secrets.path", "the vault, approval tokens, keyfile and guard policy are off limits"
        return None

    def is_secret(self, word: str, dirs: list[str], up: int, bases: set[str]) -> bool:
        """A path (glob, --opt=path, @path) at, in or, walked, above a secret; after a $ part, its last two names."""
        for w in {word, word.partition("=")[2]} - {""}:
            for r in {s for b in bases for p in [_resolve(b, w.lstrip("@"))] for s in (p, os.path.realpath(p))}:
                q = ["*" if {"{", "["} & set(x) and "$" not in x else x for x in r.rstrip("/").split("/")]
                cut = max((k + 1 for k, x in enumerate(q) if "$" in x or "`" in x), default=0)  # {a,b}, [ab]: any
                for t in (d.split("/") for d in dirs):
                    for p in [t[:k] + q[cut:] for k in range(len(t) - 1)] if cut and q[cut:] else [q]:
                        deep = len(p) >= len(t) or up > any(x[:1] == "." for x in t[len(p) :])  # 1: not past a dot
                        if deep and all(glob(x, y) for x, y in zip(p, t, strict=False)):
                            return True
        return False

    def runtime_dir(self, sub: str) -> str:
        """<XDG_RUNTIME_DIR>/argus/<sub>, else /tmp/argus-<uid>/<sub>; each level must be ours and 0700."""
        x = os.environ.get("XDG_RUNTIME_DIR")
        base = os.path.join(x, "argus") if x else f"/tmp/argus-{os.getuid()}"  # noqa: S108 - owner, mode checked
        for d in (base, os.path.join(base, sub)):
            os.makedirs(d, 0o700, exist_ok=True)
            if (st := os.lstat(d)).st_mode & 0o170777 != 0o040700 or st.st_uid != os.getuid():
                raise OSError(f"{d} is not a private directory")
        return os.path.join(base, sub)

    def lease(self, record: bool) -> str:
        """The lease a call runs under: its agent's first --lease, kept on tmpfs; else the command's own."""
        own = next((v for c in self.cmds for a in runs(c, "argus") if safe_id(v := opt(a, "--lease") or "")), "")
        if not safe_id(self.agent):
            return own
        path = os.path.join(self.runtime_dir("agents"), self.agent)
        if record and own and not os.path.exists(path):
            with open(path, "x", encoding="utf-8") as f:
                f.write(own)
        if not os.path.exists(path):
            return own
        with open(path, encoding="utf-8") as f:
            return f.read().strip()

    def failures(self, lease: str) -> int:
        try:
            with open(os.path.join(self.runtime_dir("leases"), lease), "rb") as f:
                return int(f.read() or b"0")
        except FileNotFoundError:
            return 0

    def fence_breaker(self) -> Hit | None:
        """Fence 5: after max_consecutive_failures under one lease only `run record-page --blocked` may run."""
        lease = self.lease(record=True)
        ok = [a[:2] == ["run", "record-page"] and "--blocked" in a for c in self.cmds for a in runs(c, "argus") or [[]]]
        if not lease or (ok and all(ok)) or self.failures(lease) < self.pol.ints["breaker.max_consecutive_failures"]:
            return None
        return "deny", "breaker", f"too many failures; run `argus run record-page --lease {lease} --blocked`"

    def log(self, event: str, rule: str) -> None:
        """A line in .argus/guard/denials.log; of the input, the cwd and its first 200 characters, masked (or none):
        with mask_patterns, and always for JWTs, URL credentials and token=, api_key=, password=, secret= values."""
        text = (self.text or field(self.inp, "file_path") or field(self.inp, "path"))[:4096]  # where a match ends
        try:
            pats = [*_LOG_MASKS, *self.pol.lists["secrets.mask_patterns"]]
            spans = [m.span() for p in pats for m in re.finditer(p, text)]
        except (re.error, OverflowError):
            spans = [(0, len(text))]
        hide = {k for a, b in spans for k in range(a, b)}  # overlapping matches make one masked run
        preview = "".join("[masked]" * (k - 1 not in hide) if k in hide else ch for k, ch in enumerate(text))[:200]
        rec = {"ts": int(time.time() * 1000), "event": event, "tool": self.tool, "rule": rule, "cwd": self.cwd}
        line = json.dumps({**rec, "preview": preview}) + "\n"
        try:
            os.makedirs(d := os.path.join(self.ws, ".argus", "guard"), mode=0o700, exist_ok=True)
            path = os.path.join(d, "denials.log")
            if os.path.isfile(path) and os.path.getsize(path) > 1 << 20:  # 1 MiB: the older lines go to .1, once
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            return

    def on_pre(self, malformed: bool) -> None:
        try:
            hits = self.hits()
        except Exception as e:  # an error denies a call that looks fenced (too deep: any), and steps aside otherwise
            fenced = isinstance(e, RecursionError) or any(m in self.tool + json.dumps(self.raw) for m in _MARKERS)
            hits = [("deny", "guard.error", "the guard could not check this call")] if fenced else []
        if hits and malformed and any(h[1] != "policy.setup" for h in hits):  # setup is how a policy is fixed
            hits = [("deny", "policy", ".argus/guard_policy.json is missing or malformed; run `argus admin setup`")]
        if verdict := max((h for h in hits if h[0] != "pass"), default=None):  # a deny outranks an ask
            emit(verdict[0], f"argus guard [{verdict[1]}]: {verdict[2]}")
            if verdict[0] == "deny":
                self.log("PreToolUse", verdict[1])

    def on_post(self, failed: bool) -> None:
        """Fence 5's count, and the token backstop after a publish (spec 7, step 6)."""
        self.cmds, self.redirs, self.texts = parse(self.text)
        mine = self.tool == "Bash" and any(runs(c, "argus") for c in self.cmds)  # only argus commands count
        if mine and (lease := self.lease(record=False)):
            path = os.path.join(self.runtime_dir("leases"), lease)
            if failed:  # exclusive create, then rename over the old count
                with open(tmp := f"{path}.{os.getpid()}.tmp", "x", encoding="utf-8") as f:
                    f.write(str(self.failures(lease) + 1))
                os.replace(tmp, path)
            elif os.path.exists(path):
                os.unlink(path)
        published = [a for c in self.cmds for a in runs(c, "argus") if "bug" in a and "publish" in a]
        used = {f"{t}.json" for a in published if (t := opt(a, "--approve-token"))}
        d = os.path.join(self.ws, self.pol.texts["approvals.dir"])
        for name in os.listdir(d) if published and os.path.isdir(d) else []:
            try:
                with open(os.path.join(d, name), "rb") as f:
                    exp = json.loads(f.read()).get("expires_ms")
            except (OSError, ValueError, AttributeError):
                exp = 0
            if name.endswith(".json") and (name in used or not isinstance(exp, int) or exp <= time.time() * 1000):
                os.unlink(os.path.join(d, name))

    def on_subagent_stop(self) -> None:
        """Release the stopped explorer's lease at once (spec 6.6), then forget the agent and the lease."""
        if not safe_id(self.agent) or not os.path.exists(path := os.path.join(self.runtime_dir("agents"), self.agent)):
            return
        with open(path, encoding="utf-8") as f:
            lease = f.read().strip()
        os.unlink(path)
        if safe_id(lease):
            if os.path.exists(counter := os.path.join(self.runtime_dir("leases"), lease)):
                os.unlink(counter)
            os.chdir(self.ws or ".")
            null = [(os.POSIX_SPAWN_OPEN, fd, os.devnull, os.O_RDWR, 0) for fd in (0, 1, 2)]
            argv = ["argus", "run", "record-page", "--lease", lease, "--release"]
            os.waitpid(os.posix_spawnp("argus", argv, dict(os.environ), file_actions=null), 0)


def main() -> None:
    ws = os.environ.get("ARGUS_WS", "")
    try:
        ev = json.loads(sys.stdin.buffer.read() or b"{}")
    except ValueError:
        return
    try:
        with open(os.path.join(ws, ".argus", "guard_policy.json"), "rb") as f:
            pol, malformed = Policy(json.loads(f.read())), False
    except (OSError, ValueError):
        pol, malformed = Policy(None), True
    call = Call(ev if isinstance(ev, dict) else {}, ws, pol)
    try:
        if (event := field(ev, "hook_event_name")) == "PreToolUse":
            call.on_pre(malformed)
        elif event in ("PostToolUse", "PostToolUseFailure"):
            call.on_post(event == "PostToolUseFailure")
        elif event == "PermissionDenied":
            call.log(event, "permission")
        elif event == "SubagentStop":
            call.on_subagent_stop()
    except Exception:  # noqa: S110 - only PreToolUse decides; the other events must never get in the way
        pass


if __name__ == "__main__":
    main()
