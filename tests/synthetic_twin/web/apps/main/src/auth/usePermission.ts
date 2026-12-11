import type { Permission } from '@atlas/components';
import { useStores } from '../stores/useStores';

/** Whether the signed-in persona holds `name` (admin holds everything), with the reason to show when not. */
export function usePermission(name: string): Permission {
  const { sessionStore } = useStores();
  const allowed = sessionStore.persona === 'admin' || sessionStore.roles.includes(name);
  return { allowed, reason: allowed ? '' : `Your role is read-only: this needs the ${name} permission.` };
}
