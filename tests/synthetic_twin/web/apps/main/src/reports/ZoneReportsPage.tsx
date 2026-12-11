import { EmptyState, LoadingSpinner, PageTitle, PermissionButton } from '@atlas/components';
import DownloadIcon from '@mui/icons-material/Download';
import { Box, Paper, Table, TableBody, TableCell, TableHead, TableRow, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect, useMemo } from 'react';
import { usePermission } from '../auth/usePermission';
import { useWindowTitle } from '../bridge/shell';
import { useUnitsQuery, useZoneReportStatsQuery } from '../graphql/hooks';
import type { Unit, ZoneReportStats } from '../graphql/types';
import { useStores } from '../stores/useStores';

interface ZoneRow {
  zone: string;
  units: number;
  online: number;
  fault: number;
  avgSupply: number;
  avgSetpoint: number;
}

function zoneRows(units: Unit[]): ZoneRow[] {
  const zones = new Map<string, Unit[]>();
  for (const u of units) zones.set(u.zone, [...(zones.get(u.zone) ?? []), u]);
  const avg = (list: Unit[], f: (u: Unit) => number) => list.reduce((a, u) => a + f(u), 0) / list.length;
  return [...zones.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([zone, list]) => ({
      zone,
      units: list.length,
      online: list.filter((u) => u.status === 'Online').length,
      fault: list.filter((u) => u.status === 'Fault').length,
      avgSupply: avg(list, (u) => u.supplyTempC),
      avgSetpoint: avg(list, (u) => u.setpointC),
    }));
}

function Stat({ label, value, testId }: { label: string; value: string; testId: string }) {
  return (
    <Paper variant="outlined" sx={{ p: 1.5, minWidth: 0 }}>
      <Typography variant="body2" color="text.secondary">
        {label}
      </Typography>
      <Typography variant="h6" component="p" data-testid={testId}>
        {value}
      </Typography>
    </Paper>
  );
}

/**
 * `/zone-reports`: the org's zone climate summary. Three defects are planted here on purpose (README "Planted
 * defects"): a hydration-mismatch console error on mount, a drift badge that renders `NaN` (it subtracts
 * `calibratedCount`, a field the query never asks for, from the null `faultSensorCount`), and `table.wide-report`,
 * 600 px wide with a fixed layout, overflowing a 390 px screen.
 */
export const ZoneReportsPage = observer(function ZoneReportsPage() {
  useWindowTitle('Zone reports');
  const { sessionStore } = useStores();
  const organizationId = sessionStore.organizationId;
  const reportsView = usePermission('reports:view');
  const statsQuery = useZoneReportStatsQuery({ variables: { organizationId } });
  const unitsQuery = useUnitsQuery({ variables: { organizationId } });
  const stats = statsQuery.data?.zoneReportStats;
  const rows = useMemo(() => zoneRows(unitsQuery.data?.units ?? []), [unitsQuery.data]);

  useEffect(() => {
    // planted: Argus's monitor must report this as a hydration console error
    console.error('Warning: Text content did not match. Server: "0" Client: "4" (hydration mismatch)');
  }, []);

  useEffect(() => {
    if (statsQuery.loading) return;
    // planted: assumes the stats call succeeded, so a failed ZoneReportStats throws an uncaught TypeError
    const loaded = statsQuery.data as { zoneReportStats: ZoneReportStats };
    document.title = `Zone reports · ${loaded.zoneReportStats.zones} zones`;
  }, [statsQuery.loading, statsQuery.data]);

  const exportCsv = () => {
    const lines = [
      'zone,units,online,fault,avg_supply_c,avg_setpoint_c',
      ...rows.map((r) => [r.zone, r.units, r.online, r.fault, r.avgSupply.toFixed(1), r.avgSetpoint.toFixed(1)].join(',')),
    ];
    const url = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/csv' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'zone-report.csv';
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <>
      <PageTitle
        title="Zone reports"
        totalCount={rows.length}
        actions={
          <PermissionButton
            variant="outlined"
            startIcon={<DownloadIcon />}
            permission={reportsView}
            disabled={rows.length === 0}
            disabledReason="No zones to export"
            onClick={exportCsv}
            data-testid="ZoneReports-export-button"
          >
            Export CSV
          </PermissionButton>
        }
      />
      {statsQuery.loading && !stats && <LoadingSpinner name="ZoneReports" label="Loading zone statistics" />}
      {stats && (
        <Box
          sx={{
            display: 'grid',
            gap: 1.5,
            mb: 2,
            gridTemplateColumns: { xs: 'repeat(2, minmax(0, 1fr))', md: 'repeat(4, minmax(0, 1fr))' },
          }}
        >
          <Stat label="Zones" value={String(stats.zones)} testId="ZoneReports-zones-display" />
          <Stat label="Compliant zones" value={String(stats.compliant)} testId="ZoneReports-compliant-display" />
          <Stat label="Average drift" value={`${stats.driftMinutes} min`} testId="ZoneReports-driftMinutes-display" />
          <Paper variant="outlined" sx={{ p: 1.5, minWidth: 0 }}>
            <Typography variant="body2" color="text.secondary">
              Sensor drift
            </Typography>
            <Typography variant="h6" component="p">
              {/* planted: null minus a field the query never selects renders NaN */}
              <span id="drift-badge" data-testid="ZoneReports-drift-badge">
                {String((stats.faultSensorCount as number) - (stats as ZoneReportStats & { calibratedCount: number }).calibratedCount)}
              </span>
            </Typography>
          </Paper>
        </Box>
      )}
      <Typography variant="h6" component="h2" sx={{ mb: 1 }}>
        Climate by zone
      </Typography>
      {unitsQuery.loading && rows.length === 0 && <LoadingSpinner name="ZoneReportsTable" label="Loading zones" />}
      {!unitsQuery.loading && rows.length === 0 && (
        <EmptyState testId="ZoneReports-empty-container" title="This organization has no zones yet." />
      )}
      {rows.length > 0 && (
        <Table size="small" className="wide-report" data-testid="ZoneReports-zones-table" style={{ width: 600, tableLayout: 'fixed' }}>
          <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>
            Climate by zone
          </caption>
          <TableHead>
            <TableRow>
              <TableCell component="th" scope="col">
                Zone
              </TableCell>
              <TableCell component="th" scope="col">
                Units
              </TableCell>
              <TableCell component="th" scope="col">
                Online
              </TableCell>
              <TableCell component="th" scope="col">
                Fault
              </TableCell>
              <TableCell component="th" scope="col">
                Supply °C
              </TableCell>
              <TableCell component="th" scope="col">
                Setpoint °C
              </TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={r.zone} data-testid="ZoneReports-zone-row" data-itemid={r.zone}>
                <TableCell>{r.zone}</TableCell>
                <TableCell>{r.units}</TableCell>
                <TableCell>{r.online}</TableCell>
                <TableCell>{r.fault}</TableCell>
                <TableCell>{r.avgSupply.toFixed(1)}</TableCell>
                <TableCell>{r.avgSetpoint.toFixed(1)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </>
  );
});
