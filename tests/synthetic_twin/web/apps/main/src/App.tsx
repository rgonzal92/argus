import { Navigate, Route, Routes } from 'react-router-dom';
import { ActivityPage } from './activity/ActivityPage';
import { AdminAlertsPage } from './admin/AdminAlertsPage';
import { AdminDevicesPage } from './admin/AdminDevicesPage';
import { AdminOrganizationPage } from './admin/AdminOrganizationPage';
import { AdminUsersPage } from './admin/AdminUsersPage';
import { AlertsPage } from './alerts/AlertsPage';
import { RequirePermission } from './auth/RequirePermission';
import { GroupDetailPage } from './devices/GroupDetailPage';
import { GroupsListPage } from './devices/GroupsListPage';
import { UnitDetailPage } from './devices/UnitDetailPage';
import { UnitsListPage } from './devices/UnitsListPage';
import { MapPage } from './map/MapPage';
import { NotFoundPage } from './misc/NotFoundPage';
import { ProfilePage } from './misc/ProfilePage';
import { ReportsPage } from './reports/ReportsPage';
import { ZoneReportsPage } from './reports/ZoneReportsPage';
import { DayPlanDetailPage } from './schedule/DayPlanDetailPage';
import { DayPlansPage } from './schedule/DayPlansPage';
import { TasksCalendarPage } from './schedule/TasksCalendarPage';
import { SystemBannersPage } from './system/SystemBannersPage';
import { SystemOrganizationsPage } from './system/SystemOrganizationsPage';
import { SystemUsersPage } from './system/SystemUsersPage';

/** Every route of the main module (README "Routes"). Admin and system pages need the `admin` permission. */
export function App() {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/devices/units" replace />} />
      <Route path="/map" element={<MapPage />} />
      <Route path="/devices/units" element={<UnitsListPage />} />
      <Route path="/devices/units/:unitId/:tabId" element={<UnitDetailPage />} />
      <Route path="/detached/devices/:deviceId/:tabId" element={<UnitDetailPage detached />} />
      <Route path="/devices/groups" element={<GroupsListPage />} />
      <Route path="/devices/groups/:groupId/:tabId" element={<GroupDetailPage />} />
      <Route path="/schedule/tasks" element={<TasksCalendarPage />} />
      <Route path="/schedule/day-plans" element={<DayPlansPage />} />
      <Route path="/schedule/day-plans/:dayPlanId/:tabId" element={<DayPlanDetailPage />} />
      <Route path="/alerts" element={<AlertsPage />} />
      <Route path="/reports" element={<ReportsPage />} />
      <Route path="/zone-reports" element={<ZoneReportsPage />} />
      <Route path="/activity" element={<ActivityPage />} />
      <Route element={<RequirePermission permission="admin" />}>
        <Route path="/admin/organization" element={<AdminOrganizationPage />} />
        <Route path="/admin/alerts" element={<AdminAlertsPage />} />
        <Route path="/admin/devices" element={<AdminDevicesPage />} />
        <Route path="/admin/users" element={<AdminUsersPage />} />
        <Route path="/admin/users/:userId" element={<AdminUsersPage />} />
        <Route path="/system/organizations" element={<SystemOrganizationsPage />} />
        <Route path="/system/banners" element={<SystemBannersPage />} />
        <Route path="/system/users" element={<SystemUsersPage />} />
      </Route>
      <Route path="/profile" element={<ProfilePage />} />
      <Route path="*" element={<NotFoundPage />} />
    </Routes>
  );
}
