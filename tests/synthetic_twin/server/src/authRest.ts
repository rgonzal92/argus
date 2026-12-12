/** Sign-in (the login origin's identity provider and each app origin's callback), /me, and the REST endpoints. */
import { randomBytes, randomUUID } from 'node:crypto';
import type { IncomingMessage, ServerResponse } from 'node:http';
import { escapeHtml, html, json, readBody, readJson, redirect, send, cookies, traceIdOf } from './http';
import { makePdf } from './pdf';
import { runtime } from './runtime';
import {
  APP_ROLES,
  DEVICE_SERVICE,
  endSignIn,
  log,
  nextId,
  nowIso,
  PERSONAS,
  state,
  userOf,
  type AppRole,
  type ConfigTransfer,
  type Persona,
} from './state';

export interface Auth {
  persona: Persona;
  username: string;
  source: 'UI' | 'API';
  idp: string;
}

const newSecret = (): string => randomBytes(12).toString('hex');

export function setCookie(name: string, value: string): string {
  const kept = state.cookieMaxAge == null ? '' : `; Max-Age=${state.cookieMaxAge}`;
  return `${name}=${value}; Path=/; HttpOnly; SameSite=Lax${kept}`;
}
const clearCookie = (name: string): string => `${name}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0`;

const authFrom = (persona: Persona, idp: string, source: 'UI' | 'API'): Auth => ({
  persona,
  username: userOf(persona).username,
  source,
  idp,
});

/** The origin's session cookie only (what pages need). */
export function sessionAuth(role: AppRole, req: IncomingMessage): Auth | null {
  const s = state.sessions[cookies(req)[`${role}_sid`] ?? ''];
  return s && s.role === role ? authFrom(s.persona, s.idp, 'UI') : null;
}

export function tokenAuth(token: string | null | undefined): Auth | null {
  const g = token ? state.tokens[token] : undefined;
  return g ? authFrom(g.persona, g.idp, 'API') : null;
}

/** API calls: the origin's session cookie, or `Authorization: Bearer <token>`. */
export function apiAuth(role: AppRole, req: IncomingMessage): Auth | null {
  const header = String(req.headers.authorization ?? '');
  return sessionAuth(role, req) ?? (header.startsWith('Bearer ') ? tokenAuth(header.slice(7).trim()) : null);
}

export function signInRedirect(role: AppRole, res: ServerResponse, pathAndQuery: string): void {
  const back = `${runtime.origins[role]}/auth/callback?next=${encodeURIComponent(pathAndQuery)}`;
  redirect(res, `${runtime.origins.login}/authorize?return=${encodeURIComponent(back)}`);
}

// ------------------------------------------------------------------ login origin

const PAGE_STYLE = `
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,sans-serif;background:#f3f5f8;color:#1b2430}
main{max-width:380px;margin:10vh auto;padding:28px 24px;background:#fff;border-radius:10px;box-shadow:0 2px 12px #0001}
@media (max-width:440px){main{margin:24px 12px}}
h1{font-size:22px;margin:0 0 16px}label{display:block;font-weight:600;margin:14px 0 4px}
input{width:100%;padding:9px 10px;border:1px solid #8a94a6;border-radius:6px;font:inherit}
button{margin-top:20px;width:100%;padding:10px;border:0;border-radius:6px;background:#1f5fbf;color:#fff;font:inherit;font-weight:600;cursor:pointer}
[role=alert]{background:#fdecea;color:#8a1c12;border-radius:6px;padding:8px 10px;margin-bottom:8px}
a{color:#1f5fbf}`;

function page(title: string, body: string): string {
  return `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${title} · Atlas Ops</title><link rel="icon" href="data:,"><style>${PAGE_STYLE}</style></head>
<body><main>${body}</main></body></html>`;
}

function loginPage(back: string, username = '', error = ''): string {
  return page(
    'Sign in',
    `<h1 data-testid="PageTitle-title-display">Sign in to Atlas Ops</h1>
${error ? `<div role="alert" data-testid="LoginForm-error-alert">${escapeHtml(error)}</div>` : ''}
<form method="post" action="/login" data-testid="LoginForm-container">
<input type="hidden" name="return" value="${escapeHtml(back)}">
<label for="username">Username</label>
<input id="username" name="username" autocomplete="username" required value="${escapeHtml(username)}" data-testid="LoginForm-username-input">
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required data-testid="LoginForm-password-input">
<button type="submit" data-testid="LoginForm-submit-button">Sign in</button>
</form>`,
  );
}

