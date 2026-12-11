import { DataTable, PermissionButton, SelectField } from '@atlas/components';
import CloseIcon from '@mui/icons-material/Close';
import { Box, Chip, Drawer, IconButton, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect, useMemo, useState } from 'react';
import { useCapabilities } from '../auth/useCapabilities';
import { CommandHistoryDocument } from '../graphql/documents';
import { useCommandHistoryQuery, useCommandUpdatedSubscription, useGroupsQuery, useSendCommandMutation } from '../graphql/hooks';
import type { Command, Group, Unit } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';
import { useRunAction } from '../ui/useRunAction';

/** What the queue can send: one-shot commands and toggles (a command plus a value). */
const COMMANDS: { id: string; label: string; command: string; value?: string }[] = [
  { id: 'restart', label: 'Restart (one-shot)', command: 'Restart' },
  { id: 'selftest', label: 'Run self test (one-shot)', command: 'Run self test' },
  { id: 'clock', label: 'Sync clock (one-shot)', command: 'Sync clock' },
  { id: 'firmware', label: 'Firmware update (one-shot)', command: 'Firmware update' },
  { id: 'mode-auto', label: 'Set mode: Auto (toggle)', command: 'Set mode', value: 'Auto' },
  { id: 'mode-eco', label: 'Set mode: Eco (toggle)', command: 'Set mode', value: 'Eco' },
  { id: 'mode-off', label: 'Set mode: Off (toggle)', command: 'Set mode', value: 'Off' },
  { id: 'eco-on', label: 'Eco mode on (toggle)', command: 'Eco mode', value: 'On' },
  { id: 'eco-off', label: 'Eco mode off (toggle)', command: 'Eco mode', value: 'Off' },
];

const LIVE_ONLY = 'live commands reach TEST-UNIT-01 only';

/** A group takes live commands when every unit in it does. */
function liveGroup(g: Group, units: Unit[]): boolean {
  return g.unitIds.length > 0 && g.unitIds.every((id) => units.find((u) => u.id === id)?.isLiveCommandTarget);
}

