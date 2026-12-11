/** GraphQL: the schema in src/schema.graphql, executed with root-value resolvers over the in-memory state. Used by
 * HTTP POST /graphql and by graphql-ws on WS /graphql. Planted behaviour is marked "planted". */
import { readFileSync } from 'node:fs';
import { buildSchema, execute, getOperationAST, GraphQLError, parse, validate, type DocumentNode, type ExecutionResult } from 'graphql';
import { sendCommand, type SendCommandInput } from './commandQueue';
import { badInput, forbidden, notFound } from './errors';
import { SCHEMA_PATH } from './paths';
import { COMMAND_UPDATED, subscribe, UNIT_STATUS } from './pubsub';
import {
  addActivity,
  DEVICE_SERVICE,
  GATEWAY,
  log,
  nextId,
  nowIso,
  PERSONAS,
  state,
  userOf,
  type AlertRule,
  type Banner,
  type Command,
  type DayPlanEntry,
  type Group,
  type Persona,
  type ScheduledTask,
  type SharedView,
  type Unit,
  type UnitSettings,
} from './state';

export interface Ctx {
  persona: Persona;
  username: string;
  /** "UI" for a cookie session, "API" for a bearer token: written to activity rows. */
  source: 'UI' | 'API';
  traceId: string | null;
}

export const schema = buildSchema(readFileSync(SCHEMA_PATH, 'utf8'));

type Args = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
type Resolver = (args: Args, ctx: Ctx) => unknown;

const round1 = (n: number): number => Math.round(n * 10) / 10;
const byNewest =
  <T>(key: keyof T) =>
  (a: T, b: T): number =>
    String(b[key]).localeCompare(String(a[key]));
const orgUnits = (organizationId: string): Unit[] => Object.values(state.units).filter((u) => u.organizationId === organizationId);
const groupView = (g: Group) => ({ ...g, unitCount: g.unitIds.length });
const stableHash = (s: string): number => [...s].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 9973, 7);
const kwhOf = (u: Unit): number => 120 + (stableHash(u.id) % 90);

function requireOrg(id: string) {
  const org = state.organizations[id];
  if (!org) throw badInput('Unknown organization');
  return org;
}
function requireUnit(id: string): Unit {
  const unit = state.units[id];
  if (!unit) throw notFound('Unit');
  return unit;
}
function requireText(value: unknown, field: string, max = 80): string {
  const text = typeof value === 'string' ? value.trim() : '';
  if (!text) throw badInput(`${field} is required`);
  if (text.length > max) throw badInput(`${field} is too long`);
  return text;
}
const validDate = (value: unknown): value is string => typeof value === 'string' && !Number.isNaN(Date.parse(value));

function activity(ctx: Ctx, organizationId: string, entityType: string, entityId: string, action: string): void {
  addActivity({ organizationId, entityType, entityId, action, outcome: 'Done', actor: ctx.username, source: ctx.source });
}

function targetLabel(target: string, organizationId: string): string {
  if (target === 'all') return 'All units';
  const [kind, id] = target.split(':', 2);
  if (kind === 'unit' && state.units[id]?.organizationId === organizationId) return state.units[id].name;
  if (kind === 'group' && state.groups[id]?.organizationId === organizationId) return state.groups[id].name;
  throw badInput('Unknown task target');
}