/** Where to go after sign-in: a callback on one of our app origins, else the shell's. */
function safeReturn(back: string): string {
  const ok = APP_ROLES.some((r) => back.startsWith(`${runtime.origins[r]}/`));
  return ok ? back : `${runtime.origins.app}/auth/callback?next=%2F`;
}

function issueCode(res: ServerResponse, persona: Persona, idp: string, back: string, headers = {}): void {
  const code = newSecret();
  state.codes[code] = { persona, idp };
  const target = safeReturn(back);
  redirect(res, `${target}${target.includes('?') ? '&' : '?'}code=${code}`, headers);
}

export async function handleLogin(req: IncomingMessage, res: ServerResponse, url: URL): Promise<void> {
  const back = url.searchParams.get('return') ?? '';
  const path = url.pathname;
  if (path === '/authorize') {
    const idp = cookies(req).idp_sid ?? '';
    const session = state.idpSessions[idp];
    if (session) return issueCode(res, session.persona, idp, back);
    return redirect(res, `/login?return=${encodeURIComponent(back)}`);
  }
  if (path === '/login' && req.method === 'POST') {
    const form = new URLSearchParams((await readBody(req)).toString('utf8'));
    const username = (form.get('username') ?? '').trim();
    const persona = (Object.keys(PERSONAS) as Persona[]).find((p) => userOf(p).username === username);
    if (!persona || form.get('password') !== PERSONAS[persona].password) {
      return html(res, loginPage(form.get('return') ?? '', username, 'Unknown username or password.'), 400);
    }
    const idp = newSecret();
    state.idpSessions[idp] = { persona, createdAt: nowIso() };
    return issueCode(res, persona, idp, form.get('return') ?? '', { 'set-cookie': setCookie('idp_sid', idp) });
  }
  if (path === '/login') return html(res, loginPage(back));
  if (path === '/logout') {
    const idp = cookies(req).idp_sid;
    if (idp) endSignIn(idp);
    const again = `/authorize?return=${encodeURIComponent(`${runtime.origins.app}/auth/callback?next=%2F`)}`;
    return html(
      res,
      page(
        'Signed out',
        `<h1 data-testid="PageTitle-title-display">Signed out</h1>
<p>You have signed out of Atlas Ops on every module.</p>
<p><a href="${escapeHtml(again)}" data-testid="SignedOut-signIn-link">Sign in again</a></p>`,
      ),
      200,
      { 'set-cookie': clearCookie('idp_sid') },
    );
  }
  if (path === '/') return redirect(res, '/login');
  return html(res, page('Not found', '<h1 data-testid="PageTitle-title-display">Not found</h1>'), 404);
}

// ------------------------------------------------------------------ app origins: callback, logout, /me

export function handleCallback(role: AppRole, res: ServerResponse, url: URL): void {
  const code = url.searchParams.get('code') ?? '';
  const grant = state.codes[code];
  delete state.codes[code];
  if (!grant || !state.idpSessions[grant.idp]) {
    return html(
      res,
      page(
        'Sign-in failed',
        '<h1 data-testid="PageTitle-title-display">Sign-in failed</h1>' +
          '<p role="alert">The sign-in link has expired. Reload the page to try again.</p>',
      ),
      400,
    );
  }
  const sid = newSecret();
  state.sessions[sid] = { role, persona: grant.persona, idp: grant.idp, createdAt: nowIso() };
  const next = url.searchParams.get('next') ?? '/';
  const safe = next.startsWith('/') && !next.startsWith('//') ? next : '/';
  redirect(res, safe, { 'set-cookie': setCookie(`${role}_sid`, sid) });
}

export function handleAppLogout(role: AppRole, req: IncomingMessage, res: ServerResponse): void {
  const s = state.sessions[cookies(req)[`${role}_sid`] ?? ''];
  if (s) endSignIn(s.idp);
  redirect(res, `${runtime.origins.login}/logout`, { 'set-cookie': clearCookie(`${role}_sid`) });
}

