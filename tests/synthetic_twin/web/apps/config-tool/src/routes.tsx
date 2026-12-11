import { Navigate, type RouteObject } from 'react-router-dom';
import { ConfigPresetsPage } from './ConfigPresetsPage';
import { ConfigTransferPage } from './ConfigTransferPage';
import { NotFoundPage } from './ui';

/** The config tool's routes, as a `useRoutes` object array. Paths are absolute: shell and module share them. */
export const routes: RouteObject[] = [
  { path: '/config-tool', element: <Navigate to="/config-tool/presets" replace /> },
  { path: '/config-tool/presets', element: <ConfigPresetsPage /> },
  { path: '/config-tool/transfer', element: <ConfigTransferPage /> },
  { path: '*', element: <NotFoundPage /> },
];
