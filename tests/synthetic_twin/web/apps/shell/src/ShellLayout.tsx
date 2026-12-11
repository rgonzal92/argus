import { useEffect, useRef } from 'react';
import { observer } from 'mobx-react-lite';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import { useApolloClient } from '@apollo/client';
import { Box } from '@mui/material';
import { MODULES, moduleForOrigin, moduleForPath, moduleOrigin } from '@atlas/module-manager';
import { useAtlasMessages, type ModuleId } from '@atlas/module-messaging';
import { ConnectionAlert, GlobalBanner } from './Banners';
import { ActiveBannersDocument } from './graphql/documents';
import { PersistentFrames } from './PersistentFrames';
import { shell } from './ShellStore';
import { SideNav } from './SideNav';
import { TopNav } from './TopNav';
import { UnsavedChangesDialog } from './UnsavedChangesDialog';

/** Paths the shell itself renders: they never belong to a module frame. */
function isShellPath(pathname: string): boolean {
  return pathname === '/' || pathname === '/logout' || pathname.startsWith('/detached/');
}

function pathOf(href: string): URL {
  return new URL(href, window.location.origin);
}

/** The chrome around the module frames. Stays mounted for every module route, so the frames are never torn down. */
export const ShellLayout = observer(function ShellLayout() {
  const location = useLocation();
  const navigate = useNavigate();
  const apollo = useApolloClient();
  const path = `${location.pathname}${location.search}${location.hash}`;
  const active: ModuleId | null = isShellPath(location.pathname) ? null : moduleForPath(location.pathname);
  const current = useRef({ active, path });
  current.current = { active, path };

  // First visit mounts the module at this path; later shell-side navigation tells the mounted module where to go.
  useEffect(() => {
    if (!active) return;
    if (!shell.mounted[active]) shell.mount(active, path);
    else if (shell.modulePaths[active] !== path) {
      shell.setModulePath(active, path);
      shell.post(active, { type: 'link', href: path, target: '_self' });
    }
  }, [active, path]);

  useEffect(() => {
    shell.showOnly(active);
    document.title = (active && shell.titles[active]) || 'Atlas Ops';
  }, [active]);

  useEffect(() => {
    const guard = (e: BeforeUnloadEvent) => {
      if (!shell.tracker.isBlocked) return;
      e.preventDefault();
      e.returnValue = '';
    };
    window.addEventListener('beforeunload', guard);
    return () => window.removeEventListener('beforeunload', guard);
  }, []);

  useAtlasMessages(
    MODULES.map((m) => moduleOrigin(m.id)),
    (msg, event) => {
      const from = moduleForOrigin(event.origin);
      if (msg.source !== 'atlas-module' || !from) return;
      switch (msg.type) {
        case 'link': {
          const url = pathOf(msg.href);
          const href = `${url.pathname}${url.search}${url.hash}`;
          if (msg.target === '_blank') {
            window.open(href, '_blank', 'noopener');
          } else if (!isShellPath(url.pathname) && moduleForPath(url.pathname) === from) {
            // The module moved itself: follow in the shell URL only, never touching the frame.
            shell.setModulePath(from, href);
            if (from === current.current.active && href !== current.current.path) navigate(href, { replace: true });
          } else {
            navigate(href);
          }
          break;
        }
        case 'detach':
          window.open(
            `/detached/devices/${encodeURIComponent(msg.deviceId)}/${encodeURIComponent(msg.tabId)}`,
            '_blank',
            'width=1100,height=800',
          );
          break;
        case 'setWindowTitle':
          shell.setTitle(from, msg.title);
          if (from === current.current.active) document.title = msg.title;
          break;
        case 'blockClose':
          shell.tracker.block(from, msg.reason);
          break;
        case 'blockReleased':
          shell.tracker.release(from);
          break;
        case 'organizationSwitch':
          shell.requestOrgSwitch(msg.organizationId);
          break;
        case 'colorScheme':
          shell.setColorScheme(msg.mode, from);
          break;
        case 'sharedSessionStorage':
          shell.shareSessionValue(msg.key, msg.value, from);
          break;
        case 'cacheRevalidation':
          if (!msg.entities || msg.entities.includes('banners')) {
            void apollo.refetchQueries({ include: [ActiveBannersDocument] });
          }
          shell.broadcast({ type: 'cacheRevalidation', entities: msg.entities }, from);
          break;
        default:
          break;
      }
    },
  );

  return (
    <Box sx={{ height: '100dvh', display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
      <TopNav active={active} />
      <GlobalBanner />
      <ConnectionAlert />
      <Box sx={{ flex: 1, minHeight: 0, display: 'flex', position: 'relative' }}>
        {active && <SideNav moduleId={active} />}
        <Box component="main" sx={{ flex: 1, minWidth: 0, position: 'relative', overflow: 'auto' }}>
          <PersistentFrames active={active} />
          <Outlet />
        </Box>
      </Box>
      <UnsavedChangesDialog />
    </Box>
  );
});
