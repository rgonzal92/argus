import { formatInZone } from '@atlas/components';
import { sessionStore } from './stores/SessionStore';

/** An ISO instant in the active org's time zone (`YYYY-MM-DD HH:mm` unless `fmt`); '' when missing. */
export function formatInOrg(iso: string | null | undefined, fmt?: string): string {
  return formatInZone(iso, sessionStore.timezone, fmt);
}
