import { DataTable, formatDuration } from '@atlas/components';
import { Box, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useActivityHistoryQuery } from '../graphql/hooks';
import type { ActivityEntry, Unit } from '../graphql/types';
import { formatInOrg } from '../time';

/** The reports tab: a small summary and the unit's recent activity, as plain tables. */
export const UnitReportsTab = observer(function UnitReportsTab({ unit }: { unit: Unit }) {
  const { data, loading } = useActivityHistoryQuery({ variables: { organizationId: unit.organizationId, entityType: 'Units' } });
  const rows = (data?.activityHistory ?? []).filter((a) => a.entityId === unit.id).slice(0, 20);
  const summary = [
    { label: 'Status', value: unit.status },
    { label: 'Uptime', value: formatDuration(unit.uptimeSeconds) },
    { label: 'Supply temperature', value: `${unit.supplyTempC.toFixed(1)} °C` },
    { label: 'Setpoint', value: `${unit.setpointC.toFixed(1)} °C` },
    { label: 'Airflow limit', value: `${unit.settings.airflowLimit} m³/h` },
  ];
  return (
    <Box sx={{ display: 'grid', gap: 3, gridTemplateColumns: 'minmax(0, 1fr)' }}>
      <Box>
        <Typography variant="subtitle1" component="h2" sx={{ mb: 1 }}>
          Summary
        </Typography>
        <DataTable
          testId="UnitReports-summary-table"
          caption="Unit summary"
          rows={summary}
          rowKey={(r) => r.label}
          columns={[
            { key: 'label', header: 'Measure', render: (r) => r.label },
            { key: 'value', header: 'Value', render: (r) => r.value },
          ]}
        />
      </Box>
      <Box>
        <Typography variant="subtitle1" component="h2" sx={{ mb: 1 }}>
          Recent activity
        </Typography>
        <DataTable<ActivityEntry>
          testId="UnitReports-activity-table"
          caption="Recent activity for this unit"
          rows={rows}
          rowKey={(a) => a.id}
          emptyText={loading ? 'Loading' : 'No activity for this unit yet'}
          columns={[
            { key: 'at', header: 'When', render: (a) => formatInOrg(a.at) },
            { key: 'action', header: 'Action', render: (a) => a.action },
            { key: 'outcome', header: 'Outcome', render: (a) => a.outcome },
            { key: 'actor', header: 'By', render: (a) => a.actor },
            { key: 'source', header: 'Source', render: (a) => a.source },
          ]}
        />
      </Box>
    </Box>
  );
});
