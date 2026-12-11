import { observer } from 'mobx-react-lite';
import { Box, Table, TableBody, TableCell, TableContainer, TableHead, TableRow } from '@mui/material';
import { formatNumber, useSummary } from './useSummary';
import { PageTitle, SummaryStatus } from './ui';

/** A plain inline bar (no chart library); the number beside it carries the value. */
function ShareBar({ pct }: { pct: number }) {
  const width = Number.isFinite(pct) ? Math.max(0, Math.min(100, pct)) : 0;
  return (
    <svg
      width="100%"
      height="12"
      viewBox="0 0 100 12"
      preserveAspectRatio="none"
      aria-hidden="true"
      style={{ display: 'block', minWidth: 60 }}
    >
      <rect x="0" y="0" width="100" height="12" rx="2" fill="currentColor" opacity="0.12" />
      <rect x="0" y="0" width={width} height="12" rx="2" fill="currentColor" />
    </svg>
  );
}

export const AnalyticsEnergyPage = observer(function AnalyticsEnergyPage() {
  const { summary, loading, error, updatedAt } = useSummary();
  return (
    <Box sx={{ p: 2 }}>
      <PageTitle>Energy by zone</PageTitle>
      <SummaryStatus loading={loading} error={error} updatedAt={updatedAt} />
      {summary && (
        <TableContainer sx={{ overflowX: 'auto' }}>
          <Table size="small" data-testid="AnalyticsEnergy-zones-table">
            <TableHead>
              <TableRow>
                <TableCell>Zone</TableCell>
                <TableCell align="right">Energy (kWh)</TableCell>
                <TableCell align="right">Share</TableCell>
                <TableCell sx={{ width: '40%' }}>Share of total</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {summary.byZone.map((z) => (
                <TableRow key={z.zone} data-testid="AnalyticsEnergy-zone-row" data-itemid={z.zone}>
                  <TableCell>{z.zone}</TableCell>
                  <TableCell align="right">{formatNumber(z.kwh)}</TableCell>
                  <TableCell align="right">{formatNumber(z.sharePct)} %</TableCell>
                  <TableCell sx={{ color: 'primary.main' }}>
                    <ShareBar pct={z.sharePct} />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
    </Box>
  );
});
