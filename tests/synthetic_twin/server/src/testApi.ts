/** /__test__/*: the control API the Python test bridge uses. Ephemeral mode only, loopback callers only, no auth. */
import type { IncomingMessage, ServerResponse } from 'node:http';
import { json, readJson } from './http';
import { publishUnit } from './live';
import { runtime } from './runtime';
import { state, type UnitStatus } from './state';
import { closeAllSockets } from './sockets';

const SETTINGS = new Set(['build', 'cookieMaxAge', 'envGated']);
const STATUSES: UnitStatus[] = ['Online', 'Offline', 'Fault'];

const settings = () => ({ build: state.build, cookieMaxAge: state.cookieMaxAge, envGated: state.envGated });

/** Collections /__test__/patch may change: every id-keyed map in the state. */
function collection(name: unknown): Record<string, Record<string, unknown>> | null {
  if (typeof name !== 'string' || SETTINGS.has(name) || name === 'logs' || !Object.hasOwn(state, name)) return null;
  const value = (state as unknown as Record<string, unknown>)[name];
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, Record<string, unknown>>)
    : null;
}

export async function handleTestApi(req: IncomingMessage, res: ServerResponse, url: URL): Promise<void> {
  const route = `${req.method} ${url.pathname}`;
  let body: Record<string, unknown> = {};
  if (req.method === 'POST') {
    try {
      body = ((await readJson(req)) ?? {}) as Record<string, unknown>;
    } catch {
      return json(res, { error: 'invalid JSON' }, 400);
    }
  }
  switch (route) {
    case 'GET /__test__/state':
      return json(res, { ...state, origins: runtime.origins });
    case 'POST /__test__/state': {
      if ('build' in body) {
        if (body.build !== 'a' && body.build !== 'b') return json(res, { error: 'build is "a" or "b"' }, 400);
        state.build = body.build;
      }
      if ('cookieMaxAge' in body) {
        const v = body.cookieMaxAge;
        if (v !== null && !(typeof v === 'number' && Number.isInteger(v))) {
          return json(res, { error: 'cookieMaxAge is null or an integer' }, 400);
        }
        state.cookieMaxAge = v;
      }
      if ('envGated' in body) {
        if (typeof body.envGated !== 'boolean') return json(res, { error: 'envGated is a boolean' }, 400);
        state.envGated = body.envGated;
      }
      return json(res, settings());
    }
    case 'POST /__test__/patch': {
      const coll = collection(body.collection);
      if (!coll) return json(res, { error: `unknown collection ${String(body.collection)}` }, 400);
      const id = body.id;
      if (typeof id !== 'string' || !id) return json(res, { error: 'id is required' }, 400);
      if (body.fields === null) {
        const existed = Object.hasOwn(coll, id);
        delete coll[id];
        return json(res, { deleted: existed });
      }
      if (!body.fields || typeof body.fields !== 'object') return json(res, { error: 'fields is an object or null' }, 400);
      const fields = body.fields as Record<string, unknown>;
      coll[id] = Object.assign(coll[id] ?? { id }, fields);
      if (body.collection === 'units' && 'status' in fields) publishUnit(state.units[id]);
      return json(res, coll[id]);
    }
    case 'POST /__test__/drop-sessions':
      for (const key of ['sessions', 'idpSessions', 'tokens', 'codes'] as const) state[key] = {};
      return json(res, { ok: true });
    case 'POST /__test__/disconnect-ws':
      return json(res, { closed: closeAllSockets() });
    case 'POST /__test__/emit-status': {
      const unit = state.units[String(body.unitId)];
      if (!unit) return json(res, { error: 'unknown unit' }, 404);
      if (!STATUSES.includes(body.status as UnitStatus)) return json(res, { error: 'status is Online, Offline or Fault' }, 400);
      unit.status = body.status as UnitStatus;
      publishUnit(unit);
      return json(res, unit);
    }
    default:
      return json(res, { error: 'not found' }, 404);
  }
}
