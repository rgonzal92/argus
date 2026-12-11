import type { ReactElement, ReactNode } from 'react';
import { Box, Tooltip, Typography } from '@mui/material';
import dayjs from 'dayjs';
import timezone from 'dayjs/plugin/timezone';
import utc from 'dayjs/plugin/utc';

dayjs.extend(utc);
dayjs.extend(timezone);

export function PageTitle({ children }: { children: ReactNode }) {
  return (
    <Typography variant="h5" component="h1" data-testid="PageTitle-title-display" sx={{ mb: 2 }}>
      {children}
    </Typography>
  );
}

/** Read-only users still see edit controls, disabled, with a tooltip saying why. */
export function ReadonlyTooltip({ readonly, children, block }: { readonly: boolean; children: ReactElement; block?: boolean }) {
  if (!readonly) return children;
  return (
    <Tooltip title="Read-only access: you cannot change this">
      <Box component="span" sx={{ display: block ? 'block' : 'inline-flex' }}>
        {children}
      </Box>
    </Tooltip>
  );
}

/** An ISO timestamp in the active org's time zone. */
export function formatInZone(iso: string, zone: string): string {
  const d = dayjs.utc(iso);
  return d.isValid() ? d.tz(zone).format('YYYY-MM-DD HH:mm') : '';
}

export function NotFoundPage() {
  return (
    <Box data-testid="NotFoundPage-container" sx={{ p: 2 }}>
      <PageTitle>Not found</PageTitle>
      <Typography>There is no config tool page at this address.</Typography>
    </Box>
  );
}