function reportRows(template: string, organizationId: string, from: number, to: number) {
  const units = orgUnits(organizationId);
  if (template === 'uptime') {
    const count = (s: string): number => units.filter((u) => u.status === s).length;
    const pct = units.length ? round1((count('Online') / units.length) * 100) : 0;
    return {
      title: 'Uptime summary',
      rows: [
        { label: 'Units', value: String(units.length) },
        { label: 'Online', value: String(count('Online')) },
        { label: 'Offline', value: String(count('Offline')) },
        { label: 'Fault', value: String(count('Fault')) },
        { label: 'Online share', value: `${pct} %` },
      ],
    };
  }
  if (template === 'energy') {
    return {
      title: 'Energy by zone',
      rows: zoneEnergy(units).map((z) => ({ label: z.zone, value: `${z.kwh} kWh` })),
    };
  }
  if (template === 'alerts') {
    const alerts = Object.values(state.alerts).filter((a) => {
      const t = Date.parse(a.raisedAt);
      return a.organizationId === organizationId && t >= from && t <= to;
    });
    return {
      title: 'Alerts raised',
      rows: [
        ...['Critical', 'Major', 'Minor'].map((s) => ({
          label: s,
          value: String(alerts.filter((a) => a.severity === s).length),
        })),
        { label: 'Total', value: String(alerts.length) },
      ],
    };
  }
  throw badInput('Unknown report template');
}

function zoneEnergy(units: Unit[]) {
  const totals = new Map<string, number>();
  for (const u of units) totals.set(u.zone, (totals.get(u.zone) ?? 0) + kwhOf(u));
  const all = [...totals.values()].reduce((a, b) => a + b, 0);
  return [...totals.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([zone, kwh]) => ({ zone, kwh: round1(kwh), sharePct: all ? round1((kwh / all) * 100) : 0 }));
}

const adminOnly =
  (fn: Resolver): Resolver =>
  (args, ctx) => {
    if (ctx.persona !== 'admin') throw forbidden();
    return fn(args, ctx);
  };

const query: Record<string, Resolver> = {
  me: (_, ctx) => ({
    user: userOf(ctx.persona),
    persona: ctx.persona,
    roles: PERSONAS[ctx.persona].roles,
    preferences: state.preferences[ctx.persona],
  }),
  organizations: () => Object.values(state.organizations),
  activeBanners: () => Object.values(state.banners).filter((b) => b.active),
  units: ({ organizationId, search }) => {
    const q = typeof search === 'string' ? search.trim().toLowerCase() : '';
    return orgUnits(organizationId).filter((u) => !q || [u.id, u.name, u.zone, u.model].some((f) => f.toLowerCase().includes(q)));
  },
  unit: ({ id }) => state.units[id] ?? null,
  sharedViews: ({ page }) => Object.values(state.sharedViews).filter((v) => v.page === page),
  groups: ({ organizationId }) =>
    Object.values(state.groups)
      .filter((g) => g.organizationId === organizationId)
      .map(groupView),
  group: ({ id }) => (state.groups[id] ? groupView(state.groups[id]) : null),
  scheduledTasks: ({ organizationId }) =>
    Object.values(state.tasks)
      .filter((t) => t.organizationId === organizationId)
      .sort((a, b) => a.nextRunAt.localeCompare(b.nextRunAt)),
  dayPlans: ({ organizationId }) => Object.values(state.dayPlans).filter((p) => p.organizationId === organizationId),
  dayPlan: ({ id }) => state.dayPlans[id] ?? null,
  alerts: ({ organizationId }) =>
    Object.values(state.alerts)
      .filter((a) => a.organizationId === organizationId)
      .sort(byNewest('raisedAt')),
  reportPreview: ({ template, organizationId, from, to }) => {
    requireOrg(organizationId);
    if (!validDate(from) || !validDate(to)) throw badInput('from and to must be dates');
    return { template, ...reportRows(template, organizationId, Date.parse(from), Date.parse(to)) };
  },
  zoneReportStats: ({ organizationId }) => {
    const units = orgUnits(organizationId);
    const zones = new Set(units.map((u) => u.zone));
    const faulty = new Set(units.filter((u) => u.status === 'Fault').map((u) => u.zone));
    // planted: faultSensorCount is always null, so the page's drift badge renders NaN
    return { zones: zones.size, compliant: zones.size - faulty.size, faultSensorCount: null, driftMinutes: 14 };
  },
  activityHistory: ({ organizationId, entityType }) =>
    Object.values(state.activity)
      .filter((a) => a.organizationId === organizationId && (!entityType || a.entityType === entityType))
      .sort(byNewest('at')),
  commandHistory: ({ organizationId }) =>
    Object.values(state.commands)
      .filter((c) => c.organizationId === organizationId)
      .sort(byNewest('sentAt')),
  adminOrganization: adminOnly(({ id }) => state.organizations[id] ?? null),
  adminAlertRules: adminOnly(({ organizationId }) => Object.values(state.alertRules).filter((r) => r.organizationId === organizationId)),
  adminUsers: adminOnly(({ organizationId }) => Object.values(state.users).filter((u) => u.organizationId === organizationId)),
  systemOrganizations: adminOnly(() => Object.values(state.organizations)),
  systemUsers: adminOnly(() => Object.values(state.users)),
  systemBanners: adminOnly(() => Object.values(state.banners).sort(byNewest('updatedAt'))),
  analyticsSummary: ({ organizationId }) => {
    requireOrg(organizationId);
    const units = orgUnits(organizationId);
    const byZone = zoneEnergy(units);
    return {
      organizationId,
      onlinePct: units.length ? round1((units.filter((u) => u.status === 'Online').length / units.length) * 100) : 0,
      faultCount: units.filter((u) => u.status === 'Fault').length,
      energyKwh: round1(byZone.reduce((a, z) => a + z.kwh, 0)),
      byZone,
    };
  },
};

