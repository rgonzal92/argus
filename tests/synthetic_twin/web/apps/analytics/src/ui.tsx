import type { ReactNode } from 'react';
import { observer } from 'mobx-react-lite';
import { Alert, Box, CircularProgress, Typography } from '@mui/material';
import { bridge } from './bridge';

export function PageTitle({ children }: { children: ReactNode }) {
  return (
    <Typography variant="h5" component="h1" data-testid="PageTitle-title-display" sx={{ mb: 1 }}>
      {children}
    </Typography>
  );
}

/** Loading, error and "Updated at" line shared by both pages. */
export const SummaryStatus = observer(function SummaryStatus({
  loading,
  error,
  updatedAt,
}: {
  loading: boolean;
  error?: Error;
  updatedAt: string | null;
}) {
  return (
    <Box sx={{ mb: 2, minHeight: 24, display: 'flex', alignItems: 'center', gap: 1 }}>
      {loading && <CircularProgress size={16} data-testid="AnalyticsSummary-loading-spinner" aria-label="Loading" />}
      {updatedAt && (
        <Typography variant="body2" color="text.secondary" data-testid="AnalyticsSummary-updatedAt-display">
          Updated at {updatedAt} ({bridge.timezone})
        </Typography>
      )}
      {error && <Alert severity="error">Could not load analytics: {error.message}</Alert>}
    </Box>
  );
});

export function NotFoundPage() {
  return (
    <Box data-testid="NotFoundPage-container" sx={{ p: 2 }}>
      <PageTitle>Not found</PageTitle>
      <Typography>There is no analytics page at this address.</Typography>
    </Box>
  );
}
