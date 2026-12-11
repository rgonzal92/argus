import CheckIcon from '@mui/icons-material/Check';
import CloseIcon from '@mui/icons-material/Close';
import EditIcon from '@mui/icons-material/Edit';
import { Box, IconButton, TextField, Tooltip, Typography } from '@mui/material';
import { useState } from 'react';
import { testIds } from '../testids';

export interface InlineEditTextProps {
  label: string;
  value: string;
  /** Called with the new text on save (Enter or the check button); Escape or the cross cancels. */
  onChange: (value: string) => void;
  /** Test ids: `<prefix>-text-display`, `-edit-button`, `-text-input`, `-save-button`, `-cancel-button`. */
  testIdPrefix: string;
  disabled?: boolean;
  multiline?: boolean;
  /** Shown when the value is empty. */
  emptyText?: string;
}

/** Text that turns into an input in place when its edit button is clicked. */
export function InlineEditText({ label, value, onChange, testIdPrefix: p, disabled, multiline, emptyText = 'None' }: InlineEditTextProps) {
  const [draft, setDraft] = useState<string | null>(null);
  const save = () => {
    if (draft !== null) onChange(draft);
    setDraft(null);
  };
  if (draft === null) {
    return (
      <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1, minWidth: 0 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography variant="body2" color="text.secondary">
            {label}
          </Typography>
          <Typography data-testid={`${p}-text-display`} sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
            {value || emptyText}
          </Typography>
        </Box>
        <Tooltip title={`Edit ${label.toLowerCase()}`}>
          <span>
            <IconButton
              aria-label={`Edit ${label.toLowerCase()}`}
              disabled={disabled}
              onClick={() => setDraft(value)}
              data-testid={`${p}-edit-button`}
            >
              <EditIcon fontSize="small" />
            </IconButton>
          </span>
        </Tooltip>
      </Box>
    );
  }
  return (
    <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1 }}>
      <TextField
        label={label}
        value={draft}
        autoFocus
        fullWidth
        multiline={multiline}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') setDraft(null);
          if (e.key === 'Enter' && !(multiline && e.shiftKey)) {
            e.preventDefault();
            save();
          }
        }}
        slotProps={{ htmlInput: testIds(`${p}-text-input`) }}
      />
      <IconButton aria-label={`Save ${label.toLowerCase()}`} onClick={save} data-testid={`${p}-save-button`}>
        <CheckIcon />
      </IconButton>
      <IconButton aria-label={`Cancel editing ${label.toLowerCase()}`} onClick={() => setDraft(null)} data-testid={`${p}-cancel-button`}>
        <CloseIcon />
      </IconButton>
    </Box>
  );
}