const UNIT_MODES = ['Auto', 'Comfort', 'Eco', 'Off', 'Manual'];
const GROUP_MODES = ['Auto', 'Manual', 'Off'];

const mutation: Record<string, Resolver> = {
  updateUnitSettings: ({ input }, ctx) => {
    const unit = requireUnit(input.unitId);
    const s: Partial<UnitSettings> = {};
    if (input.airflowLimit != null) {
      // planted: the contract (and the C# validator) say 20 to 200; the server takes up to 299
      if (input.airflowLimit < 20 || input.airflowLimit > 299) throw badInput('airflowLimit is out of range');
      s.airflowLimit = input.airflowLimit;
    }
    if (input.fanSpeed != null) {
      if (input.fanSpeed < 0 || input.fanSpeed > 100) throw badInput('fanSpeed must be between 0 and 100');
      s.fanSpeed = input.fanSpeed;
    }
    if (input.alias != null) s.alias = requireText(input.alias, 'alias', 40);
    if (input.commissionedAt != null) {
      if (!validDate(input.commissionedAt)) throw badInput('commissionedAt must be a date');
      s.commissionedAt = input.commissionedAt;
    }
    if (input.purgeDuration != null) s.purgeDuration = requireText(input.purgeDuration, 'purgeDuration', 20);
    if (input.enabledStages != null) s.enabledStages = input.enabledStages;
    if (input.tags != null) s.tags = input.tags;
    if (input.notes != null) {
      if (input.notes.length > 500) throw badInput('notes is too long');
      s.notes = input.notes;
    }
    if (input.ecoMode != null) s.ecoMode = input.ecoMode;
    Object.assign(unit.settings, s);
    activity(ctx, unit.organizationId, 'Units', unit.id, 'Settings updated');
    return unit;
  },
  createUnit: adminOnly(({ input }, ctx) => {
    requireOrg(input.organizationId);
    const name = requireText(input.name, 'name');
    const template = orgUnits(input.organizationId)[0] ?? Object.values(state.units)[0];
    const unit: Unit = {
      ...structuredClone(template),
      id: nextId('unit'),
      organizationId: input.organizationId,
      name,
      status: 'Offline',
      groupId: null,
      lastSeenAt: nowIso(),
      uptimeSeconds: 0,
      isLiveCommandTarget: false,
      decommissioned: false,
      override: null,
    };
    state.units[unit.id] = unit;
    activity(ctx, unit.organizationId, 'Units', unit.id, 'Unit created');
    return unit;
  }),
  deleteUnit: adminOnly(({ id }, ctx) => {
    const unit = state.units[id];
    if (!unit) return false;
    delete state.units[id];
    for (const g of Object.values(state.groups)) g.unitIds = g.unitIds.filter((u) => u !== id);
    activity(ctx, unit.organizationId, 'Units', id, 'Unit deleted');
    return true;
  }),
  bulkUpdateUnits: ({ ids, mode }, ctx) => {
    if (!UNIT_MODES.includes(mode)) throw badInput('Unknown mode');
    const units = (ids as string[]).map(requireUnit);
    for (const u of units) {
      u.mode = mode;
      activity(ctx, u.organizationId, 'Units', u.id, `Mode set to ${mode}`);
    }
    return units;
  },
  bulkDecommissionUnits: ({ ids }, ctx) => {
    const units = (ids as string[]).map(requireUnit);
    for (const u of units) {
      u.decommissioned = true;
      u.mode = 'Off';
      activity(ctx, u.organizationId, 'Units', u.id, 'Decommissioned');
    }
    return units;
  },
  // planted: no idempotency key, so a double submit books two checks
  createUnitCheck: adminOnly(({ input }, ctx) => {
    const unit = requireUnit(input.unitId);
    const check = {
      id: nextId('check'),
      unitId: unit.id,
      note: String(input.note ?? ''),
      requestedBy: ctx.username,
      createdAt: nowIso(),
    };
    state.unitChecks[check.id] = check;
    activity(ctx, unit.organizationId, 'Units', unit.id, 'Check scheduled');
    return check;
  }),
  deleteUnitCheck: adminOnly(({ id }, ctx) => {
    const check = state.unitChecks[id];
    if (!check) return false;
    delete state.unitChecks[id];
    const unit = state.units[check.unitId];
    if (unit) activity(ctx, unit.organizationId, 'Units', unit.id, 'Check cancelled');
    return true;
  }),
  // planted: accepted now, then the background job fails 200 ms later and logs an ERROR with the trace id
  runUnitDiagnostics: ({ input }, ctx) => {
    const unit = requireUnit(input.unitId);
    const jobId = nextId('diag');
    activity(ctx, unit.organizationId, 'Units', unit.id, `Diagnostics requested (depth ${input.depth})`);
    setTimeout(() => {
      log(DEVICE_SERVICE, `ERROR diagnostic job failed for unit ${unit.id}: SensorBusTimeoutException`, ctx.traceId);
    }, 200);
    return { jobId, accepted: true };
  },
  saveSharedView: ({ input }, ctx) => {
    const view: SharedView = {
      id: nextId('view'),
      page: requireText(input.page, 'page'),
      name: requireText(input.name, 'name', 40),
      columns: input.columns,
      filterModel: input.filterModel,
      owner: ctx.username,
    };
    state.sharedViews[view.id] = view;
    return view;
  },
  renameSharedView: ({ id, name }) => {
    const view = state.sharedViews[id];
    if (!view) throw notFound('View');
    view.name = requireText(name, 'name', 40);
    return view;
  },
  deleteSharedView: ({ id }) => {
    const existed = id in state.sharedViews;
    delete state.sharedViews[id];
    return existed;
  },
  createGroup: ({ input }, ctx) => {
    requireOrg(input.organizationId);
    if (!GROUP_MODES.includes(input.mode)) throw badInput('Unknown mode');
    const unitIds = input.unitIds as string[];
    for (const id of unitIds) {
      if (state.units[id]?.organizationId !== input.organizationId) throw badInput(`Unknown unit ${id}`);
    }
    const group: Group = {
      id: nextId('grp'),
      organizationId: input.organizationId,
      name: requireText(input.name, 'name', 60),
      mode: input.mode,
      unitIds: [...unitIds],
    };
    state.groups[group.id] = group;
    for (const id of unitIds) state.units[id].groupId ??= group.id;
    activity(ctx, group.organizationId, 'Groups', group.id, 'Group created');
    return groupView(group);
  },
  updateGroupMode: ({ id, mode }, ctx) => {
    const group = state.groups[id];
    if (!group) throw notFound('Group');
    if (!GROUP_MODES.includes(mode)) throw badInput('Unknown mode');
    group.mode = mode;
    activity(ctx, group.organizationId, 'Groups', group.id, `Mode set to ${mode}`);
    return groupView(group);
  },
  createScheduledTask: ({ input }, ctx) => {
    requireOrg(input.organizationId);
    if (!validDate(input.nextRunAt)) throw badInput('nextRunAt must be a date');
    if (input.durationMinutes < 1 || input.durationMinutes > 1440) throw badInput('durationMinutes is out of range');
    if ((input.weekdays as number[]).some((d) => d < 0 || d > 6)) throw badInput('weekdays are 0 (Sunday) to 6');
    if (input.dayPlanId && !state.dayPlans[input.dayPlanId]) throw badInput('Unknown day plan');
    const task: ScheduledTask = {
      id: nextId('task'),
      organizationId: input.organizationId,
      name: requireText(input.name, 'name', 60),
      target: input.target,
      targetLabel: targetLabel(input.target, input.organizationId),
      command: requireText(input.command, 'command', 60),
      nextRunAt: new Date(input.nextRunAt).toISOString(),
      durationMinutes: input.durationMinutes,
      recurrence: { weekdays: [...input.weekdays], specialDates: [...input.specialDates] },
      dayPlanId: input.dayPlanId ?? null,
      status: 'Scheduled',
      lastRunAt: null,
    };
    state.tasks[task.id] = task;
    activity(ctx, task.organizationId, 'Tasks', task.id, 'Task created');
    return task;
  },
  createDayPlan: ({ input }, ctx) => {
    requireOrg(input.organizationId);
    const entries = input.entries as DayPlanEntry[];
    if (entries.some((e) => !/^([01]\d|2[0-3]):[0-5]\d$/.test(e.time))) throw badInput('Times are HH:mm');
    const plan = {
      id: nextId('plan'),
      organizationId: input.organizationId,
      name: requireText(input.name, 'name', 60),
      entries: entries.map((e) => ({ time: e.time, command: requireText(e.command, 'command', 60) })),
    };
    state.dayPlans[plan.id] = plan;
    activity(ctx, plan.organizationId, 'Tasks', plan.id, 'Day plan created');
    return plan;
  },
  acknowledgeAlert: ({ id }, ctx) => {
    const alert = state.alerts[id];
    if (!alert) throw notFound('Alert');
    alert.acknowledged = true;
    activity(ctx, alert.organizationId, 'Units', alert.unitId, `Alert ${alert.id} acknowledged`);
    return alert;
  },
  sendCommand: ({ input }, ctx): Command => sendCommand(input as SendCommandInput, ctx),
  updateOrganizationField: adminOnly(({ id, field, value }, ctx) => {
    const org = state.organizations[id];
    if (!org) throw notFound('Organization');
    const v = String(value).trim();
    switch (field as string) {
      case 'name':
      case 'address':
        org[field as 'name' | 'address'] = requireText(v, field, 120);
        break;
      case 'contactEmail':
        if (!/^[^@\s]+@[^@\s]+$/.test(v)) throw badInput('contactEmail must be an email address');
        org.contactEmail = v;
        break;
      case 'alarmDelayMinutes': {
        const n = Number(v);
        if (!Number.isInteger(n) || n < 0 || n > 120) throw badInput('alarmDelayMinutes must be 0 to 120');
        org.alarmDelayMinutes = n;
        break;
      }
      case 'timezone':
        try {
          new Intl.DateTimeFormat('en-US', { timeZone: v });
        } catch {
          throw badInput('Unknown time zone');
        }
        org.timezone = v;
        break;
      default:
        throw badInput(`Unknown field ${field}`);
    }
    activity(ctx, org.id, 'Admin', org.id, `${field} changed`);
    return org;
  }),
  // planted (quirk 3): says saved, stores nothing
  saveAdminAlertRules: adminOnly(({ organizationId, rules }) => {
    requireOrg(organizationId);
    void (rules as AlertRule[]);
    return { ok: true };
  }),
  saveSystemBanner: adminOnly(({ input }, ctx) => {
    const message = requireText(input.message, 'message', 300);
    if (!['info', 'warning', 'error', 'success'].includes(input.severity)) throw badInput('Unknown severity');
    const id: string = input.id ?? nextId('ban');
    if (input.id && !state.banners[id]) throw notFound('Banner');
    const banner: Banner = { id, message, severity: input.severity, active: input.active, updatedAt: nowIso() };
    state.banners[id] = banner;
    activity(ctx, userOf(ctx.persona).organizationId, 'Admin', id, 'Banner saved');
    return banner;
  }),
  updateProfilePreferences: ({ colorScheme }, ctx) => {
    if (!['system', 'light', 'dark'].includes(colorScheme)) throw badInput('colorScheme is system, light or dark');
    state.preferences[ctx.persona] = { colorScheme };
    return state.preferences[ctx.persona];
  },
  // The password check is real, but the new password is not stored: tests always sign in with the fixed ones.
  changePassword: ({ current, next }, ctx) => {
    if (current !== PERSONAS[ctx.persona].password) throw badInput('Current password is incorrect');
    if (typeof next !== 'string' || next.length < 8) throw badInput('New password needs at least 8 characters');
    return { ok: true };
  },
};

