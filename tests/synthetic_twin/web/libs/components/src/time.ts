import dayjs from 'dayjs';
import timezone from 'dayjs/plugin/timezone';
import utc from 'dayjs/plugin/utc';

dayjs.extend(utc);
dayjs.extend(timezone);

/** dayjs with the `utc` and `timezone` plugins loaded: the only date library the apps use. */
export { dayjs };

/** An `hh:mm:ss` duration (hours may run past 99). */
export const DURATION_PATTERN = /^\d{2,}:[0-5]\d:[0-5]\d$/;

/** Formats an ISO-8601 instant in an IANA time zone (never the browser's); '' for a missing or invalid value. */
export function formatInZone(iso: string | null | undefined, tz: string, fmt = 'YYYY-MM-DD HH:mm'): string {
  if (!iso) return '';
  const d = dayjs.utc(iso);
  return d.isValid() ? d.tz(tz).format(fmt) : '';
}

/** Seconds as `hh:mm:ss`; negative or non-finite input reads `00:00:00`. */
export function formatDuration(totalSeconds: number): string {
  const s = Number.isFinite(totalSeconds) && totalSeconds > 0 ? Math.floor(totalSeconds) : 0;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(Math.floor(s / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
}

/** Seconds in an `hh:mm:ss` duration, or null when the text is not one. */
export function parseDuration(text: string): number | null {
  if (!DURATION_PATTERN.test(text)) return null;
  const [h, m, s] = text.split(':').map(Number);
  return h * 3600 + m * 60 + s;
}

const ISO_DURATION = /^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$/;

/** An ISO-8601 duration (`PT15M`) or an `hh:mm:ss` text as `hh:mm:ss`; '' when it is neither. */
export function isoDurationToClock(value: string): string {
  if (DURATION_PATTERN.test(value)) return value;
  const m = ISO_DURATION.exec(value);
  if (!m || value === 'PT') return '';
  return formatDuration(Number(m[1] ?? 0) * 3600 + Number(m[2] ?? 0) * 60 + Number(m[3] ?? 0));
}

/** An `hh:mm:ss` duration as ISO-8601 (`00:15:00` → `PT15M`, zero → `PT0S`); null when malformed. */
export function clockToIsoDuration(clock: string): string | null {
  const total = parseDuration(clock);
  if (total === null) return null;
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const parts = `${h ? `${h}H` : ''}${m ? `${m}M` : ''}${s ? `${s}S` : ''}`;
  return `PT${parts || '0S'}`;
}
