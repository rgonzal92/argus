import type { DayPlanEntry } from '../graphql/types';

/** One block of a day plan's timeline: a command holds from its time until the next entry. */
export interface TimelineSlot {
  key: string;
  from: string;
  until: string;
  /** True when the slot runs past midnight into the next day's first entry. */
  wraps: boolean;
  command: string;
  minutes: number;
}

const minutesOf = (time: string) => Number(time.slice(0, 2)) * 60 + Number(time.slice(3, 5));

/** "2 h 30 min", "45 min". */
export function describeMinutes(total: number): string {
  const h = Math.floor(total / 60);
  const m = total % 60;
  return h ? `${h} h${m ? ` ${m} min` : ''}` : `${m} min`;
}

/** The plan's entries as a day timeline, sorted by time; the last entry holds until the first one the next day. */
export function timelineOf(entries: DayPlanEntry[]): TimelineSlot[] {
  const sorted = [...entries].sort((a, b) => a.time.localeCompare(b.time));
  return sorted.map((e, i) => {
    const next = sorted[(i + 1) % sorted.length];
    const wraps = i === sorted.length - 1;
    let minutes = minutesOf(next.time) - minutesOf(e.time);
    if (wraps) minutes += 24 * 60;
    return { key: `${i}-${e.time}`, from: e.time, until: next.time, wraps, command: e.command, minutes: minutes || 24 * 60 };
  });
}

