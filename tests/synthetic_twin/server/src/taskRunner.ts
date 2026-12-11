/** The scheduler: every second, due tasks go Running, then a second later Done, or Failed when they touch the fault
 * unit. A failure is silent in the UI (nothing is pushed): it shows only in activity and the device-service log. */
import {
  addActivity, DEVICE_SERVICE, FAULT_UNIT_ID, iso, log, state, unitsOfTarget, type ScheduledTask,
} from './state';

const DAY = 86_400_000;
const WEEKDAY = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const formatters = new Map<string, Intl.DateTimeFormat>();

/** 0 = Sunday … 6 = Saturday, in the org's time zone (the same numbering as dayjs `day()`). */
function weekdayIn(ms: number, timeZone: string): number {
  let f = formatters.get(timeZone);
  if (!f) {
    f = new Intl.DateTimeFormat('en-US', { timeZone, weekday: 'short' });
    formatters.set(timeZone, f);
  }
  return WEEKDAY.indexOf(f.format(ms));
}

function nextOccurrence(task: ScheduledTask, from: number, now: number): number {
  const tz = state.organizations[task.organizationId]?.timezone ?? 'UTC';
  let t = from;
  for (let i = 0; i < 400; i += 1) {
    t += DAY;
    if (t > now && task.recurrence.weekdays.includes(weekdayIn(t, tz))) return t;
  }
  return now + DAY;
}

function runDue(): void {
  const now = Date.now();
  for (const task of Object.values(state.tasks)) {
    const recurring = task.recurrence.weekdays.length > 0;
    if (task.status === 'Running' || (task.status !== 'Scheduled' && !recurring)) continue;
    const due = Date.parse(task.nextRunAt);
    if (!(due <= now)) continue;
    task.status = 'Running';
    task.lastRunAt = iso(now);
    log(DEVICE_SERVICE, `INFO scheduled task ${task.id} started`);
    setTimeout(() => finish(task.id, due), 1000);
  }
}

function finish(id: string, due: number): void {
  const task = state.tasks[id];
  if (!task || task.status !== 'Running') return;
  const failed = unitsOfTarget(task.target, task.organizationId).some((u) => u.id === FAULT_UNIT_ID);
  task.status = failed ? 'Failed' : 'Done';
  addActivity({
    organizationId: task.organizationId,
    entityType: 'Tasks',
    entityId: task.id,
    action: `${task.command} on ${task.targetLabel}`,
    outcome: task.status,
    actor: 'scheduler',
    source: 'Scheduler',
  });
  log(
    DEVICE_SERVICE,
    failed
      ? `ERROR scheduled task ${task.id} failed on ${FAULT_UNIT_ID}: DeviceUnreachableException`
      : `INFO scheduled task ${task.id} done`,
  );
  if (task.recurrence.weekdays.length > 0) task.nextRunAt = iso(nextOccurrence(task, due, Date.now()));
}

export function startTaskRunner(): NodeJS.Timeout {
  return setInterval(runDue, 1000);
}
