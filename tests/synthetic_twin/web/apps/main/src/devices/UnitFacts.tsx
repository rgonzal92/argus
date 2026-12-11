import { Box, Typography } from '@mui/material';
import type { ReactNode } from 'react';

/** A label and value list (`<dl>`); each value is `<testIdPrefix>-<key>-display` when a prefix is given. */
export function UnitFacts({ items, testIdPrefix }: { items: { key: string; label: string; value: ReactNode }[]; testIdPrefix?: string }) {
  return (
    <Box component="dl" sx={{ display: 'grid', gridTemplateColumns: 'minmax(90px, max-content) 1fr', columnGap: 2, rowGap: 0.75, m: 0 }}>
      {items.map((i) => (
        <Box key={i.key} sx={{ display: 'contents' }}>
          <Typography component="dt" variant="body2" color="text.secondary">
            {i.label}
          </Typography>
          <Typography
            component="dd"
            variant="body2"
            sx={{ m: 0, overflowWrap: 'anywhere' }}
            data-testid={testIdPrefix ? `${testIdPrefix}-${i.key}-display` : undefined}
          >
            {i.value}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}
