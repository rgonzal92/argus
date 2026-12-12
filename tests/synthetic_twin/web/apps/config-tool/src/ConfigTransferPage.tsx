import { useEffect, useState, type FormEvent } from 'react';
import { observer } from 'mobx-react-lite';
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
} from '@mui/material';
import DeleteOutline from '@mui/icons-material/DeleteOutline';
import type { ConfigTransfer } from './api';
import { bridge } from './bridge';
import { presetStore } from './stores/PresetStore';
import { transferStore } from './stores/TransferStore';
import { formatInZone, PageTitle, ReadonlyTooltip } from './ui';

function DeleteTransferDialog({ transfer, onClose }: { transfer: ConfigTransfer | null; onClose: () => void }) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => setError(null), [transfer]);
  const confirm = async () => {
    if (!transfer) return;
    setBusy(true);
    try {
      await transferStore.remove(transfer.id);
      onClose();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog
      open={!!transfer}
      onClose={onClose}
      aria-labelledby="DeleteTransferDialog-title"
      slotProps={{ paper: { 'data-testid': 'DeleteTransferDialog-container' } as object }}
    >
      <DialogTitle id="DeleteTransferDialog-title">Delete transfer?</DialogTitle>
      <DialogContent>
        <DialogContentText>Delete &ldquo;{transfer?.name}&rdquo;? This cannot be undone.</DialogContentText>
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button data-testid="DeleteTransferDialog-cancel-button" onClick={onClose}>
          Cancel
        </Button>
        <Button data-testid="DeleteTransferDialog-confirm-button" color="error" disabled={busy} onClick={() => void confirm()}>
          Delete
        </Button>
      </DialogActions>
    </Dialog>
  );
}

const CreateTransferDialog = observer(function CreateTransferDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [name, setName] = useState('');
  const [presetId, setPresetId] = useState('');
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!open) return;
    setName('');
    setError(null);
    if (presetStore.presets.length === 0) void presetStore.load();
  }, [open]);
  const preset = presetId || presetStore.presets[0]?.id || '';
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !preset || !bridge.organizationId) return;
    try {
      await transferStore.create({ organizationId: bridge.organizationId, name: name.trim(), presetId: preset });
      onClose();
    } catch (err) {
      setError((err as Error).message);
    }
  };
  return (
    <Dialog
      open={open}
      onClose={onClose}
      aria-labelledby="CreateTransferDialog-title"
      slotProps={{ paper: { 'data-testid': 'CreateTransferDialog-container', component: 'form', onSubmit: submit } as object }}
    >
      <DialogTitle id="CreateTransferDialog-title">New config transfer</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1, minWidth: { sm: 360 } }}>
          <TextField
            label="Name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            required
            slotProps={{ htmlInput: { 'data-testid': 'CreateTransferDialog-name-input' } }}
          />
          <TextField
            select
            label="Preset"
            value={preset}
            onChange={(e) => setPresetId(e.target.value)}
            slotProps={{ select: { native: true }, htmlInput: { 'data-testid': 'CreateTransferDialog-preset-select' } }}
          >
            {presetStore.presets.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </TextField>
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button data-testid="CreateTransferDialog-cancel-button" onClick={onClose}>
          Cancel
        </Button>
        <Button type="submit" variant="contained" data-testid="CreateTransferDialog-submit-button" disabled={!name.trim()}>
          Create
        </Button>
      </DialogActions>
    </Dialog>
  );
});

export const ConfigTransferPage = observer(function ConfigTransferPage() {
  const [deleting, setDeleting] = useState<ConfigTransfer | null>(null);
  const [creating, setCreating] = useState(false);
  useEffect(() => {
    void transferStore.load();
  }, []);
  const readonly = !bridge.isAdmin;
  const rows = transferStore.forOrganization(bridge.organizationId);
  return (
    <Box sx={{ p: 2 }}>
      <PageTitle>Config transfers</PageTitle>
      <Stack direction="row" sx={{ mb: 2, flexWrap: 'wrap', gap: 1 }}>
        <ReadonlyTooltip readonly={readonly}>
          <Button variant="contained" disabled={readonly} data-testid="ConfigTransfer-create-button" onClick={() => setCreating(true)}>
            New transfer
          </Button>
        </ReadonlyTooltip>
      </Stack>
      {transferStore.error && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {transferStore.error}
        </Alert>
      )}
      <TableContainer sx={{ overflowX: 'auto' }}>
        <Table size="small" data-testid="ConfigTransfer-list-table">
          <TableHead>
            <TableRow>
              <TableCell>Name</TableCell>
              <TableCell>Preset</TableCell>
              <TableCell>Units</TableCell>
              <TableCell>Status</TableCell>
              <TableCell>Created</TableCell>
              <TableCell>Actions</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((t) => (
              <TableRow key={t.id} data-testid="ConfigTransfer-row" data-itemid={t.id}>
                <TableCell>{t.name}</TableCell>
                <TableCell>{t.presetId}</TableCell>
                <TableCell>{[t.sourceUnitId, (t.targetUnitIds ?? []).join(', ')].filter(Boolean).join(' to ')}</TableCell>
                <TableCell>{t.status}</TableCell>
                <TableCell>{formatInZone(t.createdAt, bridge.timezone)}</TableCell>
                <TableCell>
                  <ReadonlyTooltip readonly={readonly}>
                    <IconButton
                      size="small"
                      aria-label={`Delete ${t.name}`}
                      data-testid="ConfigTransfer-delete-button"
                      data-itemid={t.id}
                      disabled={readonly}
                      onClick={() => setDeleting(t)}
                    >
                      <DeleteOutline fontSize="small" />
                    </IconButton>
                  </ReadonlyTooltip>
                </TableCell>
              </TableRow>
            ))}
            {!transferStore.loading && rows.length === 0 && (
              <TableRow>
                <TableCell colSpan={6}>No config transfers for this organization.</TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </TableContainer>
      <DeleteTransferDialog transfer={deleting} onClose={() => setDeleting(null)} />
      <CreateTransferDialog open={creating} onClose={() => setCreating(false)} />
    </Box>
  );
});
