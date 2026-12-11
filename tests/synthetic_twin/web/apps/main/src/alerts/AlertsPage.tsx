import { AtlasGrid, EmptyState, LoadingSpinner, PageTitle, PermissionButton, TabBar, dayjs } from '@atlas/components';
import { Chip, Link } from '@mui/material';
import type { ColDef, ICellRendererParams } from 'ag-grid-community';
import { observer } from 'mobx-react-lite';
import { useMemo } from 'react';
import { Link as RouterLink, useSearchParams } from 'react-router-dom';
import { useCapabilities } from '../auth/useCapabilities';
import { useWindowTitle } from '../bridge/shell';
import { useAcknowledgeAlertMutation, useAlertsQuery } from '../graphql/hooks';
import type { Alert } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';
import { useRunAction } from '../ui/useRunAction';

const TABS = [
  { id: 'active', label: 'Active' },
  { id: 'cleared', label: 'Cleared' },
  { id: 'automated', label: 'Automated' },
  { id: 'manual', label: 'Manual' },
];

const FILTERS: Record<string, (a: Alert) => boolean> = {
  active: (a) => a.state === 'Active',
  cleared: (a) => a.state === 'Cleared',
  automated: (a) => a.kind === 'Automated',
  manual: (a) => a.kind === 'Manual',
};

const SEVERITY_COLORS: Record<string, 'error' | 'warning' | 'info'> = { Critical: 'error', Major: 'warning', Minor: 'info' };

function SeverityCell({ data }: ICellRendererParams<Alert>) {
  if (!data) return null;
  return (
    <Chip
      size="small"
      label={data.severity}
      color={SEVERITY_COLORS[data.severity] ?? 'default'}
      data-testid="AlertsGrid-severity-chip"
      data-itemid={data.id}
    />
  );
}

function UnitCell({ data }: ICellRendererParams<Alert>) {
  if (!data) return null;
  return (
    <Link component={RouterLink} to={`/devices/units/${data.unitId}/overview`} data-testid="AlertsGrid-unit-link" data-itemid={data.id}>
      {data.unitId}
    </Link>
  );
}

/** The acknowledge action: disabled (with a tooltip) for readonly and for alerts already acknowledged. */
const AcknowledgeCell = observer(function AcknowledgeCell({ data }: ICellRendererParams<Alert>) {
  const capabilities = useCapabilities();
  const run = useRunAction();
  const [acknowledgeAlert, ack] = useAcknowledgeAlertMutation();
  if (!data) return null;
  return (
    <PermissionButton
      size="small"
      variant="outlined"
      permission={{ allowed: capabilities.canSendCommands, reason: capabilities.readOnlyReason }}
      disabled={data.acknowledged || ack.loading}
      disabledReason="Already acknowledged"
      aria-label={`Acknowledge ${data.id}`}
      onClick={() => run(() => acknowledgeAlert({ variables: { id: data.id } }), `Alert ${data.id} acknowledged`)}
      data-testid="AlertsGrid-acknowledge-button"
      data-itemid={data.id}
    >
      {data.acknowledged ? 'Acknowledged' : 'Acknowledge'}
    </PermissionButton>
  );
});

function columns(timezone: string): ColDef<Alert>[] {
  const orgDay = (iso: string) => dayjs.utc(iso).tz(timezone).format('YYYY-MM-DD');
  const dateFilter = {
    comparator: (filterDate: Date, cell: string | null) => {
      if (!cell) return -1;
      const a = orgDay(cell);
      const b = dayjs(filterDate).format('YYYY-MM-DD');
      return a === b ? 0 : a < b ? -1 : 1;
    },
  };
  return [
    { field: 'severity', headerName: 'Severity', cellRenderer: SeverityCell, width: 120, filter: 'agTextColumnFilter' },
    { field: 'message', headerName: 'Message', flex: 2, minWidth: 220, filter: 'agTextColumnFilter' },
    { field: 'unitId', headerName: 'Unit', cellRenderer: UnitCell, minWidth: 140, filter: 'agTextColumnFilter' },
    {
      field: 'raisedAt',
      headerName: 'Raised',
      minWidth: 160,
      sort: 'desc',
      valueFormatter: (p) => formatInOrg(p.value),
      filter: 'agDateColumnFilter',
      filterParams: dateFilter,
    },
    {
      field: 'clearedAt',
      headerName: 'Cleared',
      minWidth: 160,
      valueFormatter: (p) => (p.value ? formatInOrg(p.value) : 'Not yet'),
      filter: 'agDateColumnFilter',
      filterParams: dateFilter,
    },
    { field: 'kind', headerName: 'Kind', width: 130, filter: 'agTextColumnFilter' },
    { field: 'state', headerName: 'State', width: 110, filter: 'agTextColumnFilter' },
    { colId: 'acknowledge', headerName: 'Acknowledge', cellRenderer: AcknowledgeCell, minWidth: 160, sortable: false, filter: false },
  ];
}

/** `/alerts`: the org's alerts on tabs Active / Cleared / Automated / Manual, with an acknowledge action. */
export const AlertsPage = observer(function AlertsPage() {
  useWindowTitle('Alerts');
  const { sessionStore } = useStores();
  const [params, setParams] = useSearchParams();
  const tab = TABS.some((t) => t.id === params.get('tab')) ? (params.get('tab') as string) : 'active';
  const { data, loading } = useAlertsQuery({ variables: { organizationId: sessionStore.organizationId } });
  const all = data?.alerts ?? [];
  const rows = all.filter(FILTERS[tab]);
  const columnDefs = useMemo(() => columns(sessionStore.timezone), [sessionStore.timezone]);
  const label = TABS.find((t) => t.id === tab)?.label ?? 'Active';
  return (
    <>
      <PageTitle title="Alerts" totalCount={all.length} filteredCount={rows.length} />
      <TabBar name="Alerts" label="Alert lists" tabs={TABS} value={tab} onChange={(t) => setParams({ tab: t }, { replace: true })} />
      {loading && all.length === 0 && <LoadingSpinner name="Alerts" label="Loading alerts" />}
      {!loading && rows.length === 0 && <EmptyState testId="Alerts-empty-container" title={`No ${label.toLowerCase()} alerts.`} />}
      {rows.length > 0 && (
        <AtlasGrid<Alert>
          testId="AlertsGrid-container"
          label={`${label} alerts`}
          height={460}
          rowData={rows}
          columnDefs={columnDefs}
          getRowId={(p) => p.data.id}
        />
      )}
    </>
  );
});
