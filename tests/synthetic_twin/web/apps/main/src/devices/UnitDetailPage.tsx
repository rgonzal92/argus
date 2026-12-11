import { EmptyState, LoadingSpinner, PageTitle, StatusChip, TabBar } from '@atlas/components';
import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import OpenInNewIcon from '@mui/icons-material/OpenInNew';
import { Box, Button } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { Link as RouterLink, useNavigate, useParams } from 'react-router-dom';
import { detachUnit, useWindowTitle } from '../bridge/shell';
import { useUnitDetailQuery, useUnitStatusUpdatedSubscription } from '../graphql/hooks';
import { NotFoundPage } from '../misc/NotFoundPage';
import { useStores } from '../stores/useStores';
import { RemotePanelTab } from './RemotePanelTab';
import { UnitOverviewTab } from './UnitOverviewTab';
import { UnitReportsTab } from './UnitReportsTab';
import { UnitSettingsTab } from './UnitSettingsTab';

const TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'settings', label: 'Settings' },
  { id: 'panel', label: 'Remote panel' },
  { id: 'reports', label: 'Reports' },
];

/**
 * `/devices/units/:unitId/:tabId`, and `/detached/devices/:deviceId/:tabId` (`detached`: no back link, no detach
 * button). Tabs: overview, settings, panel, reports.
 */
export const UnitDetailPage = observer(function UnitDetailPage({ detached = false }: { detached?: boolean }) {
  const params = useParams();
  const unitId = params.unitId ?? params.deviceId ?? '';
  const tabId = params.tabId ?? 'overview';
  const navigate = useNavigate();
  const { sessionStore } = useStores();
  const { data, loading } = useUnitDetailQuery({ variables: { id: unitId } });
  const unit = data?.unit ?? null;
  useUnitStatusUpdatedSubscription({ variables: { organizationId: unit?.organizationId ?? sessionStore.organizationId } });
  useWindowTitle(unit ? `${unit.name}: ${TABS.find((t) => t.id === tabId)?.label ?? 'Unit'}` : 'Unit');

  if (!TABS.some((t) => t.id === tabId)) return <NotFoundPage />;
  if (!unit) {
    if (loading) return <LoadingSpinner name="UnitDetail" label="Loading unit" />;
    return (
      <Box>
        <PageTitle title="Unit not found" />
        <EmptyState
          testId="UnitDetail-notFound-container"
          title={`There is no unit ${unitId}.`}
          action={
            <Button component={RouterLink} to="/devices/units" variant="outlined">
              All units
            </Button>
          }
        />
      </Box>
    );
  }
  const base = detached ? `/detached/devices/${unit.id}` : `/devices/units/${unit.id}`;
  return (
    <Box data-testid="UnitDetail-container" data-itemid={unit.id}>
      {!detached && (
        <Button
          component={RouterLink}
          to="/devices/units"
          size="small"
          startIcon={<ArrowBackIcon />}
          sx={{ mb: 1 }}
          data-testid="UnitDetail-back-link"
        >
          All units
        </Button>
      )}
      <PageTitle
        title={unit.name}
        actions={
          <>
            <StatusChip status={unit.status} itemId={unit.id} />
            {!detached && (
              <Button
                size="small"
                variant="outlined"
                startIcon={<OpenInNewIcon />}
                onClick={() => detachUnit(unit.id, tabId)}
                data-testid="UnitDetail-detach-button"
              >
                Detach
              </Button>
            )}
          </>
        }
      />
      <TabBar name="UnitDetail" label="Unit sections" tabs={TABS} value={tabId} onChange={(t) => navigate(`${base}/${t}`)} />
      {tabId === 'overview' && <UnitOverviewTab unit={unit} />}
      {tabId === 'settings' && <UnitSettingsTab unit={unit} />}
      {tabId === 'panel' && <RemotePanelTab unit={unit} />}
      {tabId === 'reports' && <UnitReportsTab unit={unit} />}
    </Box>
  );
});
