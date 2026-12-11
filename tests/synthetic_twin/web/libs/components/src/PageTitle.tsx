import { Box, Typography } from '@mui/material';
import type { ReactNode } from 'react';

export interface PageTitleProps {
  title: string;
  /** Shown as "N total" in `PageTitle-totalCount-display` when given. */
  totalCount?: number;
  /** Shown as "N shown" in `PageTitle-filteredCount-display` when given. */
  filteredCount?: number;
  /** Buttons or other actions on the right; they wrap below the title on narrow screens. */
  actions?: ReactNode;
}

/** The page heading (`PageTitle-title-display`, an h1) with optional total/filtered counts and actions. */
export function PageTitle({ title, totalCount, filteredCount, actions }: PageTitleProps) {
  return (
    <Box sx={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 1.5, mb: 2, minWidth: 0 }}>
      <Typography variant="h5" component="h1" data-testid="PageTitle-title-display" sx={{ overflowWrap: 'anywhere' }}>
        {title}
      </Typography>
      {totalCount !== undefined && (
        <Typography variant="body2" color="text.secondary" data-testid="PageTitle-totalCount-display">
          {totalCount} total
        </Typography>
      )}
      {filteredCount !== undefined && (
        <Typography variant="body2" color="text.secondary" data-testid="PageTitle-filteredCount-display">
          {filteredCount} shown
        </Typography>
      )}
      {actions && <Box sx={{ ml: 'auto', display: 'flex', flexWrap: 'wrap', gap: 1 }}>{actions}</Box>}
    </Box>
  );
}
