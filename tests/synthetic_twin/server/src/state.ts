/** The one in-memory store. Every collection is a plain object keyed by id, so /__test__/state can dump it as is. */
import { seed } from './seed';

export type Persona = 'admin' | 'readonly';
export type AppRole = 'app' | 'main' | 'config_tool' | 'analytics';
export type Role = AppRole | 'login';
export type UnitStatus = 'Online' | 'Offline' | 'Fault';

export const APP_ROLES: readonly AppRole[] = ['app', 'main', 'config_tool', 'analytics'];
export const ROLES: readonly Role[] = [...APP_ROLES, 'login'];
export { FAULT_UNIT_ID, LIVE_GROUP_ID, LIVE_UNIT_ID } from './ids';
export const GATEWAY = 'atlas-gateway';
export const DEVICE_SERVICE = 'atlas-device-service';

export interface PersonaInfo {
  password: string;
  userId: string;
  roles: string[];
}
export const PERSONAS: Record<Persona, PersonaInfo> = {
  admin: { password: 'atlas-admin', userId: 'usr-01', roles: ['admin', 'operator', 'viewer'] },
  readonly: { password: 'atlas-readonly', userId: 'usr-02', roles: ['viewer'] },
};

export interface LogLine {
  ts_ms: number;
  service_name: string;
  line: string;
}
export interface Session {
  role: AppRole;
  persona: Persona;
  idp: string;
  createdAt: string;
}
export interface IdpSession {
  persona: Persona;
  createdAt: string;
}
export interface Grant {
  persona: Persona;
  idp: string;
}

export interface Organization {
  id: string;
  name: string;
  timezone: string;
  shortZone: string;
  address: string;
  contactEmail: string;
  alarmDelayMinutes: number;
}
export interface User {
  id: string;
  username: string;
  displayName: string;
  email: string;
  role: string;
  organizationId: string;
  active: boolean;
  lastLoginAt: string;
}
export interface UnitSettings {
  airflowLimit: number;
  alias: string;
  commissionedAt: string;
  purgeDuration: string;
  fanSpeed: number;
  enabledStages: string[];
  tags: string[];
  notes: string;
  ecoMode: boolean;
}
export interface Unit {
  id: string;
  organizationId: string;
  name: string;
  status: UnitStatus;
  model: string;
  firmware: string;
  zone: string;
  groupId: string | null;
  lat: number;
  lng: number;
  lastSeenAt: string;
  uptimeSeconds: number;
  supplyTempC: number;
  setpointC: number;
  hasHeating: boolean;
  hasCooling: boolean;
  hasHumidity: boolean;
  isLiveCommandTarget: boolean;
  mode: string;
  decommissioned: boolean;
  override: string | null;
  settings: UnitSettings;
}
export interface UnitCheck {
  id: string;
  unitId: string;
  note: string;
  requestedBy: string;
  createdAt: string;
}
export interface SharedView {
  id: string;
  page: string;
  name: string;
  columns: string[];
  filterModel: string;
  owner: string;
}
export interface Group {
  id: string;
  organizationId: string;
  name: string;
  mode: string;
  unitIds: string[];
}
export interface DayPlanEntry {
  time: string;
  command: string;
}
export interface DayPlan {
  id: string;
  organizationId: string;
  name: string;
  entries: DayPlanEntry[];
}
export interface ScheduledTask {
  id: string;
  organizationId: string;
  name: string;
  target: string;
  targetLabel: string;
  command: string;
  nextRunAt: string;
  durationMinutes: number;
  recurrence: { weekdays: number[]; specialDates: string[] };
  dayPlanId: string | null;
  status: 'Scheduled' | 'Running' | 'Done' | 'Failed';
  lastRunAt: string | null;
}
export interface Alert {
  id: string;
  organizationId: string;
  unitId: string;
  severity: string;
  message: string;
  raisedAt: string;
  clearedAt: string | null;
  kind: string;
  state: string;
  acknowledged: boolean;
}
export interface ActivityEntry {
  id: string;
  organizationId: string;
  entityType: string;
  entityId: string;
  action: string;
  outcome: string;
  actor: string;
  source: string;
  at: string;
}
export interface Command {
  id: string;
  organizationId: string;
  entityType: string;
  targetId: string;
  command: string;
  value: string | null;
  status: 'Queued' | 'Running' | 'Done' | 'Failed';
  sentAt: string;
  updatedAt: string;
  sentBy: string;
}
export interface Banner {
  id: string;
  message: string;
  severity: string;
  active: boolean;
  updatedAt: string;
}
export interface AlertRule {
  id: string;
  organizationId: string;
  name: string;
  threshold: number;
  enabled: boolean;
  notify: string;
}
export interface ConfigTransfer {
  id: string;
  organizationId: string;
  name: string;
  presetId: string;
  sourceUnitId: string;
  targetUnitIds: string[];
  status: string;
  createdAt: string;
  createdBy: string;
}
export interface ConfigPreset {
  id: string;
  name: string;
  model: string;
  description: string;
  airflowLimit: number;
  fanSpeed: number;
  ecoMode: boolean;
  updatedAt: string;
}
export interface Preferences {
  colorScheme: string;
}

