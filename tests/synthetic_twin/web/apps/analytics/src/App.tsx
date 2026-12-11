import { Navigate, Route, Routes } from 'react-router-dom';
import { useShellLinkSync } from '@atlas/module-manager';
import { AnalyticsEnergyPage } from './AnalyticsEnergyPage';
import { AnalyticsOverviewPage } from './AnalyticsOverviewPage';
import { bridge } from './bridge';
import { NotFoundPage } from './ui';

export function App() {
  useShellLinkSync(bridge);
  return (
    <Routes>
      <Route path="/analytics" element={<Navigate to="/analytics/overview" replace />} />
      <Route path="/analytics/overview" element={<AnalyticsOverviewPage />} />
      <Route path="/analytics/energy" element={<AnalyticsEnergyPage />} />
      <Route path="*" element={<NotFoundPage />} />
    </Routes>
  );
}
