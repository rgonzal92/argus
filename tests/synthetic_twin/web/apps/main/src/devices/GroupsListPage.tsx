import { AtlasGrid, PageTitle, PermissionButton } from '@atlas/components';
import { Link } from '@mui/material';
import type { ColDef, ICellRendererParams } from 'ag-grid-community';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { Link as RouterLink, useNavigate } from 'react-router-dom';
import { useCapabilities } from '../auth/useCapabilities';
import { useWindowTitle } from '../bridge/shell';
import { useGroupsQuery, useUnitsQuery } from '../graphql/hooks';
import type { Group } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { CreateGroupDialog } from './CreateGroupDialog';

function NameCell({ data }: ICellRendererParams<Group>) {
  if (!data) return null;
  return (
    <Link component={RouterLink} to={`/devices/groups/${data.id}/overview`} data-testid="GroupsGrid-name-link" data-itemid={data.id}>
      {data.name}
    </Link>
  );
}

const COLUMNS: ColDef<Group>[] = [
  { field: 'name', headerName: 'Name', cellRenderer: NameCell, flex: 2, minWidth: 180, filter: 'agTextColumnFilter' },
  { field: 'mode', headerName: 'Mode', flex: 1, minWidth: 110, filter: 'agTextColumnFilter' },
  { field: 'unitCount', headerName: 'Units', flex: 1, minWidth: 100, filter: 'agNumberColumnFilter' },
];

/** `/devices/groups`: the org's groups and "Create group". */
export const GroupsListPage = observer(function GroupsListPage() {
  useWindowTitle('Groups');
  const { sessionStore } = useStores();
  const capabilities = useCapabilities();
  const navigate = useNavigate();
  const organizationId = sessionStore.organizationId;
  const groups = useGroupsQuery({ variables: { organizationId } });
  const units = useUnitsQuery({ variables: { organizationId } });
  const [creating, setCreating] = useState(false);
  const rows = groups.data?.groups ?? [];
  return (
    <>
      <PageTitle
        title="Groups"
        totalCount={rows.length}
        actions={
          <PermissionButton
            variant="contained"
            permission={{ allowed: capabilities.canManageGroups, reason: capabilities.readOnlyReason }}
            onClick={() => setCreating(true)}
            data-testid="GroupsList-create-button"
          >
            Create group
          </PermissionButton>
        }
      />
      <AtlasGrid<Group>
        testId="GroupsGrid-container"
        label="Groups"
        height={420}
        rowData={rows}
        loading={groups.loading && rows.length === 0}
        columnDefs={COLUMNS}
        getRowId={(p) => p.data.id}
        onRowClicked={(e) => {
          if (e.data && !(e.event?.target as HTMLElement | null)?.closest('a')) navigate(`/devices/groups/${e.data.id}/overview`);
        }}
      />
      <CreateGroupDialog open={creating} onClose={() => setCreating(false)} units={units.data?.units ?? []} />
    </>
  );
});