/** readonly may not write, except its own preferences and password. */
const READONLY_WRITES = new Set(['updateProfilePreferences', 'changePassword']);
for (const [name, fn] of Object.entries(mutation)) {
  mutation[name] = (args, ctx) => {
    if (ctx.persona !== 'admin' && !READONLY_WRITES.has(name)) throw forbidden();
    return fn(args, ctx);
  };
}

const subscription = {
  unitStatusUpdated: ({ organizationId }: Args) =>
    subscribe<{ unitStatusUpdated: Unit }>(UNIT_STATUS, (p) => p.unitStatusUpdated.organizationId === organizationId),
  commandUpdated: ({ organizationId }: Args) =>
    subscribe<{ commandUpdated: Command }>(COMMAND_UPDATED, (p) => p.commandUpdated.organizationId === organizationId),
};

export const roots = { query, mutation, subscription };

export function logOperation(name: string | null | undefined, ctx: Ctx): void {
  log(GATEWAY, `INFO graphql ${name || 'anonymous'} persona=${ctx.persona}`, ctx.traceId);
}

/** One HTTP GraphQL call. FORBIDDEN answers 403 (as the old twin did, so a refused mutation carries its status). */
export async function runHttp(body: unknown, ctx: Ctx): Promise<{ status: number; payload: ExecutionResult }> {
  const { query: text, variables, operationName } = (body ?? {}) as Args;
  const fail = (status: number, message: string) => ({ status, payload: { errors: [new GraphQLError(message)] } });
  if (typeof text !== 'string') {
    logOperation(operationName, ctx);
    return fail(400, 'query is required');
  }
  let document: DocumentNode;
  try {
    document = parse(text);
  } catch (err) {
    logOperation(operationName, ctx);
    return { status: 400, payload: { errors: [err as GraphQLError] } };
  }
  const op = getOperationAST(document, operationName);
  logOperation(operationName ?? op?.name?.value, ctx);
  const errors = validate(schema, document);
  if (errors.length) return { status: 400, payload: { errors } };
  if (!op) return fail(400, 'operation not found');
  if (op.operation === 'subscription') return fail(400, 'subscriptions run over WebSocket');
  const payload = await execute({
    schema,
    document,
    rootValue: roots[op.operation],
    contextValue: ctx,
    variableValues: variables ?? undefined,
    operationName: operationName ?? undefined,
  });
  const status = payload.errors?.some((e) => e.extensions?.code === 'FORBIDDEN') ? 403 : 200;
  return { status, payload };
}
