import { useEffect } from 'react';
import { Navigate, Route, Routes } from 'react-router-dom';
import { DetachedPage } from './DetachedPage';
import { useMeQuery } from './graphql/hooks';
import { LogoutPage } from './LogoutPage';
import { ShellLayout } from './ShellLayout';
import { shell } from './ShellStore';

/** Module routes render nothing themselves: the layout shows that module's persistent frame. */
function ModuleHost() {
  return null;
}

export function App() {
  const { data } = useMeQuery();
  const saved = data?.me.preferences.colorScheme;
  useEffect(() => {
    if (saved) shell.setColorScheme(saved);
  }, [saved]);

  return (
    <Routes>
      <Route path="/detached/devices/:deviceId/:tabId" element={<DetachedPage />} />
      <Route element={<ShellLayout />}>
        <Route path="/" element={<Navigate to="/devices/units" replace />} />
        <Route path="/logout" element={<LogoutPage />} />
        <Route path="/config-tool/*" element={<ModuleHost />} />
        <Route path="/analytics/*" element={<ModuleHost />} />
        <Route path="/*" element={<ModuleHost />} />
      </Route>
    </Routes>
  );
}
