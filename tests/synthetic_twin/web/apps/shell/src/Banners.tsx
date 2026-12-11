import { observer } from 'mobx-react-lite';
import { Alert, Box, type AlertColor } from '@mui/material';
import { useActiveBannersQuery } from './graphql/hooks';
import { shell } from './ShellStore';

function severity(raw: string): AlertColor {
  const s = raw.toLowerCase();
  if (s === 'critical' || s === 'error') return 'error';
  if (s === 'warning' || s === 'success') return s;
  return 'info';
}

/** Active global banners (refetched when a module sends `cacheRevalidation` for `banners`). */
export function GlobalBanner() {
  const { data } = useActiveBannersQuery();
  const banners = data?.activeBanners ?? [];
  if (banners.length === 0) return null;
  return (
    <Box data-testid="GlobalBanner-container" sx={{ flexShrink: 0 }}>
      {banners.map((b) => (
        <Alert key={b.id} data-itemid={b.id} severity={severity(b.severity)} sx={{ borderRadius: 0, py: 0 }}>
          {b.message}
        </Alert>
      ))}
    </Box>
  );
}

/** Shown while the shell's own graphql-ws connection is down. */
export const ConnectionAlert = observer(function ConnectionAlert() {
  if (!shell.wsDisconnected) return null;
  return (
    <Alert severity="warning" data-testid="ConnectionAlert-banner-alert" sx={{ borderRadius: 0, py: 0, flexShrink: 0 }}>
      Connection lost. Live updates are paused until it comes back.
    </Alert>
  );
});
