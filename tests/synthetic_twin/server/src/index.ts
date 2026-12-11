/** Atlas Ops server: one process, five HTTP + WebSocket listeners (app, main, config_tool, analytics, login).
 *
 *   node dist/index.js                       built bundles on ports 3000/3100/3101/3102/4000 (npm start)
 *   tsx src/index.ts --dev                   same ports, each app served by Vite in middleware mode (npm run dev)
 *   node dist/index.js --ephemeral [--build a|b]
 *       every port 127.0.0.1:0; prints one line {"ports": {...}}; enables /__test__/*; exits when stdin closes.
 */
import { existsSync } from 'node:fs';
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { join } from 'node:path';
import type { ViteDevServer } from 'vite';
import { apiAuth, handleAppLogout, handleCallback, handleLogin, handleRest, meOf, sessionAuth, signInRedirect } from './authRest';
import { runHttp } from './graphql';
import { html, isLoopback, json, readJson, send, text, traceIdOf } from './http';
import { startStatusTicker } from './live';
import { WEB_ROOT } from './paths';
import { runtime } from './runtime';
import { handleUpgrade } from './sockets';
import { APP_DIR, fileFor, notBuilt, serveApp, serveFile } from './static';
import { handleTestApi } from './testApi';
import { startTaskRunner } from './taskRunner';
import { APP_ROLES, ROLES, setVerbose, state, type AppRole, type Role } from './state';

const FIXED_PORTS: Record<Role, number> = { app: 3000, main: 3100, config_tool: 3101, analytics: 3102, login: 4000 };
/** Dev-only paths Vite serves (modules, its client, dependencies): no session needed, like /assets/*. */
const VITE_PATHS = ['/@vite/', '/@id/', '/@fs/', '/src/', '/node_modules/', '/@react-refresh'];

const args = process.argv.slice(2);
runtime.ephemeral = args.includes('--ephemeral');
runtime.devMode = args.includes('--dev');
const buildAt = args.indexOf('--build');
if (buildAt >= 0) {
  const build = args[buildAt + 1];
  if (build !== 'a' && build !== 'b') {
    process.stderr.write('--build takes a or b\n');
    process.exit(2);
  }
  state.build = build;
}
setVerbose(!runtime.ephemeral);

const vites: Partial<Record<AppRole, ViteDevServer>> = {};

function runtimeConfig(role: AppRole): string {
  return `window.__ATLAS__ = ${JSON.stringify({ build: state.build, role, origins: runtime.origins })};\n`;
}

/** The page itself, once signed in: the built bundle, or Vite in dev. */
function serveAppPage(role: AppRole, req: IncomingMessage, res: ServerResponse, path: string): void {
  if (!runtime.devMode) return serveApp(role, res, path);
  const vite = vites[role];
  if (!vite) return notBuilt(res, APP_DIR[role], `Vite could not start it: is web/apps/${APP_DIR[role]}/index.html there?`);
  vite.middlewares(req, res, () => send(res, 404, 'Not found', { 'content-type': 'text/plain; charset=utf-8' }));
}

/** /assets/* (and Vite's own paths in dev) are served without a session. */
function servePublic(role: AppRole, req: IncomingMessage, res: ServerResponse, path: string): void {
  if (runtime.devMode) return serveAppPage(role, req, res, path);
  const file = fileFor(role, path);
  if (file) return serveFile(res, file, path);
  send(res, 404, 'Not found', { 'content-type': 'text/plain; charset=utf-8' });
}

