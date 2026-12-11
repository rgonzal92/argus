import type { ReactNode } from 'react';
import { Outlet } from 'react-router-dom';
import { NotFoundPage } from '../misc/NotFoundPage';
import { usePermission } from './usePermission';

/** Renders its children (or the nested routes) only with `permission`; otherwise the Not found page. */
export function RequirePermission({ permission, children }: { permission: string; children?: ReactNode }) {
  const granted = usePermission(permission);
  if (!granted.allowed) return <NotFoundPage />;
  return <>{children ?? <Outlet />}</>;
}
