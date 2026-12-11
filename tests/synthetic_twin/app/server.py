"""The served half of the synthetic twin: "Toolshed", a fictional tool-lending library.

Standard library only. Three listeners on 127.0.0.1, one process:
  app     the shell, the catalog module (same origin as the shell) and /graphql
  members the members module (cross-origin, loaded in an iframe) and a REST API with bearer tokens
  login   a fake identity provider with single sign-on; each origin then keeps its own session cookie

Planted defects, one per capability that must find it (spec section 14):
  hydration mismatch on /dashboard (console error)        -> monitor
  overdue badge shows NaN on /dashboard                   -> monitor
  readonly persona can DELETE a member                    -> probe_auth_matrix
  ReserveItem has no idempotency: a double submit books twice -> probe_double_submit
  RequestRepair returns accepted, then fails in the background, logging the trace id -> pre-close sweep
  build b renames the reserve button's test id            -> locator heal
  UpdateLoanLimits accepts maxLoans 11..99 the validator forbids -> probe_boundary_inputs
  the dashboard report table overflows at 390 px          -> pre-pass layout check

CreateItem and DeleteItem (admin only, no page calls them) give the write probes a seed recipe.
"""

import argparse
import asyncio
import contextlib
import functools
import html
import json
import re
import secrets
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, quote, urlsplit

ROUTES = (
    "/",
    "/catalog",
    "/catalog/items/:itemId",
    "/catalog/items/:itemId/settings",
    "/dashboard",
    "/members",
    "/members/:memberId",
)
GRAPHQL_OPERATIONS = (
    "CatalogItems",
    "CatalogItem",
    "ReserveItem",
    "UpdateLoanLimits",
    "RequestRepair",
    "DeleteReservation",
    "DashboardStats",
    "CreateItem",
    "DeleteItem",
)
REST_ENDPOINTS = ("GET /api/members", "GET /api/members/:p", "POST /api/members", "DELETE /api/members/:p")
PERSONAS = ("admin", "readonly")
BRANCHES = ("north", "south")
SERVICES = ("toolshed-gateway", "toolshed-lending")


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes

    def cookie(self, name: str) -> str | None:
        c = SimpleCookie(self.headers.get("cookie", ""))
        return c[name].value if name in c else None


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def html(cls, text: str, status: int = 200) -> "Response":
        return cls(status, text.encode(), {"content-type": "text/html; charset=utf-8"})

    @classmethod
    def json(cls, data: object, status: int = 200, **headers: str) -> "Response":
        return cls(status, json.dumps(data).encode(), {"content-type": "application/json", **headers})

    @classmethod
    def redirect(cls, to: str, **headers: str) -> "Response":
        return cls(302, b"", {"location": to, **headers})


REASONS = {
    200: "OK",
    202: "Accepted",
    204: "No Content",
    302: "Found",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
}


