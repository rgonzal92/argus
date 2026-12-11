import { Button, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle, TextField } from '@mui/material';
import { useEffect, useId, useState, type ReactNode } from 'react';
import { testIds } from './testids';

export interface ConfirmDialogProps {
  /** Test ids are `<name>Dialog-container` (the `role="dialog"` paper), `-title-display`, `-confirm-button`, `-cancel-button`. */
  name: string;
  open: boolean;
  title: string;
  children?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  onConfirm: () => void;
  onCancel: () => void;
  /** Disables the confirm button (e.g. the form inside is invalid). */
  confirmDisabled?: boolean;
  /** Disables confirm and shows `<name>Dialog-confirm-spinner` while a request runs. Leave unset to allow repeats. */
  busy?: boolean;
  /** Red confirm button. */
  danger?: boolean;
}

/** A plain confirmation dialog: title, body, Cancel and a confirm button. */
export function ConfirmDialog(props: ConfirmDialogProps) {
  const { name, open, title, children, confirmLabel = 'Confirm', cancelLabel = 'Cancel', onConfirm, onCancel } = props;
  const titleId = useId();
  return (
    <Dialog
      open={open}
      onClose={onCancel}
      aria-labelledby={titleId}
      fullWidth
      maxWidth="sm"
      slotProps={{ paper: testIds(`${name}Dialog-container`) }}
    >
      <DialogTitle id={titleId} data-testid={`${name}Dialog-title-display`}>
        {title}
      </DialogTitle>
      <DialogContent>{children}</DialogContent>
      <DialogActions sx={{ flexWrap: 'wrap', gap: 1 }}>
        <Button onClick={onCancel} data-testid={`${name}Dialog-cancel-button`}>
          {cancelLabel}
        </Button>
        <Button
          variant="contained"
          color={props.danger ? 'error' : 'primary'}
          onClick={onConfirm}
          disabled={props.confirmDisabled || props.busy}
          data-testid={`${name}Dialog-confirm-button`}
          startIcon={
            props.busy ? <CircularProgress size={16} aria-label="Working" data-testid={`${name}Dialog-confirm-spinner`} /> : undefined
          }
        >
          {confirmLabel}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

export interface DangerConfirmDialogProps extends Omit<ConfirmDialogProps, 'name' | 'confirmDisabled' | 'danger'> {
  /** Default "DangerConfirm" (`DangerConfirmDialog-container`). */
  name?: string;
  /** The exact text to type before confirm enables, e.g. `DECOMMISSION`. Input: `<name>Dialog-phrase-input`. */
  phrase: string;
}

/** A destructive confirmation: confirm stays disabled until the user types `phrase` exactly. */
export function DangerConfirmDialog({ name = 'DangerConfirm', phrase, children, ...rest }: DangerConfirmDialogProps) {
  const [typed, setTyped] = useState('');
  useEffect(() => {
    if (rest.open) setTyped('');
  }, [rest.open]);
  return (
    <ConfirmDialog {...rest} name={name} danger confirmDisabled={typed !== phrase}>
      {children}
      <TextField
        label={`Type ${phrase} to confirm`}
        value={typed}
        onChange={(e) => setTyped(e.target.value)}
        fullWidth
        margin="normal"
        autoComplete="off"
        slotProps={{ htmlInput: testIds(`${name}Dialog-phrase-input`) }}
      />
    </ConfirmDialog>
  );
}