async function handle(role: Role, req: IncomingMessage, res: ServerResponse): Promise<void> {
  const url = new URL(req.url ?? '/', 'http://localhost');
  const path = url.pathname;

  if (path.startsWith('/__test__/')) {
    if (runtime.ephemeral && isLoopback(req)) return handleTestApi(req, res, url);
    return json(res, { error: 'not found' }, 404);
  }
  if (path === '/healthcheck') return text(res, 'OK');
  if (path === '/health' || path === '/version') {
    const gated = role !== 'login' && state.envGated && !sessionAuth(role, req);
    if (!gated) return json(res, path === '/health' ? { ok: true } : { build: state.build });
    return signInRedirect(role as AppRole, res, path);
  }
  if (role === 'login') return handleLogin(req, res, url);

  if (path === '/runtime-config.js') {
    return send(res, 200, runtimeConfig(role), { 'content-type': 'text/javascript; charset=utf-8' });
  }
  if (path === '/auth/callback') return handleCallback(role, res, url);
  if (path === '/auth/logout') return handleAppLogout(role, req, res);
  if (path === '/graphql') {
    if (req.method !== 'POST') return json(res, { errors: [{ message: 'use POST' }] }, 405);
    const auth = apiAuth(role, req);
    if (!auth) return json(res, { errors: [{ message: 'unauthenticated' }] }, 401);
    let body: unknown;
    try {
      body = await readJson(req);
    } catch {
      return json(res, { errors: [{ message: 'invalid JSON' }] }, 400);
    }
    const traceId = traceIdOf(req);
    const { status, payload } = await runHttp(body, {
      persona: auth.persona,
      username: auth.username,
      source: auth.source,
      traceId,
    });
    return json(res, payload, status, traceId ? { 'x-trace-id': traceId } : {});
  }
  if (path.startsWith('/api/')) return handleRest(role, req, res, url);
  if (path === '/me') {
    const auth = apiAuth(role, req);
    return auth ? json(res, meOf(auth)) : signInRedirect(role, res, path + url.search);
  }
  if (path.startsWith('/assets/') || (runtime.devMode && VITE_PATHS.some((p) => path.startsWith(p)))) {
    return servePublic(role, req, res, path);
  }
  if (!sessionAuth(role, req)) return signInRedirect(role, res, path + url.search);
  serveAppPage(role, req, res, path);
}

function onError(res: ServerResponse, err: unknown): void {
  process.stderr.write(`atlas server error: ${err instanceof Error ? err.stack : String(err)}\n`);
  if (res.headersSent) res.destroy();
  else html(res, '<!doctype html><title>Server error</title><h1>Server error</h1>', 500);
}

function listen(role: Role): Promise<Server> {
  return new Promise((resolve, reject) => {
    const server = createServer((req, res) => {
      handle(role, req, res).catch((err) => onError(res, err));
    });
    server.on('upgrade', (req, socket, head) => {
      if (role !== 'login' && handleUpgrade(role, req, socket, head)) return;
      const protocol = String(req.headers['sec-websocket-protocol'] ?? '');
      if (runtime.devMode && /vite-(hmr|ping)/.test(protocol)) return; // Vite's HMR listener takes it
      socket.destroy();
    });
    server.once('error', reject);
    server.listen(runtime.ephemeral ? 0 : FIXED_PORTS[role], '127.0.0.1', () => resolve(server));
  });
}

async function startVite(servers: Record<Role, Server>): Promise<void> {
  const { createServer: createVite } = await import('vite');
  for (const role of APP_ROLES) {
    const dir = join(WEB_ROOT, 'apps', APP_DIR[role]);
    if (!existsSync(join(dir, 'index.html'))) {
      process.stderr.write(`dev: ${APP_DIR[role]} has no index.html yet; it answers 503\n`);
      continue;
    }
    try {
      vites[role] = await createVite({
        configFile: join(dir, 'vite.config.ts'),
        server: { middlewareMode: true, hmr: { server: servers[role] } },
        appType: 'spa',
      });
    } catch (err) {
      process.stderr.write(`dev: Vite could not start ${APP_DIR[role]}: ${String(err)}\n`);
    }
  }
}

async function main(): Promise<void> {
  const servers = {} as Record<Role, Server>;
  try {
    await Promise.all(ROLES.map(async (role) => (servers[role] = await listen(role))));
  } catch (err) {
    process.stderr.write(`atlas server could not listen: ${String(err)}\n`);
    process.exit(1);
  }
  const ports = {} as Record<Role, number>;
  const host = runtime.ephemeral ? '127.0.0.1' : 'localhost';
  for (const role of ROLES) {
    ports[role] = (servers[role].address() as AddressInfo).port;
    runtime.origins[role] = `http://${host}:${ports[role]}`;
  }
  if (runtime.devMode) await startVite(servers);
  startStatusTicker();
  startTaskRunner();

  const stop = (): void => process.exit(0);
  process.on('SIGTERM', stop);
  process.on('SIGINT', stop);
  if (runtime.ephemeral) {
    process.stdout.write(`${JSON.stringify({ ports })}\n`);
    process.stdin.on('end', stop);
    process.stdin.on('close', stop);
    process.stdin.resume();
  } else {
    const mode = runtime.devMode ? 'dev (Vite)' : 'built bundles';
    process.stdout.write(`Atlas Ops, ${mode}:\n`);
    for (const role of ROLES) process.stdout.write(`  ${role.padEnd(12)} ${runtime.origins[role]}\n`);
  }
}

void main();
