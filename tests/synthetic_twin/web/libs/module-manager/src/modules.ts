import type { ModuleId } from '@atlas/module-messaging';

/** The key of a module's origin in `window.__ATLAS__.origins`. */
export type OriginKey = 'main' | 'config_tool' | 'analytics';

export interface ModuleDefinition {
  id: ModuleId;
  label: string;
  originKey: OriginKey;
  /** Where the top nav sends you when the module has not been visited yet. */
  homePath: string;
  /** `Component-part` stem of the module's test ids: `TopNav-<stem>-menuItem`, `ModuleFrame-<stem>-iframe`. */
  testIdStem: string;
}

/** In top-nav order. Every shell path belongs to exactly one module (see `moduleForPath`). */
export const MODULES: readonly ModuleDefinition[] = [
  { id: 'main', label: 'Main', originKey: 'main', homePath: '/devices/units', testIdStem: 'main' },
  { id: 'config-tool', label: 'Config Tool', originKey: 'config_tool', homePath: '/config-tool/presets', testIdStem: 'configTool' },
  { id: 'analytics', label: 'Analytics', originKey: 'analytics', homePath: '/analytics/overview', testIdStem: 'analytics' },
];

export function moduleDefinition(id: ModuleId): ModuleDefinition {
  return MODULES.find((m) => m.id === id)!;
}

/** `/config-tool/*` → config-tool, `/analytics/*` → analytics, everything else → main. */
export function moduleForPath(pathname: string): ModuleId {
  if (pathname === '/config-tool' || pathname.startsWith('/config-tool/')) return 'config-tool';
  if (pathname === '/analytics' || pathname.startsWith('/analytics/')) return 'analytics';
  return 'main';
}

/** The module's origin on this run (ports differ per run, so never hard-coded). */
export function moduleOrigin(id: ModuleId): string {
  return window.__ATLAS__.origins[moduleDefinition(id).originKey];
}

/** Which module a postMessage came from, judged by its origin; undefined for anything else. */
export function moduleForOrigin(origin: string): ModuleId | undefined {
  return MODULES.find((m) => window.__ATLAS__.origins[m.originKey] === origin)?.id;
}
