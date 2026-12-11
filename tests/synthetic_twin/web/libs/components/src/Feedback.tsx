import InboxIcon from '@mui/icons-material/Inbox';
import { Box, CircularProgress, Typography } from '@mui/material';
import type { ReactNode } from 'react';

export interface LoadingSpinnerProps {
  /** The `<name>` of `<name>-spinner`. */
  name: string;
  label?: string;
}

/** A centred progress spinner (`<name>-spinner`, `role="progressbar"` with an accessible name). */
export function LoadingSpinner({ name, label = 'Loading' }: LoadingSpinnerProps) {
  return (
    <Box sx={{ display: 'flex', justifyContent: 'center', p: 4 }}>
      <CircularProgress aria-label={label} data-testid={`${name}-spinner`} />
    </Box>
  );
}

export interface EmptyStateProps {
  title: string;
  description?: string;
  action?: ReactNode;
  testId?: string;
}

/** A quiet placeholder for "nothing here" (`EmptyState-container` by default). */
export function EmptyState({ title, description, action, testId = 'EmptyState-container' }: EmptyStateProps) {
  return (
    <Box data-testid={testId} sx={{ textAlign: 'center', p: 4, color: 'text.secondary' }}>
      <InboxIcon fontSize="large" aria-hidden />
      <Typography variant="subtitle1" component="p">
        {title}
      </Typography>
      {description && <Typography variant="body2">{description}</Typography>}
      {action && <Box sx={{ mt: 2 }}>{action}</Box>}
    </Box>
  );
}
