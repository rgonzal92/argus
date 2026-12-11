/** REST calls with the bearer token the shell handed over (`accessToken`), or one fetched from `/api/token`. */

export class HttpError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

async function ensureToken(refresh = false): Promise<void> {
  if (!refresh && sessionStorage.getItem('configTool.token')) return;
  const res = await fetch('/api/token', { credentials: 'same-origin' });
  if (res.status === 401) window.location.reload();
  if (!res.ok) throw new HttpError(res.status, 'Could not get an access token');
  const { token } = (await res.json()) as { token: string };
  sessionStorage.setItem('configTool.token', token);
}

async function send(path: string, init: RequestInit): Promise<Response> {
  return fetch(path, {
    ...init,
    headers: {
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      Authorization: `Bearer ${sessionStorage.getItem('configTool.token')}`,
    },
  });
}

export async function http<T>(path: string, init: RequestInit = {}): Promise<T> {
  await ensureToken();
  let res = await send(path, init);
  if (res.status === 401) {
    await ensureToken(true); // the stored token went stale
    res = await send(path, init);
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => null)) as { error?: string; message?: string } | null;
    throw new HttpError(res.status, body?.message ?? body?.error ?? `Request failed (${res.status})`);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}
