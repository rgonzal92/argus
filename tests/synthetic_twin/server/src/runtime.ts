import type { Role } from './state';

/** How this process runs: set once at start, read by every handler. */
export const runtime = {
  ephemeral: false,
  devMode: false,
  origins: {} as Record<Role, string>,
};
