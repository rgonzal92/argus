import { AtlasGrid, EmptyState, LoadingSpinner, PageTitle } from '@atlas/components';
import type { ColDef } from 'ag-grid-community';
import { observer } from 'mobx-react-lite';
import { useMemo } from 'react';
import { userColumns } from '../admin/AdminUsersPage';
import { useWindowTitle } from '../bridge/shell';
import { useSystemUsersQuery } from '../graphql/hooks';
import type { User } from '../graphql/types';
import { useStores } from '../stores/useStores';

/** `/system/users`: every user of every organization. */
export const SystemUsersPage = observer(function SystemUsersPage() {
  useWindowTitle('All users');
  const { sessionStore } = useStores();
  const { data, loading } = useSystemUsersQuery();
  const users = data?.systemUsers ?? [];
  const orgs = sessionStore.organizations;
  const columnDefs = useMemo(() => {
    const names = new Map(orgs.map((o) => [o.id, o.name]));
    const org: ColDef<User> = {
      field: 'organizationId',
      headerName: 'Organization',
      minWidth: 170,
      filter: 'agTextColumnFilter',
      valueFormatter: (p) => names.get(p.value) ?? p.value,
    };
    return userColumns([org], false);
  }, [orgs]);
  return (
    <>
      <PageTitle title="All users" totalCount={users.length} />
      {loading && users.length === 0 && <LoadingSpinner name="SystemUsers" label="Loading users" />}
      {!loading && users.length === 0 && <EmptyState testId="SystemUsers-empty-container" title="No users yet." />}
      {users.length > 0 && (
        <AtlasGrid<User>
          testId="SystemUsersGrid-container"
          label="All users"
          height={460}
          rowData={users}
          columnDefs={columnDefs}
          getRowId={(p) => p.data.id}
        />
      )}
    </>
  );
});
