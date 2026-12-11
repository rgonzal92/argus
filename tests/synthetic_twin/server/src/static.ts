/** Serves the built bundles in web/dist/<app>: real files as they are, every other page path as index.html (the
 * apps route on the client). A missing bundle gives a plain 503 "not built" page instead of a crash. */
import { createReadStream, existsSync, statSync } from 'node:fs';
import type { ServerResponse } from 'node:http';
import { extname, join, resolve, sep } from 'node:path';
import { html, send } from './http';
import { WEB_ROOT } from './paths';
import type { AppRole } from './state';

export const APP_DIR: Record<AppRole, string> = {
  app: 'shell',
  main: 'main',
  config_tool: 'config-tool',
  analytics: 'analytics',
};

const MIME: Record<string, string> = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.map': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.txt': 'text/plain; charset=utf-8',
  '.pbf': 'application/x-protobuf',
};

export const distRoot = (role: AppRole): string => join(WEB_ROOT, 'dist', APP_DIR[role]);

export function notBuilt(res: ServerResponse, app: string, how: string): void {
  html(
    res,
    `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Not built · Atlas Ops</title>
<link rel="icon" href="data:,"></head><body><h1>Not built</h1><p>The ${app} app is not built yet. ${how}</p></body></html>`,
    503,
  );
}

/** A file under the bundle for this URL path, or null. */
export function fileFor(role: AppRole, pathname: string): string | null {
  const root = distRoot(role);
  let rel: string;
  try {
    rel = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  const file = resolve(root, `.${rel}`);
  if (file !== root && !file.startsWith(root + sep)) return null;
  try {
    return statSync(file).isFile() ? file : null;
  } catch {
    return null;
  }
}

export function serveFile(res: ServerResponse, file: string, pathname: string): void {
  const hashed = pathname.startsWith('/assets/');
  res.writeHead(200, {
    'content-type': MIME[extname(file).toLowerCase()] ?? 'application/octet-stream',
    'cache-control': hashed ? 'public, max-age=31536000, immutable' : 'no-store',
  });
  createReadStream(file).pipe(res);
}

/** A page request with a session: the file if it exists, 404 for a missing asset, else the app's index.html. */
export function serveApp(role: AppRole, res: ServerResponse, pathname: string): void {
  const index = join(distRoot(role), 'index.html');
  if (!existsSync(index)) return notBuilt(res, APP_DIR[role], 'Run npm run build in tests/synthetic_twin.');
  const file = fileFor(role, pathname);
  if (file && !file.endsWith('index.html')) return serveFile(res, file, pathname);
  if (extname(pathname)) return send(res, 404, 'Not found', { 'content-type': 'text/plain; charset=utf-8' });
  serveFile(res, index, '/index.html');
}
