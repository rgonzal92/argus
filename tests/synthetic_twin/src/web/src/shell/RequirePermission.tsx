import { usePermission } from './usePermission';

export function RequirePermission({ perm, children }: { perm: string; children: React.ReactNode }) {
  return usePermission(perm) ? <>{children}</> : null;
}
