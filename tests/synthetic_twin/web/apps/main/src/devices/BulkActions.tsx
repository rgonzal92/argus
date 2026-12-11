import { ConfirmDialog, DangerConfirmDialog, PermissionButton, SelectField, type Permission } from '@atlas/components';
import { Typography } from '@mui/material';
import { useState } from 'react';
import { useBulkDecommissionUnitsMutation, useBulkUpdateUnitsMutation } from '../graphql/hooks';
import { useRunAction } from '../ui/useRunAction';

/** The modes a unit can be set to. */
export const UNIT_MODES = ['Auto', 'Comfort', 'Eco', 'Off'];

export interface BulkActionsProps {
  selectedIds: string[];
  permission: Permission;
  /** Called after an action succeeded (e.g. to clear the selection). */
  onDone: () => void;
}

/** Bulk "Set mode" (`ConfirmBulkActionDialog-container`) and "Decommission" (typed `DECOMMISSION`). */
export function BulkActions({ selectedIds, permission, onDone }: BulkActionsProps) {
  const [dialog, setDialog] = useState<'mode' | 'decommission' | null>(null);
  const [mode, setMode] = useState(UNIT_MODES[0]);
  const [bulkUpdate, update] = useBulkUpdateUnitsMutation();
  const [bulkDecommission, decommission] = useBulkDecommissionUnitsMutation();
  const run = useRunAction();
  const n = selectedIds.length;
  const units = `${n} ${n === 1 ? 'unit' : 'units'}`;

  const setModes = async () => {
    const ok = await run(() => bulkUpdate({ variables: { ids: selectedIds, mode } }), `Mode set to ${mode} on ${units}`);
    setDialog(null);
    if (ok) onDone();
  };
  const decommissionAll = async () => {
    const ok = await run(() => bulkDecommission({ variables: { ids: selectedIds } }), `${units} decommissioned`);
    setDialog(null);
    if (ok) onDone();
  };

  return (
    <>
      <PermissionButton
        size="small"
        variant="outlined"
        permission={permission}
        disabled={n === 0}
        disabledReason="Select units first"
        onClick={() => setDialog('mode')}
        data-testid="BulkActions-setMode-button"
      >
        Set mode
      </PermissionButton>
      <PermissionButton
        size="small"
        variant="outlined"
        color="error"
        permission={permission}
        disabled={n === 0}
        disabledReason="Select units first"
        onClick={() => setDialog('decommission')}
        data-testid="BulkActions-decommission-button"
      >
        Decommission
      </PermissionButton>
      <ConfirmDialog
        name="ConfirmBulkAction"
        open={dialog === 'mode'}
        title={`Set mode on ${units}`}
        confirmLabel="Set mode"
        busy={update.loading}
        onConfirm={setModes}
        onCancel={() => setDialog(null)}
      >
        <Typography sx={{ mb: 2 }}>The new mode applies to every selected unit at once.</Typography>
        <SelectField
          label="Mode"
          value={mode}
          onChange={setMode}
          testId="ConfirmBulkActionDialog-mode-select"
          options={UNIT_MODES.map((m) => ({ value: m, label: m }))}
        />
      </ConfirmDialog>
      <DangerConfirmDialog
        open={dialog === 'decommission'}
        title={`Decommission ${units}`}
        phrase="DECOMMISSION"
        confirmLabel="Decommission"
        busy={decommission.loading}
        onConfirm={decommissionAll}
        onCancel={() => setDialog(null)}
      >
        <Typography>Decommissioned units stop reporting and leave their groups. This cannot be undone here.</Typography>
      </DangerConfirmDialog>
    </>
  );
}
