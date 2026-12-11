import { AtlasGrid, EmptyState, LoadingSpinner, PageTitle, PermissionButton } from '@atlas/components';
import { Link } from '@mui/material';
import type { ColDef, ICellRendererParams } from 'ag-grid-community';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { Link as RouterLink, useNavigate } from 'react-router-dom';
import { useCapabilities } from '../auth/useCapabilities';
import { useWindowTitle } from '../bridge/shell';
import { useDayPlansQuery } from '../graphql/hooks';
import type { DayPlan } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { CreateDayPlanDialog } from './CreateDayPlanDialog';

function NameCell({ data }: ICellRendererParams<DayPlan>) {
  if (!data) return null;
  return (
    <Link component={RouterLink} to={`/schedule/day-plans/${data.id}/entries`} data-testid="DayPlansGrid-name-link" data-itemid={data.id}>
      {data.name}
    </Link>
  );
}

const sortedTimes = (p: DayPlan) => p.entries.map((e) => e.time).sort();

const COLUMNS: ColDef<DayPlan>[] = [
  { field: 'name', headerName: 'Name', cellRenderer: NameCell, flex: 2, minWidth: 180, filter: 'agTextColumnFilter' },
  {
    colId: 'entries',
    headerName: 'Entries',
    valueGetter: (p) => p.data?.entries.length ?? 0,
    flex: 1,
    minWidth: 100,
    filter: 'agNumberColumnFilter',
  },
  { colId: 'first', headerName: 'First entry', valueGetter: (p) => (p.data ? (sortedTimes(p.data)[0] ?? '') : ''), flex: 1, minWidth: 120 },
  {
    colId: 'last',
    headerName: 'Last entry',
    valueGetter: (p) => (p.data ? (sortedTimes(p.data).pop() ?? '') : ''),
    flex: 1,
    minWidth: 120,
  },
  {
    colId: 'commands',
    headerName: 'Commands',
    flex: 2,
    minWidth: 200,
    filter: 'agTextColumnFilter',
    valueGetter: (p) => [...new Set(p.data?.entries.map((e) => e.command) ?? [])].join(', '),
  },
];

/** `/schedule/day-plans`: the org's day plans and "Create day plan". */
export const DayPlansPage = observer(function DayPlansPage() {
  useWindowTitle('Day plans');
  const { sessionStore } = useStores();
  const capabilities = useCapabilities();
  const navigate = useNavigate();
  const { data, loading } = useDayPlansQuery({ variables: { organizationId: sessionStore.organizationId } });
  const [creating, setCreating] = useState(false);
  const rows = data?.dayPlans ?? [];
  return (
    <>
      <PageTitle
        title="Day plans"
        totalCount={rows.length}
        actions={
          <PermissionButton
            variant="contained"
            permission={{ allowed: capabilities.canSendCommands, reason: capabilities.readOnlyReason }}
            onClick={() => setCreating(true)}
            data-testid="DayPlans-create-button"
          >
            Create day plan
          </PermissionButton>
        }
      />
      {loading && rows.length === 0 && <LoadingSpinner name="DayPlans" label="Loading day plans" />}
      {!loading && rows.length === 0 && (
        <EmptyState testId="DayPlans-empty-container" title="No day plans yet." description="Create one to reuse it in scheduled tasks." />
      )}
      {rows.length > 0 && (
        <AtlasGrid<DayPlan>
          testId="DayPlansGrid-container"
          label="Day plans"
          height={420}
          rowData={rows}
          columnDefs={COLUMNS}
          getRowId={(p) => p.data.id}
          onRowClicked={(e) => {
            if (e.data && !(e.event?.target as HTMLElement | null)?.closest('a')) navigate(`/schedule/day-plans/${e.data.id}/entries`);
          }}
        />
      )}
      <CreateDayPlanDialog open={creating} onClose={() => setCreating(false)} />
    </>
  );
});
