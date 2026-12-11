import { DataTable, EmptyState, LoadingSpinner, PageTitle, PermissionButton, formatInZone } from '@atlas/components';
import { postToShell } from '@atlas/module-messaging';
import { Chip } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { useCapabilities } from '../auth/useCapabilities';
import { useWindowTitle } from '../bridge/shell';
import { useSystemOrganizationsQuery } from '../graphql/hooks';
import type { Organization } from '../graphql/types';
import { useStores } from '../stores/useStores';

/** `/system/organizations`: every tenant with its time zone; "Switch to" asks the shell to change the active org. */
export const SystemOrganizationsPage = observer(function SystemOrganizationsPage() {
  useWindowTitle('Organizations');
  const { sessionStore } = useStores();
  const capabilities = useCapabilities();
  const { data, loading } = useSystemOrganizationsQuery();
  const orgs = data?.systemOrganizations ?? [];
  // One clock reading per visit: the "local time" column does not tick.
  const [now] = useState(() => new Date().toISOString());

  const switchTo = (org: Organization) => {
    if (window.parent === window)
      sessionStore.setOrganization(org.id, org.timezone); // opened alone: no shell to ask
    else postToShell('main', { type: 'organizationSwitch', organizationId: org.id });
  };

  return (
    <>
      <PageTitle title="Organizations" totalCount={orgs.length} />
      {loading && orgs.length === 0 && <LoadingSpinner name="SystemOrganizations" label="Loading organizations" />}
      {!loading && orgs.length === 0 && <EmptyState testId="SystemOrganizations-empty-container" title="No organizations yet." />}
      {orgs.length > 0 && (
        <DataTable<Organization>
          testId="SystemOrganizations-list-table"
          caption="Organizations"
          rows={orgs}
          rowKey={(o) => o.id}
          columns={[
            {
              key: 'name',
              header: 'Name',
              render: (o) => (
                <>
                  {o.name}
                  {o.id === sessionStore.organizationId && (
                    <Chip
                      size="small"
                      color="primary"
                      label="Active"
                      sx={{ ml: 1 }}
                      data-testid="SystemOrganizations-active-chip"
                      data-itemid={o.id}
                    />
                  )}
                </>
              ),
            },
            { key: 'id', header: 'Id', render: (o) => o.id },
            { key: 'timezone', header: 'Time zone', render: (o) => `${o.timezone} (${o.shortZone})` },
            { key: 'localTime', header: 'Local time', render: (o) => formatInZone(now, o.timezone, 'ddd HH:mm') },
            { key: 'contact', header: 'Contact', render: (o) => o.contactEmail },
            { key: 'alarmDelay', header: 'Alarm delay', render: (o) => `${o.alarmDelayMinutes} min` },
            {
              key: 'switch',
              header: 'Switch',
              render: (o) => (
                <PermissionButton
                  size="small"
                  variant="outlined"
                  permission={{ allowed: capabilities.canAdminister, reason: capabilities.readOnlyReason }}
                  disabled={o.id === sessionStore.organizationId}
                  disabledReason="This is the active organization"
                  onClick={() => switchTo(o)}
                  aria-label={`Switch to ${o.name}`}
                  data-testid="SystemOrganizations-switch-button"
                  data-itemid={o.id}
                >
                  Switch to
                </PermissionButton>
              ),
            },
          ]}
        />
      )}
    </>
  );
});
