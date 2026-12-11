/** The fixed seed (README "Seed data"). Deterministic: ids, names and numbers derive from indexes, and every time is
 * a fixed offset from `day0` (midnight UTC of the start day). No randomness. */
import type {
  ActivityEntry,
  Alert,
  AlertRule,
  Banner,
  Collections,
  Command,
  ConfigPreset,
  ConfigTransfer,
  DayPlan,
  Group,
  Organization,
  ScheduledTask,
  SharedView,
  Unit,
  UnitCheck,
  UnitStatus,
  User,
} from './state';
import { FAULT_UNIT_ID, LIVE_UNIT_ID } from './ids';

const MIN = 60_000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;
const pad2 = (n: number): string => String(n).padStart(2, '0');
const byId = <T extends { id: string }>(rows: T[]): Record<string, T> => Object.fromEntries(rows.map((r) => [r.id, r]));
const round1 = (n: number): number => Math.round(n * 10) / 10;

export const ORGS: Organization[] = [
  {
    id: 'org-central',
    name: 'Midwest Towers',
    timezone: 'America/Chicago',
    shortZone: 'CT',
    address: '200 Prairie Avenue, Lakeview',
    contactEmail: 'facilities@midwest-towers.example.test',
    alarmDelayMinutes: 5,
  },
  {
    id: 'org-utc',
    name: 'Meridian Campus',
    timezone: 'UTC',
    shortZone: 'UTC',
    address: '1 Meridian Way, Greenfield',
    contactEmail: 'operations@meridian-campus.example.test',
    alarmDelayMinutes: 10,
  },
  {
    id: 'org-coastal',
    name: 'Harbor Plaza',
    timezone: 'America/New_York',
    shortZone: 'ET',
    address: '45 Wharf Street, Bayside',
    contactEmail: 'building@harbor-plaza.example.test',
    alarmDelayMinutes: 15,
  },
];

/** The campus each org's units sit around (invented points). */
const CAMPUS: Record<string, [number, number]> = {
  'org-central': [41.87, -87.66],
  'org-utc': [51.75, -1.26],
  'org-coastal': [42.35, -71.05],
};

export const unitIdOf = (i: number): string => (i === 1 ? LIVE_UNIT_ID : i === 7 ? FAULT_UNIT_ID : `unit-${pad2(i)}`);
const orgOfUnit = (i: number): string => (i <= 16 ? 'org-central' : i <= 28 ? 'org-utc' : 'org-coastal');

const KINDS = ['AHU', 'Rooftop Unit', 'Fan Coil', 'Heat Pump', 'Chiller'];
const WINGS = ['North', 'East', 'South', 'West'];
const MODELS = ['Airframe 200', 'Airframe 300', 'Ridgeline 40', 'Coilbank 12', 'Thermal Core 8'];
const FIRMWARE = ['4.2.1', '4.3.0', '5.0.2'];
const MODES = ['Auto', 'Comfort', 'Eco', 'Auto', 'Off'];
const OFFLINE = new Set([12, 19, 33, 38]);
const TAGS = ['critical', 'tenant space', 'lobby', 'server room', 'retail'];

/** Group membership: grp-01 is the test bench (the live unit only); the rest split each org's units. */
const GROUPS: Array<Omit<Group, 'unitIds'> & { members: number[] }> = [
  { id: 'grp-01', organizationId: 'org-central', name: 'Test bench', mode: 'Manual', members: [1] },
  { id: 'grp-02', organizationId: 'org-central', name: 'Tower floors', mode: 'Auto', members: [2, 3, 4, 5, 6, 7, 8, 9, 10] },
  { id: 'grp-03', organizationId: 'org-utc', name: 'Lab wing', mode: 'Auto', members: [17, 18, 19, 20, 21, 22] },
  { id: 'grp-04', organizationId: 'org-utc', name: 'Lecture halls', mode: 'Off', members: [23, 24, 25, 26] },
  { id: 'grp-05', organizationId: 'org-coastal', name: 'Retail level', mode: 'Auto', members: [29, 30, 31, 32, 33, 34] },
  { id: 'grp-06', organizationId: 'org-coastal', name: 'Office floors', mode: 'Manual', members: [35, 36, 37, 38, 39] },
];