export function meOf(auth: Auth) {
  const user = userOf(auth.persona);
  return {
    persona: auth.persona,
    roles: PERSONAS[auth.persona].roles,
    username: user.username,
    organizationId: user.organizationId,
    organizations: Object.values(state.organizations).map(({ id, name, timezone }) => ({ id, name, timezone })),
  };
}

// ------------------------------------------------------------------ REST

/** /api/*: logs each call (with the traceparent's trace id) and echoes x-request-id. */
export async function handleRest(role: AppRole, req: IncomingMessage, res: ServerResponse, url: URL): Promise<void> {
  log(DEVICE_SERVICE, `INFO rest ${req.method} ${url.pathname}`, traceIdOf(req));
  const requestId = req.headers['x-request-id'];
  if (typeof requestId === 'string' && requestId) res.setHeader('x-request-id', requestId);
  const auth = apiAuth(role, req);
  if (!auth) return json(res, { error: 'unauthenticated' }, 401);
  const path = url.pathname;
  const method = req.method ?? 'GET';

  if (path === '/api/token' && method === 'GET') {
    const token = newSecret();
    state.tokens[token] = { persona: auth.persona, idp: auth.idp };
    return json(res, { token });
  }
  if (path === '/api/config-presets' && method === 'GET') return json(res, Object.values(state.configPresets));
  if (path === '/api/reports/pdf' && method === 'POST') {
    const body = (await readJson(req).catch(() => ({}))) as { title?: unknown; rows?: unknown };
    const title = typeof body.title === 'string' && body.title ? body.title : 'Atlas Ops report';
    const rows = Array.isArray(body.rows) ? body.rows : [];
    const lines = rows.map((r) => {
      const row = r as { label?: unknown; value?: unknown };
      return `${String(row.label ?? '')}: ${String(row.value ?? '')}`;
    });
    return send(res, 200, makePdf(title, lines), {
      'content-type': 'application/pdf',
      'content-disposition': 'inline; filename="report.pdf"',
    });
  }
  const m = /^\/api\/config-transfers(?:\/([^/]+))?$/.exec(path);
  if (m) {
    const id = m[1] ? decodeURIComponent(m[1]) : null;
    if (method === 'GET' && !id) return json(res, Object.values(state.configTransfers));
    if (method === 'GET' && id) {
      const t = state.configTransfers[id];
      return t ? json(res, t) : json(res, { error: 'not found' }, 404);
    }
    if (method === 'POST' && !id) {
      if (auth.persona !== 'admin') return json(res, { error: 'forbidden' }, 403);
      let body: Record<string, unknown>;
      try {
        body = (await readJson(req)) as Record<string, unknown>;
      } catch {
        return json(res, { error: 'invalid JSON' }, 400);
      }
      const name = typeof body.name === 'string' ? body.name.trim() : '';
      if (!name) return json(res, { error: 'name is required' }, 400);
      const presetId = typeof body.presetId === 'string' && state.configPresets[body.presetId] ? body.presetId : 'preset-01';
      const organizationId =
        typeof body.organizationId === 'string' && state.organizations[body.organizationId]
          ? body.organizationId
          : userOf(auth.persona).organizationId;
      const transfer: ConfigTransfer = {
        id: randomUUID(), // a Guid, as the service's controller would mint
        organizationId,
        name,
        presetId,
        sourceUnitId: typeof body.sourceUnitId === 'string' ? body.sourceUnitId : '',
        targetUnitIds: Array.isArray(body.targetUnitIds) ? body.targetUnitIds.map(String) : [],
        status: 'Pending',
        createdAt: nowIso(),
        createdBy: auth.username,
      };
      state.configTransfers[transfer.id] = transfer;
      return json(res, transfer, 201);
    }
    if (method === 'DELETE' && id) {
      // planted: no role check here, so readonly may delete (the C# controller says admin only)
      if (!state.configTransfers[id]) return json(res, { error: 'not found' }, 404);
      delete state.configTransfers[id];
      log(DEVICE_SERVICE, `INFO config transfer ${id} deleted by ${auth.username}`);
      return send(res, 204, '');
    }
    return json(res, { error: 'method not allowed' }, 405);
  }
  return json(res, { error: 'not found' }, 404);
}
