/** WebSocket upgrades on every app origin: graphql-ws on /graphql, the Remote Panel on /ws/panel/:unitId.
 * Auth: the origin's session cookie, or a bearer token as `?token=` (or, for graphql-ws, connectionParams `token`
 * or `authorization: "Bearer …"`). Without any, the socket closes with 4401. */
import type { IncomingMessage } from 'node:http';
import type { Duplex } from 'node:stream';
import { useServer } from 'graphql-ws/use/ws';
import { WebSocketServer } from 'ws';
import { sessionAuth, tokenAuth, type Auth } from './authRest';
import { logOperation, roots, schema, type Ctx } from './graphql';
import { attachPanel } from './remotePanelWs';
import type { AppRole } from './state';

const graphqlWss = new WebSocketServer({ noServer: true });
const panelWss = new WebSocketServer({ noServer: true });
const authOfRequest = new WeakMap<IncomingMessage, Auth>();
const UNAUTHORIZED = 4401;

const ctxOf = (auth: Auth): Ctx => ({ persona: auth.persona, username: auth.username, source: auth.source, traceId: null });

useServer<Record<string, unknown> | undefined, { auth: Auth }>(
  {
    schema,
    roots,
    onConnect: (ctx) => {
      const params = ctx.connectionParams ?? {};
      const bearer =
        typeof params.token === 'string'
          ? params.token
          : typeof params.authorization === 'string'
            ? params.authorization.replace(/^Bearer\s+/i, '')
            : null;
      const auth = authOfRequest.get(ctx.extra.request) ?? tokenAuth(bearer);
      if (!auth) {
        ctx.extra.socket.close(UNAUTHORIZED, 'Unauthorized');
        return false;
      }
      ctx.extra.auth = auth;
      return true;
    },
    context: (ctx) => ctxOf(ctx.extra.auth!),
    onSubscribe: (ctx, _id, payload) => {
      logOperation(payload.operationName, ctxOf(ctx.extra.auth!));
    },
  },
  graphqlWss,
);

/** Takes the upgrade if the path is ours; returns false to leave it to someone else (Vite's HMR in dev). */
export function handleUpgrade(role: AppRole, req: IncomingMessage, socket: Duplex, head: Buffer): boolean {
  const url = new URL(req.url ?? '/', 'http://localhost');
  const auth = sessionAuth(role, req) ?? tokenAuth(url.searchParams.get('token'));
  if (url.pathname === '/graphql') {
    if (auth) authOfRequest.set(req, auth);
    graphqlWss.handleUpgrade(req, socket, head, (ws) => graphqlWss.emit('connection', ws, req));
    return true;
  }
  const panel = /^\/ws\/panel\/([^/]+)$/.exec(url.pathname);
  if (panel) {
    panelWss.handleUpgrade(req, socket, head, (ws) => {
      if (!auth) return ws.close(UNAUTHORIZED, 'Unauthorized');
      attachPanel(ws, decodeURIComponent(panel[1]), auth);
    });
    return true;
  }
  return false;
}

/** Drops every open WebSocket as a network failure would (the clients see 1006 and reconnect). */
export function closeAllSockets(): number {
  let n = 0;
  for (const wss of [graphqlWss, panelWss]) {
    for (const ws of wss.clients) {
      ws.terminate();
      n += 1;
    }
  }
  return n;
}