function makeUnit(i: number, day0: number, groupOf: Map<number, string>): Unit {
  const organizationId = orgOfUnit(i);
  const [lat0, lng0] = CAMPUS[organizationId];
  const wing = WINGS[i % 4];
  const status: UnitStatus = i === 7 ? 'Fault' : OFFLINE.has(i) ? 'Offline' : 'Online';
  const name = i === 1 ? 'Test Bench AHU' : `${KINDS[i % 5]} ${wing} ${Math.ceil(i / 4)}`;
  return {
    id: unitIdOf(i),
    organizationId,
    name,
    status,
    model: MODELS[i % MODELS.length],
    firmware: FIRMWARE[i % FIRMWARE.length],
    zone: `Floor ${1 + (i % 6)} ${wing}`,
    groupId: groupOf.get(i) ?? null,
    lat: round1(lat0 * 1000 + (((i * 37) % 100) - 50) / 10) / 1000,
    lng: round1(lng0 * 1000 + (((i * 53) % 100) - 50) / 10) / 1000,
    lastSeenAt: new Date(day0 - (status === 'Online' ? i * 3 * MIN : i * HOUR)).toISOString(),
    uptimeSeconds: status === 'Online' ? 3600 * (20 + ((i * 29) % 700)) : 0,
    supplyTempC: round1(14 + ((i * 7) % 40) / 10),
    setpointC: 20 + (i % 5) * 0.5,
    hasHeating: i % 3 !== 0,
    hasCooling: true,
    hasHumidity: i % 4 === 0,
    isLiveCommandTarget: i === 1,
    mode: i === 1 ? 'Auto' : MODES[i % MODES.length],
    decommissioned: false,
    override: null,
    settings: {
      airflowLimit: 120 + (i % 5) * 10,
      alias: `Bay ${i}`,
      commissionedAt: new Date(day0 - (400 + i * 9) * DAY).toISOString(),
      purgeDuration: `PT${10 + (i % 4) * 5}M`,
      fanSpeed: 40 + (i % 6) * 10,
      enabledStages: i % 2 === 0 ? ['Stage 1', 'Stage 2'] : ['Stage 1'],
      tags: [TAGS[i % TAGS.length]],
      notes: '',
      ecoMode: i % 2 === 0,
    },
  };
}

const USERS: Array<[string, string, string, string]> = [
  ['admin', 'Avery Lindqvist', 'admin', 'org-central'],
  ['readonly', 'Robin Okafor', 'readonly', 'org-central'],
  ['mhale', 'Morgan Hale', 'operator', 'org-central'],
  ['jtorres', 'Jules Terrano', 'operator', 'org-utc'],
  ['pkim', 'Parker Imrie', 'viewer', 'org-utc'],
  ['sbrandt', 'Sasha Brandvik', 'operator', 'org-coastal'],
  ['tnguyen', 'Taylor Wrenfield', 'viewer', 'org-coastal'],
  ['cbell', 'Casey Bellamont', 'viewer', 'org-central'],
];

const ALERT_MESSAGES = [
  'Supply temperature above limit',
  'Filter pressure drop high',
  'Fan motor current high',
  'Lost contact with unit',
  'Humidity sensor out of range',
];
const SEVERITIES = ['Critical', 'Major', 'Minor'];
const COMMANDS = ['Set mode', 'Purge', 'Restart', 'Set setpoint'];

