import { postToShell } from '@atlas/module-messaging';
import { observer } from 'mobx-react-lite';
import { useEffect } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { useStores } from '../stores/useStores';

/** Keeps the shell's URL in step (`link` on every location change) and follows the shell's `link` requests, replacing
 * the history entry (as module-manager's `useShellLinkSync` does), so Back does not need two presses. */
export const ShellBridge = observer(function ShellBridge() {
  const { sessionStore } = useStores();
  const location = useLocation();
  const navigate = useNavigate();
  const href = location.pathname + location.search + location.hash;
  useEffect(() => {
    postToShell('main', { type: 'link', href, target: '_self' });
  }, [href]);
  const pending = sessionStore.pendingHref;
  useEffect(() => {
    const next = pending && sessionStore.takePendingHref();
    if (next && next !== window.location.pathname + window.location.search + window.location.hash) navigate(next, { replace: true });
  }, [pending, navigate, sessionStore]);
  return null;
});
