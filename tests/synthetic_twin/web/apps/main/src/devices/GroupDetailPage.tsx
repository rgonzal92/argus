import {
  DataTable,
  EmptyState,
  LoadingSpinner,
  PageTitle,
  PermissionButton,
  StatusChip,
  TabBar,
  ToggleItemsField,
} from '@atlas/components';
import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import { Box, Button, Link, Paper } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect, useState } from 'react';
import { Link as RouterLink, useNavigate, useParams } from 'react-router-dom';
import { useCapabilities } from '../auth/useCapabilities';
import { useWindowTitle } from '../bridge/shell';
import { useGroupDetailQuery, useUnitsQuery, useUpdateGroupModeMutation } from '../graphql/hooks';
import type { Unit } from '../graphql/types';
import { NotFoundPage } from '../misc/NotFoundPage';
import { useRunAction } from '../ui/useRunAction';
import { GROUP_MODES } from './CreateGroupDialog';
import { UnitFacts } from './UnitFacts';

const TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'units', label: 'Units' },
  { id: 'settings', label: 'Settings' },
];

/** `/devices/groups/:groupId/:tabId`: tabs overview, units, settings (mode Auto / Manual / Off). */
export const GroupDetailPage = observer(function GroupDetailPage() {
  const { groupId = '', tabId = 'overview' } = useParams();
  const navigate = useNavigate();
  const capabilities = useCapabilities();
  const run = useRunAction();
  const { data, loading } = useGroupDetailQuery({ variables: { id: groupId } });
  const group = data?.group ?? null;
  const units = useUnitsQuery({ variables: { organizationId: group?.organizationId ?? '' }, skip: !group });
  const [updateGroupMode, update] = useUpdateGroupModeMutation();
  const [mode, setMode] = useState('');
  useEffect(() => {
    if (group) setMode(group.mode);
  }, [group?.id, group?.mode]); // eslint-disable-line react-hooks/exhaustive-deps
  useWindowTitle(group ? `${group.name}: ${TABS.find((t) => t.id === tabId)?.label ?? 'Group'}` : 'Group');

  if (!TABS.some((t) => t.id === tabId)) return <NotFoundPage />;
  if (!group) {
    if (loading) return <LoadingSpinner name="GroupDetail" label="Loading group" />;
    return (
      <Box>
        <PageTitle title="Group not found" />
        <EmptyState
          testId="GroupDetail-notFound-container"
          title={`There is no group ${groupId}.`}
          action={
            <Button component={RouterLink} to="/devices/groups" variant="outlined">
              All groups
            </Button>
          }
        />
      </Box>
    );
  }
  const members: Unit[] = (units.data?.units ?? []).filter((u) => group.unitIds.includes(u.id));
  return (
    <Box data-testid="GroupDetail-container" data-itemid={group.id}>
      <Button
        component={RouterLink}
        to="/devices/groups"
        size="small"
        startIcon={<ArrowBackIcon />}
        sx={{ mb: 1 }}
        data-testid="GroupDetail-back-link"
      >
        All groups
      </Button>
      <PageTitle title={group.name} />
      <TabBar
        name="GroupDetail"
        label="Group sections"
        tabs={TABS}
        value={tabId}
        onChange={(t) => navigate(`/devices/groups/${group.id}/${t}`)}
      />
      {tabId === 'overview' && (
        <Paper variant="outlined" sx={{ p: 2, maxWidth: 560 }}>
          <UnitFacts
            testIdPrefix="GroupOverview"
            items={[
              { key: 'id', label: 'Group id', value: group.id },
              { key: 'mode', label: 'Mode', value: group.mode },
              { key: 'unitCount', label: 'Units', value: group.unitCount },
            ]}
          />
        </Paper>
      )}
      {tabId === 'units' && (
        <DataTable<Unit>
          testId="GroupUnits-list-table"
          caption={`Units in ${group.name}`}
          rows={members}
          rowKey={(u) => u.id}
          emptyText={units.loading ? 'Loading' : 'No units in this group'}
          columns={[
            {
              key: 'name',
              header: 'Unit',
              render: (u) => (
                <Link component={RouterLink} to={`/devices/units/${u.id}/overview`} data-testid="GroupUnits-unit-link" data-itemid={u.id}>
                  {u.name}
                </Link>
              ),
            },
            { key: 'status', header: 'Status', render: (u) => <StatusChip status={u.status} itemId={u.id} /> },
            { key: 'zone', header: 'Zone', render: (u) => u.zone },
            { key: 'mode', header: 'Mode', render: (u) => u.mode },
          ]}
        />
      )}
      {tabId === 'settings' && (
        <Paper variant="outlined" sx={{ p: 2, display: 'grid', gap: 2, maxWidth: 560, gridTemplateColumns: 'minmax(0, 1fr)' }}>
          <ToggleItemsField
            label="Mode"
            testId="GroupSettings-mode-toggle"
            items={GROUP_MODES}
            exclusive
            value={[mode]}
            onChange={(v) => setMode(v[0] ?? mode)}
            disabled={!capabilities.canManageGroups}
          />
          <Box>
            <PermissionButton
              variant="contained"
              permission={{ allowed: capabilities.canManageGroups, reason: capabilities.readOnlyReason }}
              disabled={mode === group.mode || update.loading}
              disabledReason="Pick a different mode first"
              onClick={() => run(() => updateGroupMode({ variables: { id: group.id, mode } }), `Mode set to ${mode}`)}
              data-testid="GroupSettings-save-button"
            >
              Save mode
            </PermissionButton>
          </Box>
        </Paper>
      )}
    </Box>
  );
});
