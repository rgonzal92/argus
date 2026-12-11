import type { Permission } from '@atlas/components';
import { useStores } from '../stores/useStores';

/** Feature flags derived from the persona and roles; read them as `capabilities.<flag>`. */
export interface Capabilities {
  canEditUnits: boolean;
  canEditAirflow: boolean;
  canSendCommands: boolean;
  canBulkEdit: boolean;
  canScheduleChecks: boolean;
  canRunDiagnostics: boolean;
  canManageViews: boolean;
  canManageGroups: boolean;
  canUsePanel: boolean;
  canAdminister: boolean;
  /** Why a write is refused ('' when writes are allowed). */
  readOnlyReason: string;
}

/** The signed-in user's capabilities. Readonly reads everything and changes nothing. */
export function useCapabilities(): Capabilities {
  const { sessionStore } = useStores();
  const admin = sessionStore.persona === 'admin' || sessionStore.roles.includes('admin');
  const write = admin || sessionStore.roles.includes('write');
  return {
    canEditUnits: write,
    canEditAirflow: write,
    canSendCommands: write,
    canBulkEdit: write,
    canScheduleChecks: write,
    canRunDiagnostics: write,
    canManageViews: write,
    canManageGroups: write,
    canUsePanel: write,
    canAdminister: admin,
    readOnlyReason: write ? '' : 'Your role is read-only: you can look but not change anything.',
  };
}

/** A capability flag as a `Permission` for `PermissionButton`. */
export function asPermission(allowed: boolean, reason: string): Permission {
  return { allowed, reason };
}
