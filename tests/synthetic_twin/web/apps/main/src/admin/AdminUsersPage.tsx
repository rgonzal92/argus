import { AtlasGrid, EmptyState, LoadingSpinner, PageTitle, SidePanel, SplitView } from '@atlas/components';
import PersonIcon from '@mui/icons-material/Person';
import { Chip, Link } from '@mui/material';
import type { ColDef, ICellRendererParams } from 'ag-grid-community';
import { observer } from 'mobx-react-lite';
import { useMemo } from 'react';
import { Link as RouterLink, useNavigate, useParams } from 'react-router-dom';
import { useWindowTitle } from '../bridge/shell';
import { UnitFacts } from '../devices/UnitFacts';
import { useAdminUsersQuery } from '../graphql/hooks';
import type { User } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';

function NameCell({ data }: ICellRendererParams<User>) {
  if (!data) return null;
  return (
    <Link component={RouterLink} to={`/admin/users/${data.id}`} data-testid="AdminUsersGrid-name-link" data-itemid={data.id}>
      {data.displayName}
    </Link>
  );
}

function ActiveCell({ data }: ICellRendererParams<User>) {
  if (!data) return null;
  return <Chip size="small" label={data.active ? 'Active' : 'Inactive'} color={data.active ? 'success' : 'default'} variant="outlined" />;
}

/** Users' grid columns (names link to the user's admin page when `link`); also used by the system users page. */
export function userColumns(extra: ColDef<User>[] = [], link = true): ColDef<User>[] {
  return [
    {
      field: 'displayName',
      headerName: 'Name',
      cellRenderer: link ? NameCell : undefined,
      minWidth: 170,
      flex: 1,
      filter: 'agTextColumnFilter',
    },
    { field: 'username', headerName: 'Username', minWidth: 130, filter: 'agTextColumnFilter' },
    { field: 'email', headerName: 'Email', minWidth: 200, flex: 1, filter: 'agTextColumnFilter' },
    { field: 'role', headerName: 'Role', width: 120, filter: 'agTextColumnFilter' },
    ...extra,
    { field: 'active', headerName: 'Active', width: 120, cellRenderer: ActiveCell, filter: false },
    { field: 'lastLoginAt', headerName: 'Last sign-in', minWidth: 160, valueFormatter: (p) => formatInOrg(p.value), filter: false },
  ];
}

/** The picked user's details (`AdminUserDetail-container`) in the side panel. */
const UserDetail = observer(function UserDetail({ user, userId, onClose }: { user: User | null; userId: string; onClose: () => void }) {
  const { sessionStore } = useStores();
  const org = sessionStore.organizations.find((o) => o.id === user?.organizationId);
  return (
    <SidePanel title={user?.displayName ?? 'Unknown user'} icon={<PersonIcon fontSize="small" />} onClose={onClose}>
      <div data-testid="AdminUserDetail-container" data-itemid={userId}>
        {user ? (
          <UnitFacts
            testIdPrefix="AdminUserDetail"
            items={[
              { key: 'id', label: 'User id', value: user.id },
              { key: 'username', label: 'Username', value: user.username },
              { key: 'email', label: 'Email', value: user.email },
              { key: 'role', label: 'Role', value: user.role },
              { key: 'organization', label: 'Organization', value: org?.name ?? user.organizationId },
              { key: 'active', label: 'Status', value: user.active ? 'Active' : 'Inactive' },
              { key: 'lastLogin', label: 'Last sign-in', value: formatInOrg(user.lastLoginAt) },
            ]}
          />
        ) : (
          <EmptyState testId="AdminUserDetail-notFound-container" title={`There is no user ${userId} in this organization.`} />
        )}
      </div>
    </SidePanel>
  );
});

/** `/admin/users` and `/admin/users/:userId`: the org's users; with a user id, that user's details beside the grid. */
export const AdminUsersPage = observer(function AdminUsersPage() {
  const { userId } = useParams();
  const navigate = useNavigate();
  const { sessionStore } = useStores();
  const { data, loading } = useAdminUsersQuery({ variables: { organizationId: sessionStore.organizationId } });
  const users = data?.adminUsers ?? [];
  const user = userId ? (users.find((u) => u.id === userId) ?? null) : null;
  useWindowTitle(user ? `${user.displayName}: Users` : 'Users');
  const columnDefs = useMemo(() => userColumns(), []);
  const panel = userId && !loading ? <UserDetail user={user} userId={userId} onClose={() => navigate('/admin/users')} /> : null;
  return (
    <>
      <PageTitle title="Users" totalCount={users.length} />
      {loading && users.length === 0 && <LoadingSpinner name="AdminUsers" label="Loading users" />}
      {!loading && users.length === 0 && <EmptyState testId="AdminUsers-empty-container" title="This organization has no users." />}
      {(users.length > 0 || panel) && (
        <SplitView panel={panel}>
          {users.length > 0 && (
            <AtlasGrid<User>
              testId="AdminUsersGrid-container"
              label="Users"
              height={460}
              rowData={users}
              columnDefs={columnDefs}
              getRowId={(p) => p.data.id}
              onRowClicked={(e) => {
                if (e.data && !(e.event?.target as HTMLElement | null)?.closest('a')) navigate(`/admin/users/${e.data.id}`);
              }}
            />
          )}
        </SplitView>
      )}
    </>
  );
});
