import { lazy } from 'react';
import { Route, Routes } from 'react-router-dom';
import { Shell } from '@toolshed/shell/Shell';
import CatalogPage from '@toolshed/catalog/CatalogPage';
import { ItemPage } from '@toolshed/catalog/ItemPage';
import { DashboardPage } from '@toolshed/dashboard/DashboardPage';
import { MembersModule } from '@toolshed/members/MembersModule';

const ItemSettingsPage = lazy(() => import('./catalog/ItemSettingsPage'));

export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Shell />}>
        <Route path="catalog" element={<CatalogPage />} />
        <Route path="catalog/items/:itemId" element={<ItemPage />} />
        <Route path="catalog/items/:itemId/settings" element={<ItemSettingsPage />} />
        <Route path="dashboard" element={<DashboardPage />} />
        <Route path="members/*" element={<MembersModule />} />
      </Route>
    </Routes>
  );
}
