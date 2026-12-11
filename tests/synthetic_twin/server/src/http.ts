/** Small HTTP helpers shared by every handler. */
import type { IncomingMessage, OutgoingHttpHeaders, ServerResponse } from 'node:http';

export function send(
  res: ServerResponse, status: number, body: string | Buffer, headers: OutgoingHttpHeaders = {},
): void {
  res.writeHead(status, { 'cache-control': 'no-store', ...headers });
  res.end(body);
}

export const json = (res: ServerResponse, data: unknown, status = 200, headers: OutgoingHttpHeaders = {}): void =>
  send(res, status, JSON.stringify(data), { 'content-type': 'application/json; charset=utf-8', ...headers });

export const html = (res: ServerResponse, text: string, status = 200, headers: OutgoingHttpHeaders = {}): void =>
  send(res, status, text, { 'content-type': 'text/html; charset=utf-8', ...headers });

export const text = (res: ServerResponse, body: string, status = 200, headers: OutgoingHttpHeaders = {}): void =>
  send(res, status, body, { 'content-type': 'text/plain; charset=utf-8', ...headers });

export const redirect = (res: ServerResponse, location: string, headers: OutgoingHttpHeaders = {}): void =>
  send(res, 302, '', { location, ...headers });

export function cookies(req: IncomingMessage): Record<string, string> {
  const out: Record<string, string> = {};
  for (const part of (req.headers.cookie ?? '').split(';')) {
    const i = part.indexOf('=');
    if (i > 0) out[part.slice(0, i).trim()] = decodeURIComponent(part.slice(i + 1).trim());
  }
  return out;
}

const MAX_BODY = 1 << 20;
export async function readBody(req: IncomingMessage): Promise<Buffer> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    size += (chunk as Buffer).length;
    if (size > MAX_BODY) throw new Error('body too large');
    chunks.push(chunk as Buffer);
  }
  return Buffer.concat(chunks);
}

export async function readJson(req: IncomingMessage): Promise<unknown> {
  const body = await readBody(req);
  return body.length ? JSON.parse(body.toString('utf8')) : {};
}

/** The trace id of a W3C `traceparent` header, or null. */
export function traceIdOf(req: IncomingMessage): string | null {
  const m = /^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$/.exec(String(req.headers.traceparent ?? '').trim());
  return m ? m[1] : null;
}

export const escapeHtml = (s: string): string =>
  s.replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]!);

export const isLoopback = (req: IncomingMessage): boolean =>
  ['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(req.socket.remoteAddress ?? '');