export function seed(day0: number): Collections {
  const groupOf = new Map<number, string>();
  for (const g of GROUPS) for (const m of g.members) groupOf.set(m, g.id);
  const units = Array.from({ length: 40 }, (_, k) => makeUnit(k + 1, day0, groupOf));
  const unitsOf = (org: string): Unit[] => units.filter((u) => u.organizationId === org);

  const groups: Group[] = GROUPS.map(({ members, ...g }) => ({ ...g, unitIds: members.map(unitIdOf) }));

  const users: User[] = USERS.map(([username, displayName, role, organizationId], k) => ({
    id: `usr-${pad2(k + 1)}`,
    username,
    displayName,
    email: `${username}@example.test`,
    role,
    organizationId,
    active: k !== 7,
    lastLoginAt: new Date(day0 - (k + 1) * 5 * HOUR).toISOString(),
  }));

  const dayPlans: DayPlan[] = Array.from({ length: 8 }, (_, k) => {
    const organizationId = ORGS[k % 3].id;
    return {
      id: `plan-${pad2(k + 1)}`,
      organizationId,
      name: ['Weekday comfort', 'Weekend setback', 'Holiday hold', 'Night purge'][k % 4] + ` ${Math.floor(k / 4) + 1}`,
      entries: [
        { time: '06:00', command: 'Set mode Comfort' },
        { time: `${pad2(11 + (k % 3))}:30`, command: 'Purge' },
        { time: '19:00', command: 'Set mode Eco' },
      ],
    };
  });

  // Every seeded run is at least two days ahead, so none fires during a test unless the test makes one.
  const targetsOf: Record<string, Array<[string, string]>> = {
    'org-central': [
      ['all', 'All units'],
      ['group:grp-02', 'Tower floors'],
      ['unit:unit-03', ''],
      ['group:grp-01', 'Test bench'],
    ],
    'org-utc': [
      ['all', 'All units'],
      ['group:grp-03', 'Lab wing'],
      ['unit:unit-20', ''],
      ['group:grp-04', 'Lecture halls'],
    ],
    'org-coastal': [
      ['all', 'All units'],
      ['group:grp-05', 'Retail level'],
      ['unit:unit-31', ''],
      ['group:grp-06', 'Office floors'],
    ],
  };
  const tasks: ScheduledTask[] = Array.from({ length: 12 }, (_, k) => {
    const org = ORGS[k % 3].id;
    const [target, label] = targetsOf[org][Math.floor(k / 3)];
    const unit = target.startsWith('unit:') ? units.find((u) => u.id === target.slice(5)) : undefined;
    const plans = dayPlans.filter((p) => p.organizationId === org);
    return {
      id: `task-${pad2(k + 1)}`,
      organizationId: org,
      name: ['Morning warm-up', 'Filter purge', 'Weekly restart', 'Evening setback'][Math.floor(k / 3)],
      target,
      targetLabel: unit ? unit.name : label,
      command: COMMANDS[k % COMMANDS.length],
      nextRunAt: new Date(day0 + (2 + (k % 5)) * DAY + (6 + (k % 12)) * HOUR).toISOString(),
      durationMinutes: [30, 60, 90][k % 3],
      recurrence: { weekdays: k % 2 === 0 ? [1, 2, 3, 4, 5] : [], specialDates: [] },
      dayPlanId: k % 4 === 0 ? (plans[0]?.id ?? null) : null,
      status: 'Scheduled',
      lastRunAt: k % 2 === 0 ? new Date(day0 - DAY + (6 + (k % 12)) * HOUR).toISOString() : null,
    };
  });

  const alerts: Alert[] = Array.from({ length: 30 }, (_, k) => {
    const i = k + 1;
    const org = ORGS[k % 3].id;
    const pool = unitsOf(org);
    const unit = i === 7 ? units[6] : pool[(i * 5) % pool.length];
    const raised = day0 - i * 97 * MIN;
    const cleared = i % 3 === 0 && i !== 7;
    return {
      id: `alert-${pad2(i)}`,
      organizationId: unit.organizationId,
      unitId: unit.id,
      severity: i === 7 ? 'Critical' : SEVERITIES[i % 3],
      message: i === 7 ? 'Lost contact with unit' : ALERT_MESSAGES[i % ALERT_MESSAGES.length],
      raisedAt: new Date(raised).toISOString(),
      clearedAt: cleared ? new Date(raised + 40 * MIN).toISOString() : null,
      kind: i % 2 === 0 ? 'Manual' : 'Automated',
      state: cleared ? 'Cleared' : 'Active',
      acknowledged: cleared || i % 4 === 0,
    };
  });

  const activity: ActivityEntry[] = [];
  const seedRow = (r: Omit<ActivityEntry, 'id'>): void => {
    activity.push({ id: `act-${pad2(activity.length + 1)}`, ...r });
  };
  for (const [n, org] of ORGS.entries()) {
    const pool = unitsOf(org.id);
    const actor = users.find((u) => u.organizationId === org.id)?.username ?? 'admin';
    const base = day0 - (n + 1) * 3 * HOUR;
    seedRow({
      organizationId: org.id,
      entityType: 'Units',
      entityId: pool[2].id,
      action: 'Settings updated',
      outcome: 'Done',
      actor,
      source: 'UI',
      at: new Date(base).toISOString(),
    });
    seedRow({
      organizationId: org.id,
      entityType: 'Groups',
      entityId: groups.find((g) => g.organizationId === org.id)!.id,
      action: 'Mode set to Auto',
      outcome: 'Done',
      actor,
      source: 'UI',
      at: new Date(base - 2 * HOUR).toISOString(),
    });
    seedRow({
      organizationId: org.id,
      entityType: 'Tasks',
      entityId: tasks.find((t) => t.organizationId === org.id)!.id,
      action: 'Task ran',
      outcome: 'Done',
      actor: 'scheduler',
      source: 'Scheduler',
      at: new Date(base - 5 * HOUR).toISOString(),
    });
    seedRow({
      organizationId: org.id,
      entityType: 'Admin',
      entityId: org.id,
      action: 'Contact email changed',
      outcome: 'Done',
      actor: 'admin',
      source: 'UI',
      at: new Date(base - DAY).toISOString(),
    });
  }
  seedRow({
    organizationId: 'org-central',
    entityType: 'Commands',
    entityId: 'cmd-01',
    action: `Restart on ${LIVE_UNIT_ID}`,
    outcome: 'Done',
    actor: 'admin',
    source: 'UI',
    at: new Date(day0 - 26 * HOUR).toISOString(),
  });
  seedRow({
    organizationId: 'org-central',
    entityType: 'Commands',
    entityId: 'cmd-02',
    action: `Firmware update on ${LIVE_UNIT_ID}`,
    outcome: 'Failed',
    actor: 'admin',
    source: 'UI',
    at: new Date(day0 - 25 * HOUR).toISOString(),
  });
  seedRow({
    organizationId: 'org-central',
    entityType: 'Commands',
    entityId: 'cmd-03',
    action: `Set mode Eco on ${LIVE_UNIT_ID}`,
    outcome: 'Done',
    actor: 'mhale',
    source: 'UI',
    at: new Date(day0 - 7 * HOUR).toISOString(),
  });

  const commands: Command[] = [
    ['cmd-01', 'Restart', null, 'Done', 26],
    ['cmd-02', 'Firmware update', null, 'Failed', 25],
    ['cmd-03', 'Set mode', 'Eco', 'Done', 7],
  ].map(([id, command, value, status, hoursAgo]) => ({
    id: id as string,
    organizationId: 'org-central',
    entityType: 'Unit',
    targetId: LIVE_UNIT_ID,
    command: command as string,
    value: value as string | null,
    status: status as Command['status'],
    sentAt: new Date(day0 - (hoursAgo as number) * HOUR).toISOString(),
    updatedAt: new Date(day0 - (hoursAgo as number) * HOUR + 5000).toISOString(),
    sentBy: 'admin',
  }));

  const banners: Banner[] = [
    {
      id: 'ban-01',
      message: 'Planned maintenance on Saturday from 02:00 to 04:00 UTC. Live commands pause during the window.',
      severity: 'info',
      active: true,
      updatedAt: new Date(day0 - 2 * DAY).toISOString(),
    },
    {
      id: 'ban-02',
      message: 'Firmware 5.0.2 is rolling out to rooftop units.',
      severity: 'warning',
      active: false,
      updatedAt: new Date(day0 - 9 * DAY).toISOString(),
    },
  ];

  const alertRules: AlertRule[] = ORGS.flatMap((org, n) =>
    [
      { name: 'High supply temperature', threshold: 28 },
      { name: 'Low supply temperature', threshold: 10 },
      { name: 'Unit offline', threshold: 15 },
    ].map((r, k) => ({
      id: `rule-${pad2(n * 3 + k + 1)}`,
      organizationId: org.id,
      name: r.name,
      threshold: r.threshold,
      enabled: k !== 1,
      notify: org.contactEmail,
    })),
  );

  const DEFAULT_COLUMNS: Record<string, string[]> = {
    units: ['name', 'status', 'model', 'zone', 'firmware', 'lastSeenAt'],
    groups: ['name', 'mode', 'unitCount'],
    alerts: ['severity', 'message', 'unitId', 'raisedAt', 'state'],
    activity: ['at', 'entityType', 'action', 'outcome', 'actor', 'source'],
    presets: ['name', 'model', 'airflowLimit', 'updatedAt'],
  };
  const sharedViews: SharedView[] = Object.entries(DEFAULT_COLUMNS).map(([page, columns], k) => ({
    id: `view-${pad2(k + 1)}`,
    page,
    name: 'Default',
    columns,
    filterModel: '{}',
    owner: 'admin',
  }));

  const configPresets: ConfigPreset[] = Array.from({ length: 6 }, (_, k) => ({
    id: `preset-${pad2(k + 1)}`,
    name: ['Office comfort', 'Retail daytime', 'Lab strict', 'Night setback', 'Server room cooling', 'Lobby mild'][k],
    model: MODELS[k % MODELS.length],
    description: [
      'Balanced airflow for open offices',
      'Higher airflow during trading hours',
      'Tight limits for lab spaces',
      'Low fan speed overnight',
      'Maximum cooling, eco off',
      'Gentle airflow for entrances',
    ][k],
    airflowLimit: [140, 160, 120, 80, 200, 110][k],
    fanSpeed: [50, 70, 60, 30, 90, 40][k],
    ecoMode: [true, false, false, true, false, true][k],
    updatedAt: new Date(day0 - (k + 2) * DAY).toISOString(),
  }));

  const configTransfers: ConfigTransfer[] = [
    ['ct-01', 'Copy office comfort to tower floors', 'preset-01', 'unit-02', ['unit-03', 'unit-04'], 'Done', 'org-central'],
    ['ct-02', 'Lab strict rollout', 'preset-03', 'unit-17', ['unit-18', 'unit-20'], 'Done', 'org-utc'],
    ['ct-03', 'Retail daytime trial', 'preset-02', 'unit-29', ['unit-30'], 'Pending', 'org-coastal'],
  ].map(([id, name, presetId, sourceUnitId, targetUnitIds, status, organizationId], k) => ({
    id: id as string,
    organizationId: organizationId as string,
    name: name as string,
    presetId: presetId as string,
    sourceUnitId: sourceUnitId as string,
    targetUnitIds: targetUnitIds as string[],
    status: status as string,
    createdAt: new Date(day0 - (k + 1) * 30 * HOUR).toISOString(),
    createdBy: 'admin',
  }));

  const unitChecks: UnitCheck[] = [];

  return {
    organizations: byId(ORGS.map((o) => ({ ...o }))),
    users: byId(users),
    units: byId(units),
    unitChecks: byId(unitChecks),
    groups: byId(groups),
    tasks: byId(tasks),
    dayPlans: byId(dayPlans),
    alerts: byId(alerts),
    activity: byId(activity),
    commands: byId(commands),
    banners: byId(banners),
    alertRules: byId(alertRules),
    sharedViews: byId(sharedViews),
    configTransfers: byId(configTransfers),
    configPresets: byId(configPresets),
    preferences: { admin: { colorScheme: 'system' }, readonly: { colorScheme: 'system' } },
  };
}