export interface Collections {
  organizations: Record<string, Organization>;
  users: Record<string, User>;
  units: Record<string, Unit>;
  unitChecks: Record<string, UnitCheck>;
  groups: Record<string, Group>;
  tasks: Record<string, ScheduledTask>;
  dayPlans: Record<string, DayPlan>;
  alerts: Record<string, Alert>;
  activity: Record<string, ActivityEntry>;
  commands: Record<string, Command>;
  banners: Record<string, Banner>;
  alertRules: Record<string, AlertRule>;
  sharedViews: Record<string, SharedView>;
  configTransfers: Record<string, ConfigTransfer>;
  configPresets: Record<string, ConfigPreset>;
  preferences: Record<Persona, Preferences>;
}

export interface State extends Collections {
  build: 'a' | 'b';
  cookieMaxAge: number | null;
  envGated: boolean;
  logs: LogLine[];
  sessions: Record<string, Session>;
  idpSessions: Record<string, IdpSession>;
  codes: Record<string, Grant>;
  tokens: Record<string, Grant>;
}

/** Midnight UTC of the day the server starts: every seeded time is a fixed offset from it. */
export const DAY0 = (() => {
  const d = new Date();
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
})();

export const state: State = {
  build: 'a',
  cookieMaxAge: null,
  envGated: false,
  logs: [],
  sessions: {},
  idpSessions: {},
  codes: {},
  tokens: {},
  ...seed(DAY0),
};

let verbose = false;
/** Echo log lines to stdout (dev and start modes; never in ephemeral mode, whose stdout carries only the ports). */
export function setVerbose(on: boolean): void {
  verbose = on;
}

export function log(service: string, line: string, traceId?: string | null): void {
  const text = traceId ? `${line} trace_id=${traceId}` : line;
  state.logs.push({ ts_ms: Date.now(), service_name: service, line: text });
  if (verbose) process.stdout.write(`[${service}] ${text}\n`);
}

export const iso = (ms: number): string => new Date(ms).toISOString();
export const nowIso = (): string => iso(Date.now());

let counter = 1000;
/** Ids for records made at run time: `<prefix>-1001`, `<prefix>-1002`, … (never reused, never seed-shaped). */
export function nextId(prefix: string): string {
  counter += 1;
  return `${prefix}-${counter}`;
}

export function addActivity(row: Omit<ActivityEntry, 'id' | 'at'>): ActivityEntry {
  const entry: ActivityEntry = { id: nextId('act'), at: nowIso(), ...row };
  state.activity[entry.id] = entry;
  return entry;
}

export function userOf(persona: Persona): User {
  return state.users[PERSONAS[persona].userId];
}

/** The units a task target touches: "all" (the task's org), "unit:<id>" or "group:<id>". */
export function unitsOfTarget(target: string, organizationId: string): Unit[] {
  const units = Object.values(state.units);
  if (target === 'all') return units.filter((u) => u.organizationId === organizationId);
  const [kind, id] = target.split(':', 2);
  if (kind === 'unit') return units.filter((u) => u.id === id);
  if (kind === 'group') {
    const ids = new Set(state.groups[id]?.unitIds ?? []);
    return units.filter((u) => ids.has(u.id));
  }
  return [];
}

/** Ends an identity session and every origin session and token made from it. */
export function endSignIn(idp: string): void {
  delete state.idpSessions[idp];
  for (const [sid, s] of Object.entries(state.sessions)) if (s.idp === idp) delete state.sessions[sid];
  for (const [t, g] of Object.entries(state.tokens)) if (g.idp === idp) delete state.tokens[t];
  for (const [c, g] of Object.entries(state.codes)) if (g.idp === idp) delete state.codes[c];
}
