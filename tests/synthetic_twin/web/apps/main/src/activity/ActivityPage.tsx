import { AtlasGrid, EmptyState, FilterChips, LoadingSpinner, PageTitle, TabBar, dayjs } from '@atlas/components';
import RefreshIcon from '@mui/icons-material/Refresh';
import { Box, Button, Chip, Typography } from '@mui/material';
import type { ColDef, ICellRendererParams } from 'ag-grid-community';
import { observer } from 'mobx-react-lite';
import { useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useWindowTitle } from '../bridge/shell';
import { useActivityHistoryQuery } from '../graphql/hooks';
import type { ActivityEntry } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';

/** Tabs by entity type; `entityType` is the server's name for it. */
const TABS = [
  { id: 'units', label: 'Units', entityType: 'Units' },
  { id: 'groups', label: 'Groups', entityType: 'Groups' },
  { id: 'tasks', label: 'Tasks', entityType: 'Tasks' },
  { id: 'commands', label: 'Commands', entityType: 'Commands' },
  { id: 'admin', label: 'Admin', entityType: 'Admin' },
];

const OUTCOMES = [
  { id: 'Done', label: 'Done' },
  { id: 'Failed', label: 'Failed' },
];
const SOURCES = [
  { id: 'UI', label: 'UI' },
  { id: 'Scheduler', label: 'Scheduler' },
  { id: 'RemotePanel', label: 'Remote panel' },
  { id: 'API', label: 'API' },
];

function OutcomeCell({ data }: ICellRendererParams<ActivityEntry>) {
  if (!data) return null;
  return (
    <Chip
      size="small"
      label={data.outcome}
      color={data.outcome === 'Failed' ? 'error' : 'success'}
      variant="outlined"
      data-testid="ActivityGrid-outcome-chip"
      data-itemid={data.id}
      data-outcome={data.outcome}
    />
  );
}

function columns(timezone: string): ColDef<ActivityEntry>[] {
  return [
    {
      field: 'at',
      headerName: 'When',
      minWidth: 170,
      sort: 'desc',
      filter: 'agDateColumnFilter',
      valueFormatter: (p) => formatInOrg(p.value),
      filterParams: {
        comparator: (filterDate: Date, cell: string) => {
          const a = dayjs.utc(cell).tz(timezone).format('YYYY-MM-DD');
          const b = dayjs(filterDate).format('YYYY-MM-DD');
          return a === b ? 0 : a < b ? -1 : 1;
        },
      },
    },
    { field: 'entityId', headerName: 'Item', minWidth: 140, filter: 'agTextColumnFilter' },
    { field: 'action', headerName: 'Action', flex: 2, minWidth: 220, filter: 'agTextColumnFilter' },
    { field: 'outcome', headerName: 'Outcome', width: 130, cellRenderer: OutcomeCell, filter: false },
    { field: 'actor', headerName: 'By', minWidth: 120, filter: 'agTextColumnFilter' },
    { field: 'source', headerName: 'Source', width: 140, filter: false },
  ];
}

const toggle = (list: string[], id: string) => (list.includes(id) ? list.filter((x) => x !== id) : [...list, id]);

/** `/activity`: the org's history by entity type, with date and set filters. Silent scheduler failures show here. */
export const ActivityPage = observer(function ActivityPage() {
  useWindowTitle('Activity');
  const { sessionStore } = useStores();
  const [params, setParams] = useSearchParams();
  const tab = TABS.find((t) => t.id === params.get('tab')) ?? TABS[0];
  const [outcomes, setOutcomes] = useState<string[]>([]);
  const [sources, setSources] = useState<string[]>([]);
  const { data, loading, refetch } = useActivityHistoryQuery({
    variables: { organizationId: sessionStore.organizationId, entityType: tab.entityType },
  });
  const all = data?.activityHistory ?? [];
  const rows = all.filter((a) => (!outcomes.length || outcomes.includes(a.outcome)) && (!sources.length || sources.includes(a.source)));
  const columnDefs = useMemo(() => columns(sessionStore.timezone), [sessionStore.timezone]);
  const failed = all.filter((a) => a.outcome === 'Failed').length;

  return (
    <>
      <PageTitle
        title="Activity"
        totalCount={all.length}
        filteredCount={rows.length}
        actions={
          <Button variant="outlined" startIcon={<RefreshIcon />} onClick={() => void refetch()} data-testid="Activity-refresh-button">
            Refresh
          </Button>
        }
      />
      <TabBar
        name="Activity"
        label="Activity by type"
        tabs={TABS}
        value={tab.id}
        onChange={(t) => setParams({ tab: t }, { replace: true })}
      />
      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 2, alignItems: 'center', mb: 2 }}>
        <Typography variant="body2" color="text.secondary" component="span">
          Outcome
        </Typography>
        <FilterChips
          name="outcome"
          label="Outcome filter"
          options={OUTCOMES}
          selected={outcomes}
          onToggle={(id) => setOutcomes((l) => toggle(l, id))}
        />
        <Typography variant="body2" color="text.secondary" component="span">
          Source
        </Typography>
        <FilterChips
          name="source"
          label="Source filter"
          options={SOURCES}
          selected={sources}
          onToggle={(id) => setSources((l) => toggle(l, id))}
        />
        {(outcomes.length > 0 || sources.length > 0) && (
          <Button
            size="small"
            onClick={() => {
              setOutcomes([]);
              setSources([]);
            }}
            data-testid="Activity-clearFilters-button"
          >
            Clear filters
          </Button>
        )}
        {failed > 0 && (
          <Typography variant="body2" color="error" data-testid="Activity-failedCount-display" sx={{ ml: { sm: 'auto' } }}>
            {failed} failed
          </Typography>
        )}
      </Box>
      {loading && all.length === 0 && <LoadingSpinner name="Activity" label="Loading activity" />}
      {!loading && rows.length === 0 && (
        <EmptyState
          testId="Activity-empty-container"
          title={all.length ? 'No activity matches the filters.' : `No ${tab.label.toLowerCase()} activity yet.`}
        />
      )}
      {rows.length > 0 && (
        <AtlasGrid<ActivityEntry>
          testId="ActivityGrid-container"
          label={`${tab.label} activity`}
          height={460}
          rowData={rows}
          columnDefs={columnDefs}
          getRowId={(p) => p.data.id}
        />
      )}
    </>
  );
});
