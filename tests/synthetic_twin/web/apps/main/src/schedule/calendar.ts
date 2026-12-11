import { dayjs } from '@atlas/components';
import type { ScheduledTask } from '../graphql/types';

/** The calendar's views. */
export type CalendarMode = 'day' | 'week' | 'month';
export const CALENDAR_MODES: { id: CalendarMode; label: string }[] = [
  { id: 'day', label: 'Day' },
  { id: 'week', label: 'Week' },
  { id: 'month', label: 'Month' },
];

/** Weekday numbers as the server uses them: 0 = Sunday … 6 = Saturday. */
export const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

/** The commands a task or a day-plan entry can run. */
export const TASK_COMMANDS = ['Set mode Comfort', 'Set mode Eco', 'Set mode Off', 'Purge', 'Restart', 'Set setpoint'];

// Calendar dates are plain `YYYY-MM-DD` strings; their arithmetic runs in UTC so DST never shifts a day.
const day = (date: string) => dayjs.utc(date);

/** Today's date in the org's zone. */
export function todayIn(tz: string): string {
  return dayjs().tz(tz).format('YYYY-MM-DD');
}

/** `date` moved by `n` days, weeks or months. */
export function shiftDate(date: string, n: number, unit: 'day' | 'week' | 'month'): string {
  return day(date).add(n, unit).format('YYYY-MM-DD');
}

/** The weekday number (0 = Sunday) of a calendar date. */
export function weekdayOf(date: string): number {
  return day(date).day();
}

/** Every date the view shows: one day, a Sunday-to-Saturday week, or the whole weeks around a month. */
export function visibleDates(anchor: string, mode: CalendarMode): string[] {
  const a = day(anchor);
  let start = a;
  let end = a;
  if (mode === 'week') {
    start = a.subtract(a.day(), 'day');
    end = start.add(6, 'day');
  } else if (mode === 'month') {
    const first = a.startOf('month');
    const last = a.endOf('month').startOf('day');
    start = first.subtract(first.day(), 'day');
    end = last.add(6 - last.day(), 'day');
  }
  const out: string[] = [];
  for (let d = start; !d.isAfter(end, 'day'); d = d.add(1, 'day')) out.push(d.format('YYYY-MM-DD'));
  return out;
}

/** The navigator's heading for a view. */
export function rangeLabel(anchor: string, mode: CalendarMode): string {
  if (mode === 'day') return day(anchor).format('dddd D MMMM YYYY');
  if (mode === 'month') return day(anchor).format('MMMM YYYY');
  const dates = visibleDates(anchor, 'week');
  const first = day(dates[0]);
  const last = day(dates[6]);
  return `${first.format(first.year() === last.year() ? 'D MMM' : 'D MMM YYYY')} to ${last.format('D MMM YYYY')}`;
}

/** A calendar date and time-of-day in the org's zone as an ISO instant. */
export function zonedIso(date: string, time: string, tz: string): string {
  return dayjs.tz(`${date} ${time}`, tz).toISOString();
}

/** One run of a task on the calendar. */
export interface Occurrence {
  key: string;
  task: ScheduledTask;
  date: string;
  startIso: string;
  /** The task's own next run (the other occurrences repeat it). */
  first: boolean;
}

/**
 * The runs of the tasks on `dates`: the next run itself, then the same time of day on each later date that is one
 * of the task's weekdays or special dates. Everything is read in the org's zone `tz`.
 */
export function occurrencesOn(tasks: ScheduledTask[], dates: string[], tz: string): Occurrence[] {
  const out: Occurrence[] = [];
  for (const task of tasks) {
    const base = dayjs.utc(task.nextRunAt).tz(tz);
    if (!base.isValid()) continue;
    const baseDate = base.format('YYYY-MM-DD');
    const time = base.format('HH:mm');
    for (const date of dates) {
      const first = date === baseDate;
      const repeats =
        date > baseDate && (task.recurrence.weekdays.includes(weekdayOf(date)) || task.recurrence.specialDates.includes(date));
      if (!first && !repeats) continue;
      out.push({ key: `${task.id}@${date}`, task, date, first, startIso: first ? base.toISOString() : zonedIso(date, time, tz) });
    }
  }
  return out.sort((a, b) => a.startIso.localeCompare(b.startIso) || a.task.name.localeCompare(b.task.name));
}

/** "Mon, Wed, Fri", or "Does not repeat". */
export function describeWeekdays(weekdays: number[]): string {
  if (weekdays.length === 0) return 'Does not repeat';
  if (weekdays.length === 7) return 'Every day';
  return [...weekdays]
    .sort((a, b) => a - b)
    .map((d) => WEEKDAYS[d])
    .join(', ');
}
