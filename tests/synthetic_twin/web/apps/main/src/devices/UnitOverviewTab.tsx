import { ConfirmDialog, PermissionButton, formatDuration } from '@atlas/components';
import { Box, Paper, TextField, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
// @ts-expect-error The retired widget package is gone; the import stays on purpose as the web repo's one unresolved
// import (README "Code map"). Nothing uses the binding, so esbuild drops the import and Vite never resolves it.
import { RetiredThermostatWidget } from '@atlas/legacy/RetiredThermostatWidget';
import { useCapabilities } from '../auth/useCapabilities';
import { useCreateUnitCheckMutation } from '../graphql/hooks';
import type { Unit } from '../graphql/types';
import { formatInOrg } from '../time';
import { useRunAction } from '../ui/useRunAction';
import { UnitFacts } from './UnitFacts';

/** Type-only use of the retired widget, so the import reads as deliberate; erased at build time. */
export type RetiredWidget = typeof RetiredThermostatWidget;

/** Build `b` renames the button (README "Planted defects": locator heal). */
const SCHEDULE_CHECK_TESTID =
  window.__ATLAS__.build === 'b' ? 'UnitOverview-scheduleCheckAction-button' : 'UnitOverview-scheduleCheck-button';

/** The overview tab: unit facts and "Schedule check" (`ConfirmCheckDialog-container`). */
export const UnitOverviewTab = observer(function UnitOverviewTab({ unit }: { unit: Unit }) {
  const capabilities = useCapabilities();
  const run = useRunAction();
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState('Routine check');
  const [createUnitCheck] = useCreateUnitCheckMutation();

  // Planted defect: the confirm button stays enabled while the request runs, so a double click books two checks.
  const confirm = async () => {
    const res = await run(() => createUnitCheck({ variables: { input: { unitId: unit.id, note } } }), 'Check scheduled');
    if (res) setOpen(false);
  };

  return (
    <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'repeat(2, minmax(0, 1fr))' } }}>
      <Paper variant="outlined" sx={{ p: 2, minWidth: 0 }}>
        <Typography variant="subtitle1" component="h2" sx={{ mb: 1 }}>
          Unit
        </Typography>
        <UnitFacts
          testIdPrefix="UnitOverview"
          items={[
            { key: 'id', label: 'Unit id', value: unit.id },
            { key: 'model', label: 'Model', value: unit.model },
            { key: 'firmware', label: 'Firmware', value: unit.firmware },
            { key: 'zone', label: 'Zone', value: unit.zone },
            { key: 'mode', label: 'Mode', value: unit.mode },
            { key: 'override', label: 'Override', value: unit.override ?? 'None' },
            { key: 'liveTarget', label: 'Live commands', value: unit.isLiveCommandTarget ? 'Yes, test hardware' : 'No' },
          ]}
        />
      </Paper>
      <Paper variant="outlined" sx={{ p: 2, minWidth: 0 }}>
        <Typography variant="subtitle1" component="h2" sx={{ mb: 1 }}>
          Live
        </Typography>
        <UnitFacts
          testIdPrefix="UnitOverview"
          items={[
            { key: 'lastSeen', label: 'Last seen', value: formatInOrg(unit.lastSeenAt) },
            { key: 'uptime', label: 'Uptime', value: formatDuration(unit.uptimeSeconds) },
            { key: 'supply', label: 'Supply', value: `${unit.supplyTempC.toFixed(1)} °C` },
            { key: 'setpoint', label: 'Setpoint', value: `${unit.setpointC.toFixed(1)} °C` },
          ]}
        />
      </Paper>
      <Box>
        <PermissionButton
          variant="contained"
          permission={{ allowed: capabilities.canScheduleChecks, reason: capabilities.readOnlyReason }}
          onClick={() => setOpen(true)}
          data-testid={SCHEDULE_CHECK_TESTID}
        >
          Schedule check
        </PermissionButton>
      </Box>
      <ConfirmDialog
        name="ConfirmCheck"
        open={open}
        title={`Schedule a check of ${unit.name}`}
        confirmLabel="Schedule"
        onConfirm={confirm}
        onCancel={() => setOpen(false)}
      >
        <Typography sx={{ mb: 2 }}>A technician visit is booked for this unit.</Typography>
        <TextField
          label="Note"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          fullWidth
          slotProps={{ htmlInput: { 'data-testid': 'ConfirmCheckDialog-note-input', maxLength: 200 } }}
        />
      </ConfirmDialog>
    </Box>
  );
});
