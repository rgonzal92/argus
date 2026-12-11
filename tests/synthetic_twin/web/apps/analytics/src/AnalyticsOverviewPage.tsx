import { observer } from 'mobx-react-lite';
import { Box, Paper, Typography } from '@mui/material';
import { formatNumber, useSummary } from './useSummary';
import { PageTitle, SummaryStatus } from './ui';

function Kpi({ id, label, value }: { id: string; label: string; value: string }) {
  return (
    <Paper variant="outlined" sx={{ p: 2 }}>
      <Typography variant="body2" color="text.secondary">
        {label}
      </Typography>
      <Typography variant="h4" component="p" data-testid={`AnalyticsOverview-${id}-display`}>
        {value}
      </Typography>
    </Paper>
  );
}

export const AnalyticsOverviewPage = observer(function AnalyticsOverviewPage() {
  const { summary, loading, error, updatedAt } = useSummary();
  return (
    <Box sx={{ p: 2 }}>
      <PageTitle>Fleet overview</PageTitle>
      <SummaryStatus loading={loading} error={error} updatedAt={updatedAt} />
      {summary && (
        <Box sx={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 200px), 1fr))', gap: 2 }}>
          <Kpi id="onlinePct" label="Units online" value={`${formatNumber(summary.onlinePct)} %`} />
          <Kpi id="faults" label="Units in fault" value={formatNumber(summary.faultCount)} />
          <Kpi id="energy" label="Energy, last 24 hours" value={`${formatNumber(summary.energyKwh)} kWh`} />
        </Box>
      )}
    </Box>
  );
});
