import type { ModuleId } from '@atlas/module-messaging';

/** A side-nav entry: a link (`route`) or a heading over `children`. */
export interface NavItem {
  label: string;
  route?: string;
  children?: NavItem[];
  adminOnly?: boolean;
}

const TREES: Record<ModuleId, NavItem[]> = {
  main: [
    { label: 'Map', route: '/map' },
    { label: 'Units', route: '/devices/units' },
    { label: 'Groups', route: '/devices/groups' },
    { label: 'Tasks', route: '/schedule/tasks' },
    { label: 'Day plans', route: '/schedule/day-plans' },
    { label: 'Alerts', route: '/alerts' },
    { label: 'Reports', route: '/reports' },
    { label: 'Zone reports', route: '/zone-reports' },
    { label: 'Activity', route: '/activity' },
    {
      label: 'Admin',
      adminOnly: true,
      children: [
        { label: 'Organization', route: '/admin/organization' },
        { label: 'Alerts', route: '/admin/alerts' },
        { label: 'Devices', route: '/admin/devices' },
        { label: 'Users', route: '/admin/users' },
      ],
    },
    {
      label: 'System',
      adminOnly: true,
      children: [
        { label: 'Organizations', route: '/system/organizations' },
        { label: 'Banners', route: '/system/banners' },
        { label: 'Users', route: '/system/users' },
      ],
    },
    { label: 'Profile', route: '/profile' },
  ],
  'config-tool': [
    { label: 'Presets', route: '/config-tool/presets' },
    { label: 'Transfer', route: '/config-tool/transfer' },
  ],
  analytics: [
    { label: 'Overview', route: '/analytics/overview' },
    { label: 'Energy', route: '/analytics/energy' },
  ],
};

/** The side-nav tree of one module. Admin-only entries are dropped for everyone else (direct hits still route to the
 * module, which answers "Not found"). */
export function sideNavFor(moduleId: ModuleId, options: { isAdmin: boolean }): NavItem[] {
  return TREES[moduleId].filter((item) => options.isAdmin || !item.adminOnly);
}
