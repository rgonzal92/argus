import { observer } from 'mobx-react-lite';
import { Button, Dialog, DialogActions, DialogContent, DialogContentText, DialogTitle } from '@mui/material';
import { moduleDefinition } from '@atlas/module-manager';
import { shell } from './ShellStore';

/** Opens when the org is switched while a module holds unsaved edits (`blockClose`). */
export const UnsavedChangesDialog = observer(function UnsavedChangesDialog() {
  const target = shell.organizations.find((o) => o.id === shell.pendingOrgId);
  return (
    <Dialog
      open={!!shell.pendingOrgId}
      onClose={() => shell.stay()}
      aria-labelledby="UnsavedChangesDialog-title"
      slotProps={{ paper: { 'data-testid': 'UnsavedChangesDialog-container' } as object }}
    >
      <DialogTitle id="UnsavedChangesDialog-title">Discard unsaved changes?</DialogTitle>
      <DialogContent>
        <DialogContentText>Switching to {target?.name ?? 'another organization'} discards your unsaved edits:</DialogContentText>
        <ul>
          {shell.tracker.reasons.map((r) => (
            <li key={r.moduleId}>
              {r.reason ?? 'Unsaved changes'} ({moduleDefinition(r.moduleId).label})
            </li>
          ))}
        </ul>
      </DialogContent>
      <DialogActions>
        <Button data-testid="UnsavedChangesDialog-stay-button" onClick={() => shell.stay()} autoFocus>
          Stay
        </Button>
        <Button data-testid="UnsavedChangesDialog-discard-button" color="error" onClick={() => shell.discard()}>
          Discard
        </Button>
      </DialogActions>
    </Dialog>
  );
});