class Twin:
    def __init__(self, build: str = "a") -> None:
        self.build = build
        self.ports: dict[str, int] = {}
        self.logs: list[dict[str, object]] = []  # what the fake Loki serves
        self.idp_sessions: dict[str, str] = {}
        self.codes: dict[str, str] = {}
        self.sessions: dict[str, tuple[str, str]] = {}  # sid -> (origin role, persona)
        self.tokens: dict[str, str] = {}
        self.items = {
            b: {
                str(i): {
                    "id": str(i),
                    "name": f"{b.title()} tool {i}",
                    "available": 3,
                    "maxLoans": 5,
                    "loanDays": 14,
                    "visibility": "PUBLIC",
                }
                for i in range(1, 4)
            }
            for b in BRANCHES
        }
        self.reservations: dict[str, dict[str, str]] = {}
        self.members = {str(i): {"id": str(i), "name": f"Member {i}"} for i in range(1, 4)}
        self.last_id = 100  # created items and members take the next id: never reused, unique across branches
        self.cookie_max_age: int | None = None  # None: session cookies; else cookies kept that long, on disk
        self.env_gated = False  # True: /version and /health redirect to sign-in without a session, as an SSO edge does
        self._servers: list[asyncio.Server] = []
        self._tasks: set[asyncio.Task[None]] = set()

    # ---------------------------------------------------------------- plumbing
    def origin(self, role: str) -> str:
        return f"http://127.0.0.1:{self.ports[role]}"

    async def start(self) -> None:
        for role in ("app", "members", "login"):
            server = await asyncio.start_server(functools.partial(self._conn, role), "127.0.0.1", 0)
            self.ports[role] = server.sockets[0].getsockname()[1]
            self._servers.append(server)

    async def stop(self) -> None:
        for s in self._servers:
            s.close()
            await s.wait_closed()

    async def _conn(self, role: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
            body = await reader.readexactly(int(headers.get("content-length", "0") or 0))
            parts = urlsplit(target)
            req = Request(method, parts.path, parse_qs(parts.query), headers, body)
            resp = await self.handle(role, req)
        except (asyncio.IncompleteReadError, ValueError, ConnectionError):
            writer.close()
            return
        resp.headers.setdefault("content-length", str(len(resp.body)))
        resp.headers["connection"] = "close"
        resp.headers.setdefault("cache-control", "no-store")
        head_out = f"HTTP/1.1 {resp.status} {REASONS.get(resp.status, 'OK')}\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in resp.headers.items()
        )
        writer.write(head_out.encode("latin-1") + b"\r\n" + resp.body)
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()

    def _new_id(self) -> str:
        self.last_id += 1
        return str(self.last_id)

    def log(self, service: str, line: str, trace_id: str | None = None) -> None:
        text = f"{line} trace_id={trace_id}" if trace_id else line
        self.logs.append({"ts_ms": time.time_ns() // 1_000_000, "service_name": service, "line": text})

    # ---------------------------------------------------------------- routing
    async def handle(self, role: str, req: Request) -> Response:
        gated = self.env_gated and role != "login" and self._persona(role, req) is None
        if req.path == "/version" and not gated:
            return Response.json({"build": self.build})
        if req.path == "/health" and not gated:
            return Response.json({"ok": True})
        if role == "login":
            return self._login(req)
        if req.path == "/auth/callback":
            return self._callback(role, req)
        if role == "app" and req.path == "/graphql":
            return await self._graphql(req)
        if role == "members" and req.path.startswith("/api/"):
            return self._rest(req)
        persona = self._persona(role, req)
        if persona is None:
            back = f"{self.origin(role)}/auth/callback?next={quote(req.path)}"
            return Response.redirect(f"{self.origin('login')}/authorize?return={quote(back)}")
        if req.path == "/me":  # the cheap authenticated GET `auth status` makes on each origin
            return Response.json({"persona": persona})
        if role == "app" and req.path.startswith("/modules/catalog"):
            return self._catalog_page(req.path.removeprefix("/modules/catalog") or "/")
        if role == "members" and req.path.startswith("/modules/members"):
            return self._members_page(req.path.removeprefix("/modules/members") or "/members")
        if role == "app" and route_of(req.path):
            return self._shell(req.path)
        return Response.html("<h1>Not found</h1>", 404)

    def _persona(self, role: str, req: Request) -> str | None:
        sid = req.cookie(f"{role}_sid")
        s = self.sessions.get(sid or "")
        return s[1] if s and s[0] == role else None

    # ---------------------------------------------------------------- sign-in
    def _login(self, req: Request) -> Response:
        back = (req.query.get("return") or [""])[0]
        if req.path == "/authorize":
            persona = self.idp_sessions.get(req.cookie("idp_sid") or "")
            if persona:
                return self._issue(persona, back)
            return Response.redirect(f"/login?return={quote(back)}")
        if req.path == "/login" and req.method == "POST":
            form = parse_qs(req.body.decode())
            persona = (form.get("persona") or [""])[0]
            if persona not in PERSONAS:
                return Response.html("<p role='alert'>Unknown user</p>", 400)
            sid = secrets.token_hex(8)
            self.idp_sessions[sid] = persona
            resp = self._issue(persona, (form.get("return") or [""])[0])
            resp.headers["set-cookie"] = self._cookie("idp_sid", sid)
            return resp
        if req.path == "/login":
            buttons = "".join(
                f'<button name="persona" value="{p}" data-testid="login-{p}">Sign in as {p}</button>' for p in PERSONAS
            )
            return Response.html(
                f'<!doctype html><title>Sign in</title><form method="post" action="/login">'
                f'<input type="hidden" name="return" value="{html.escape(back)}">{buttons}</form>'
            )
        return Response.html("", 404)

    def _issue(self, persona: str, back: str) -> Response:
        code = secrets.token_hex(8)
        self.codes[code] = persona
        sep = "&" if "?" in back else "?"
        return Response.redirect(f"{back}{sep}code={code}")

    def _callback(self, role: str, req: Request) -> Response:
        persona = self.codes.pop((req.query.get("code") or [""])[0], None)
        if persona is None:
            return Response.html("<p role='alert'>Sign-in failed</p>", 400)
        sid = secrets.token_hex(8)
        self.sessions[sid] = (role, persona)
        nxt = (req.query.get("next") or ["/"])[0]
        return Response.redirect(
            nxt if nxt.startswith("/") else "/", **{"set-cookie": self._cookie(f"{role}_sid", sid)}
        )

    def _cookie(self, name: str, sid: str) -> str:
        kept = "" if self.cookie_max_age is None else f"; Max-Age={self.cookie_max_age}"
        return f"{name}={sid}; Path=/; HttpOnly; SameSite=Lax{kept}"

    # ---------------------------------------------------------------- GraphQL (catalog)
    async def _graphql(self, req: Request) -> Response:
        persona = self._persona("app", req)
        if persona is None:
            return Response.json({"errors": [{"message": "unauthenticated"}]}, 401)
        try:
            payload = json.loads(req.body or b"{}")
        except ValueError:
            return Response.json({"errors": [{"message": "bad json"}]}, 400)
        op, v = payload.get("operationName"), payload.get("variables") or {}
        trace = _trace_id(req.headers.get("traceparent", ""))
        self.log("toolshed-gateway", f"INFO graphql {op} persona={persona}", trace)
        branch = v.get("branch") or req.headers.get("x-branch") or BRANCHES[0]
        items = self.items.get(branch, self.items[BRANCHES[0]])
        inp = v.get("input") or {}
        data: dict[str, object]
        if op == "CatalogItems":
            data = {"items": [i for i in items.values() if (v.get("filter") or "").lower() in str(i["name"]).lower()]}
        elif op == "CatalogItem":
            data = {"item": items.get(str(v.get("id")))}
        elif op == "ReserveItem":  # defect: no idempotency key, so a double submit books twice
            rid = secrets.token_hex(4)
            self.reservations[rid] = {"id": rid, "itemId": str(inp.get("itemId")), "memberId": persona}
            data = {"reserveItem": self.reservations[rid]}
        elif op == "DeleteReservation":
            data = {"deleteReservation": self.reservations.pop(str(v.get("id")), None) is not None}
        elif op in ("CreateItem", "DeleteItem") and persona != "admin":
            return Response.json({"errors": [{"message": "forbidden", "extensions": {"code": "FORBIDDEN"}}]}, 403)
        elif op == "CreateItem":
            new_id = self._new_id()
            name = str(inp.get("name") or "New tool")
            items[new_id] = {"id": new_id, "name": name, "available": 1, "maxLoans": 5, "loanDays": 14}
            data = {"createItem": items[new_id]}
        elif op == "DeleteItem":
            data = {"deleteItem": items.pop(str(v.get("id")), None) is not None}
        elif op == "UpdateLoanLimits":
            if persona != "admin":
                return Response.json({"errors": [{"message": "forbidden", "extensions": {"code": "FORBIDDEN"}}]}, 403)
            item = items.get(str(inp.get("itemId")))
            max_loans = inp.get("maxLoans")
            if item is None or not isinstance(max_loans, int) or not 0 <= max_loans <= 99:  # defect: source says <= 10
                return Response.json(
                    {"errors": [{"message": "invalid input", "extensions": {"code": "BAD_USER_INPUT"}}]}
                )
            item["maxLoans"] = max_loans
            item.update({k: inp[k] for k in ("loanDays", "visibility") if k in inp})  # the page sends them too
            data = {"updateLoanLimits": {"itemId": item["id"], "maxLoans": max_loans, "loanDays": item["loanDays"]}}
        elif op == "RequestRepair":  # defect: accepted now, fails later in a background job
            task = asyncio.get_running_loop().create_task(self._repair_job(str(inp.get("itemId")), trace))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            data = {"requestRepair": {"ticketId": secrets.token_hex(4), "accepted": True}}
        elif op == "DashboardStats":
            data = {"stats": {"onLoan": 4, "overdue": None, "members": len(self.members)}}  # overdue missing: NaN
        else:
            return Response.json({"errors": [{"message": f"unknown operation {op}"}]}, 400)
        resp = Response.json({"data": data})
        if trace:
            resp.headers["x-trace-id"] = trace
        return resp

    async def _repair_job(self, item_id: str, trace: str | None) -> None:
        await asyncio.sleep(0.2)
        self.log("toolshed-lending", f"ERROR repair job failed for item {item_id}: NullReferenceException", trace)

    # ---------------------------------------------------------------- REST (members)
    def _rest(self, req: Request) -> Response:
        """Logs each call with the trace id from its traceparent and echoes x-request-id, so the headers the
        network layer adds or keeps can be observed."""
        self.log(
            "toolshed-lending", f"INFO rest {req.method} {req.path}", _trace_id(req.headers.get("traceparent", ""))
        )
        resp = self._rest_reply(req)
        if request_id := req.headers.get("x-request-id"):
            resp.headers["x-request-id"] = request_id
        return resp

    def _rest_reply(self, req: Request) -> Response:
        if req.path == "/api/token":
            persona = self._persona("members", req)
            if persona is None:
                return Response.json({"error": "unauthenticated"}, 401)
            token = secrets.token_hex(12)
            self.tokens[token] = persona
            return Response.json({"token": token})
        auth = req.headers.get("authorization", "")
        persona = self.tokens.get(auth.removeprefix("Bearer ").strip())
        if persona is None:
            return Response.json({"error": "unauthenticated"}, 401)
        m = re.fullmatch(r"/api/members(?:/(\w+))?", req.path)
        if not m:
            return Response.json({"error": "not found"}, 404)
        mid = m.group(1)
        if req.method == "GET":
            return Response.json(
                self.members.get(mid) if mid else list(self.members.values()),
                200 if not mid or mid in self.members else 404,
            )
        if req.method == "POST" and not mid:
            if persona != "admin":
                return Response.json({"error": "forbidden"}, 403)
            name = str(json.loads(req.body or b"{}").get("name") or "New member")
            new_id = self._new_id()
            self.members[new_id] = {"id": new_id, "name": name}
            return Response.json(self.members[new_id])
        if req.method == "DELETE" and mid:  # defect: no role check, readonly may delete
            self.log("toolshed-lending", f"INFO member {mid} deleted by {persona}")
            return Response(204) if self.members.pop(mid, None) else Response.json({"error": "not found"}, 404)
        return Response.json({"error": "method not allowed"}, 405)

    # ---------------------------------------------------------------- pages
    def _shell(self, path: str) -> Response:
        if path == "/":
            return Response.redirect("/catalog")
        module = (
            f"{self.origin('members')}/modules/members{path}"
            if path.startswith("/members")
            else f"/modules/catalog{path}"
        )
        nav = "".join(
            f'<a href="{p}">{t}</a> '
            for p, t in (("/catalog", "Catalog"), ("/dashboard", "Dashboard"), ("/members", "Members"))
        )
        options = "".join(f'<option value="{b}">{b.title()}</option>' for b in BRANCHES)
        return Response.html(f"""<!doctype html><html><head><title>Toolshed</title>
<style>body{{margin:0;font:14px sans-serif}} header{{display:flex;gap:12px;padding:8px}} iframe{{border:0;width:100%;height:80vh}}</style>
</head><body><header><nav>{nav}</nav>
<label>Branch <select data-testid="branch-switcher" id="branch">{options}</select></label></header>
<iframe id="module" title="module" src="{module}"></iframe>
<script>
const branch = document.getElementById('branch');
branch.value = localStorage.getItem('toolshed.branch') || 'north';
const frame = document.getElementById('module');
const send = () => frame.contentWindow.postMessage({{type: 'context', branch: branch.value}}, '*');
frame.addEventListener('load', send);
branch.addEventListener('change', () => {{ localStorage.setItem('toolshed.branch', branch.value); send(); }});
window.addEventListener('message', (e) => {{
  if (e.data && e.data.type === 'navigate') history.replaceState(null, '', e.data.path);
}});
</script></body></html>""")

    def _module_html(self, title: str, body: str, script: str) -> Response:
        return Response.html(f"""<!doctype html><html><head><title>{title}</title>
<style>body{{font:14px sans-serif;margin:8px}} .wide-report{{width:600px;table-layout:fixed}}
[hidden]{{display:none}} .badge{{padding:2px 6px;border-radius:8px;background:#eee}}</style></head>
<body>{body}<script>
let branch = 'north';
const tp = () => {{ const h = (n) => [...crypto.getRandomValues(new Uint8Array(n))].map(b => b.toString(16).padStart(2, '0')).join('');
  return '00-' + h(16) + '-' + h(8) + '-01'; }};
async function gql(operationName, variables) {{
  const r = await fetch('/graphql', {{method: 'POST', headers: {{'content-type': 'application/json', traceparent: tp()}},
    body: JSON.stringify({{operationName, variables: {{branch, ...variables}}}})}});
  return r.json();
}}
window.addEventListener('message', (e) => {{ if (e.data && e.data.type === 'context') {{ branch = e.data.branch; window.dispatchEvent(new Event('branch')); }} }});
parent.postMessage({{type: 'navigate', path: location.pathname.replace(/^\\/modules\\/(catalog|members)/, '')}}, '*');
{script}
</script></body></html>""")

    def _catalog_page(self, path: str) -> Response:
        route = route_of(path)
        if route == "/catalog":
            return self._module_html(
                "Catalog",
                '<h1>Catalog</h1><input aria-label="Search" id="q"><ul data-testid="catalog-list" id="list"></ul>',
                """
async function load() {
  const res = await gql('CatalogItems', {filter: document.getElementById('q').value});
  document.getElementById('list').innerHTML = res.data.items.map(i =>
    `<li>${i.name} <a data-testid="open-item" href="/modules/catalog/catalog/items/${i.id}">Open</a></li>`).join('');
}
document.getElementById('q').addEventListener('input', load); window.addEventListener('branch', load); load();""",
            )
        if route == "/catalog/items/:itemId":
            reserve_id = "reserve-btn" if self.build == "a" else "reserve-button"
            item_id = path.split("/")[3]
            return self._module_html(
                "Item",
                f"""<h1 id="name">Item</h1><span class="badge" id="avail" aria-label="available"></span>
<button data-testid="{reserve_id}" id="reserve">Reserve</button>
<div role="dialog" aria-modal="true" aria-label="Confirm reservation" id="confirm" hidden>
<button data-testid="confirm-reserve" id="go">Confirm</button></div><p role="status" id="msg"></p>
<a href="/modules/catalog/catalog/items/{item_id}/settings">Settings</a>""",
                f"""
const id = {json.dumps(item_id)};
gql('CatalogItem', {{id}}).then(r => {{ document.getElementById('name').textContent = r.data.item.name;
  document.getElementById('avail').textContent = r.data.item.available; }});
document.getElementById('reserve').onclick = () => document.getElementById('confirm').hidden = false;
document.getElementById('go').onclick = async () => {{  // defect: the button is never disabled
  const r = await gql('ReserveItem', {{input: {{itemId: id, days: 7}}}});
  document.getElementById('msg').textContent = 'Reserved ' + r.data.reserveItem.id; }};""",
            )
        if route == "/catalog/items/:itemId/settings":
            item_id = path.split("/")[3]
            return self._module_html(
                "Item settings",
                """<h1>Settings</h1>
<nav data-testid="settings-tree"><button data-section="loans/limits">Limits</button>
<button data-section="loans/fees">Fees</button><button data-section="visibility">Visibility</button></nav>
<section data-panel="loans/limits"><label>Max loans <input type="number" id="maxLoans" value="5"></label>
<button data-testid="save-limits" id="save">Save</button></section>
<section data-panel="loans/fees" hidden><p>Late fee per day</p></section>
<section data-panel="visibility" hidden><label><input type="radio" name="vis" checked> Public</label></section>
<button id="repair">Request repair</button><p role="status" id="msg"></p>""",
                f"""
const id = {json.dumps(item_id)};
const show = (s) => document.querySelectorAll('[data-panel]').forEach(p => p.hidden = p.dataset.panel !== s);
document.querySelectorAll('[data-section]').forEach(b => b.onclick = () => show(b.dataset.section));
document.getElementById('save').onclick = async () => {{
  const r = await gql('UpdateLoanLimits', {{input: {{itemId: id, maxLoans: Number(document.getElementById('maxLoans').value), loanDays: 14}}}});
  document.getElementById('msg').textContent = r.errors ? r.errors[0].message : 'Saved'; }};
document.getElementById('repair').onclick = async () => {{
  const r = await gql('RequestRepair', {{input: {{itemId: id, note: 'loose handle'}}}});
  document.getElementById('msg').textContent = r.data.requestRepair.accepted ? 'Repair requested' : 'Failed'; }};""",
            )
        if route == "/dashboard":
            return self._module_html(
                "Dashboard",
                """<h1>Dashboard</h1>
<p>Overdue <span class="badge" id="overdue" aria-label="overdue"></span></p>
<table class="wide-report"><tr><td>On loan</td><td id="onloan"></td><td>Members</td><td id="members"></td></tr></table>""",
                """
console.error('Warning: Text content did not match. Server: "0" Client: "4" (hydration mismatch)');
async function load() {
  const r = await gql('DashboardStats', {});
  document.getElementById('overdue').textContent = String(r.data.stats.overdue - r.data.stats.returned);
  document.getElementById('onloan').textContent = r.data.stats.onLoan;
  document.getElementById('members').textContent = r.data.stats.members;
}
window.addEventListener('branch', load); load();""",
            )
        return Response.html("<h1>Not found</h1>", 404)

    def _members_page(self, path: str) -> Response:
        api = """
async function api(method, path) {
  let token = sessionStorage.getItem('members.token');
  if (!token) { token = (await (await fetch('/api/token')).json()).token; sessionStorage.setItem('members.token', token); }
  const r = await fetch(path, {method, headers: {Authorization: 'Bearer ' + token}});
  return r.status === 204 ? null : r.json();
}"""
        route = route_of(path)
        if route == "/members":
            return self._module_html(
                "Members",
                """<h1>Members</h1><ul id="list"></ul>
<div role="dialog" aria-label="Delete member?" id="confirm" hidden><button id="del">Delete</button></div>""",
                api
                + """
let doomed = null;
async function load() {
  const list = await api('GET', '/api/members');
  document.getElementById('list').innerHTML = list.map(m =>
    `<li><a href="/modules/members/members/${m.id}">${m.name}</a> <button data-testid="delete-member" data-id="${m.id}">Delete</button></li>`).join('');
  document.querySelectorAll('[data-testid=delete-member]').forEach(b => b.onclick = () => { doomed = b.dataset.id; document.getElementById('confirm').hidden = false; });
}
document.getElementById('del').onclick = async () => { await api('DELETE', '/api/members/' + doomed); document.getElementById('confirm').hidden = true; load(); };
load();""",
            )
        if route == "/members/:memberId":
            member_id = path.split("/")[2]
            return self._module_html(
                "Member",
                '<article data-testid="member-detail"><h1 id="name"></h1></article>',
                api
                + f"""
api('GET', '/api/members/' + {json.dumps(member_id)}).then(m => document.getElementById('name').textContent = m ? m.name : 'Not found');""",
            )
        return Response.html("<h1>Not found</h1>", 404)


def _trace_id(header: str) -> str | None:
    m = re.fullmatch(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}", header.strip())
    return m.group(1) if m else None


def route_of(path: str) -> str | None:
    """The route pattern a concrete path belongs to."""
    for route in ROUTES:
        pattern = "^" + re.sub(r":\w+", r"[^/]+", route) + "/?$"
        if re.match(pattern, path):
            return route
    return None


@contextlib.contextmanager
def running(build: str = "a") -> Iterator[Twin]:
    """Serve the twin on a background thread for the duration of a test."""
    twin = Twin(build)
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def run() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(twin.start())
        started.set()
        loop.run_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    started.wait(5)
    try:
        yield twin
    finally:
        asyncio.run_coroutine_threadsafe(twin.stop(), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the synthetic twin")
    parser.add_argument("--build", choices=("a", "b"), default="a")
    args = parser.parse_args()
    with running(args.build) as twin:
        print(f"app {twin.origin('app')}  members {twin.origin('members')}  login {twin.origin('login')}", flush=True)
        threading.Event().wait()


if __name__ == "__main__":
    main()
