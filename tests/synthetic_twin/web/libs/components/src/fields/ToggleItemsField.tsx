import { Box, FormHelperText, ToggleButton, ToggleButtonGroup, Typography } from '@mui/material';
import { useId } from 'react';
import type { FieldBase } from './types';

/** One choice of a toggle or chip field. */
export interface FieldOption {
  id: string;
  label: string;
}

export interface ToggleItemsFieldProps extends Omit<FieldBase, 'inputRef'> {
  items: FieldOption[];
  /** The ids switched on. With `exclusive`, at most one. */
  value: string[];
  onChange: (value: string[]) => void;
  /** One choice at a time (a segmented control); a click on the current one keeps it. */
  exclusive?: boolean;
}

/** A row of toggle buttons (`testId` on each button, `data-itemid` = item id, `aria-pressed`). */
export function ToggleItemsField({
  items,
  value,
  onChange,
  exclusive,
  label,
  testId,
  error,
  helperText,
  disabled,
  onBlur,
}: ToggleItemsFieldProps) {
  const labelId = useId();
  return (
    <Box>
      <Typography id={labelId} variant="body2" color={disabled ? 'text.disabled' : 'text.secondary'} sx={{ mb: 0.5 }}>
        {label}
      </Typography>
      <ToggleButtonGroup
        aria-labelledby={labelId}
        size="small"
        disabled={disabled}
        exclusive={exclusive}
        value={exclusive ? (value[0] ?? null) : value}
        onChange={(_, v: string | string[] | null) => {
          if (exclusive) {
            if (typeof v === 'string') onChange([v]);
          } else onChange(Array.isArray(v) ? v : []);
        }}
        onBlur={onBlur}
        sx={{ flexWrap: 'wrap' }}
      >
        {items.map((i) => (
          <ToggleButton key={i.id} value={i.id} data-testid={testId} data-itemid={i.id}>
            {i.label}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
      {(error || helperText) && <FormHelperText error={Boolean(error)}>{error ?? helperText}</FormHelperText>}
    </Box>
  );
}