const QueuePanel = observer(function QueuePanel({ units, onClose }: { units: Unit[]; onClose: () => void }) {
  const { sessionStore } = useStores();
  const capabilities = useCapabilities();
  const organizationId = sessionStore.organizationId;
  const run = useRunAction();
  const history = useCommandHistoryQuery({ variables: { organizationId } });
  const groups = useGroupsQuery({ variables: { organizationId } });
  const [sendCommand] = useSendCommandMutation();
  useCommandUpdatedSubscription({
    variables: { organizationId },
    onData: ({ client, data }) => {
      const cmd = data.data?.commandUpdated;
      if (!cmd) return;
      client.cache.updateQuery({ query: CommandHistoryDocument, variables: { organizationId } }, (prev) =>
        prev && !prev.commandHistory.some((c) => c.id === cmd.id) ? { commandHistory: [cmd, ...prev.commandHistory] } : prev,
      );
    },
  });

  const [entityType, setEntityType] = useState<'Unit' | 'Group'>('Unit');
  const [targetId, setTargetId] = useState('');
  const [commandId, setCommandId] = useState(COMMANDS[0].id);
  const [doneOnly, setDoneOnly] = useState(true);

  const targets = useMemo(() => {
    if (entityType === 'Unit') {
      return units.map((u) => ({
        value: u.id,
        label: u.isLiveCommandTarget ? `${u.name} (${u.id})` : `${u.name}: not available, ${LIVE_ONLY}`,
        disabled: !u.isLiveCommandTarget,
      }));
    }
    return (groups.data?.groups ?? []).map((g) => {
      const ok = liveGroup(g, units);
      return { value: g.id, label: ok ? g.name : `${g.name}: not available, ${LIVE_ONLY}`, disabled: !ok };
    });
  }, [entityType, units, groups.data]);
  useEffect(() => {
    if (!targets.some((t) => t.value === targetId && !t.disabled)) setTargetId(targets.find((t) => !t.disabled)?.value ?? '');
  }, [targets, targetId]);

  const send = () => {
    const c = COMMANDS.find((x) => x.id === commandId) ?? COMMANDS[0];
    return run(
      () =>
        sendCommand({
          variables: { input: { organizationId, entityType, targetId, command: c.command, value: c.value ?? null } },
          update: (cache, { data }) => {
            const cmd = data?.sendCommand;
            if (!cmd) return;
            cache.updateQuery({ query: CommandHistoryDocument, variables: { organizationId } }, (prev) =>
              prev && !prev.commandHistory.some((x) => x.id === cmd.id) ? { commandHistory: [cmd, ...prev.commandHistory] } : prev,
            );
          },
        }),
      `${c.command} queued`,
    );
  };

  const rows = [...(history.data?.commandHistory ?? [])]
    .filter((c) => !doneOnly || c.status === 'Done')
    .sort((a, b) => (a.sentAt < b.sentAt ? 1 : a.sentAt > b.sentAt ? -1 : 0));
  const targetName = (c: Command) =>
    (c.entityType === 'Unit' ? units.find((u) => u.id === c.targetId)?.name : groups.data?.groups.find((g) => g.id === c.targetId)?.name) ??
    c.targetId;
  const noTarget = targets.every((t) => t.disabled);

  return (
    <Box sx={{ p: 2, display: 'flex', flexDirection: 'column', gap: 2 }}>
      <Box sx={{ display: 'flex', alignItems: 'center' }}>
        <Typography variant="h6" component="h2" sx={{ flex: 1 }} data-testid="CommandQueue-title-display">
          Command queue
        </Typography>
        <IconButton aria-label="Close command queue" onClick={onClose} data-testid="CommandQueue-close-button">
          <CloseIcon />
        </IconButton>
      </Box>
      <SelectField
        label="Send to"
        value={entityType}
        testId="CommandQueue-entityType-select"
        onChange={(v) => setEntityType(v === 'Group' ? 'Group' : 'Unit')}
        options={[
          { value: 'Unit', label: 'A unit' },
          { value: 'Group', label: 'A group' },
        ]}
      />
      <SelectField
        label={entityType === 'Unit' ? 'Unit' : 'Group'}
        value={targetId}
        onChange={setTargetId}
        testId="CommandQueue-target-select"
        helperText={`Only the live test hardware takes commands: ${LIVE_ONLY}.`}
        options={targetId ? targets : [{ value: '', label: 'No target can take live commands', disabled: true }, ...targets]}
      />
      <SelectField
        label="Command"
        value={commandId}
        onChange={setCommandId}
        testId="CommandQueue-command-select"
        options={COMMANDS.map((c) => ({ value: c.id, label: c.label }))}
      />
      <Box>
        <PermissionButton
          variant="contained"
          permission={{ allowed: capabilities.canSendCommands, reason: capabilities.readOnlyReason }}
          disabled={noTarget || !targetId}
          disabledReason="No target here takes live commands"
          onClick={send}
          data-testid="CommandQueue-send-button"
        >
          Send command
        </PermissionButton>
      </Box>
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
        <Typography variant="subtitle1" component="h3" sx={{ flex: 1 }}>
          History
        </Typography>
        <Chip
          label="Done only"
          clickable
          color={doneOnly ? 'primary' : 'default'}
          variant={doneOnly ? 'filled' : 'outlined'}
          aria-pressed={doneOnly}
          onClick={() => setDoneOnly((d) => !d)}
          data-testid="CommandQueue-filterDone-chip"
        />
      </Box>
      <DataTable<Command>
        testId="CommandQueue-history-table"
        caption="Sent commands"
        rows={rows}
        rowKey={(c) => c.id}
        emptyText={doneOnly ? 'No finished commands yet' : 'No commands sent yet'}
        columns={[
          { key: 'command', header: 'Command', render: (c) => (c.value ? `${c.command}: ${c.value}` : c.command) },
          { key: 'target', header: 'Target', render: targetName },
          {
            key: 'status',
            header: 'Status',
            render: (c) => (
              <span data-testid="CommandQueue-status-display" data-itemid={c.id} data-status={c.status}>
                {c.status}
              </span>
            ),
          },
          { key: 'sent', header: 'Sent', render: (c) => formatInOrg(c.sentAt, 'MM-DD HH:mm:ss') },
          { key: 'by', header: 'By', render: (c) => c.sentBy },
        ]}
      />
    </Box>
  );
});

/** The "Commands…" drawer (`CommandQueueSidebar-container`): send live commands and watch their history. */
export function CommandQueueSidebar({ open, onClose, units }: { open: boolean; onClose: () => void; units: Unit[] }) {
  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      slotProps={{
        paper: {
          role: 'dialog',
          'aria-label': 'Command queue',
          sx: { width: { xs: '100%', sm: 520 }, maxWidth: '100%' },
          ...{ 'data-testid': 'CommandQueueSidebar-container' },
        },
      }}
    >
      {open && <QueuePanel units={units} onClose={onClose} />}
    </Drawer>
  );
}
