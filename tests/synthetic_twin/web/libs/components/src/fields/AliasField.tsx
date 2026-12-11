import { TextField } from '@mui/material';
import { testIds } from '../testids';
import type { FieldBase } from './types';

/** The longest alias a unit's display shows. */
export const ALIAS_MAX = 12;

export interface AliasFieldProps extends FieldBase {
  value: string;
  onChange: (value: string) => void;
  max?: number;
}

/** A short alias input: counts characters and, past `max`, shows how the alias will be cut. */
export function AliasField({ value, onChange, max = ALIAS_MAX, label, testId, error, helperText, ...rest }: AliasFieldProps) {
  const over = value.length > max;
  const counter = `${value.length}/${max}`;
  const help =
    error ?? (over ? `Too long (${counter}): shows as "${value.slice(0, max)}…"` : helperText ? `${helperText} (${counter})` : counter);
  return (
    <TextField
      label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      onBlur={rest.onBlur}
      name={rest.name}
      inputRef={rest.inputRef}
      disabled={rest.disabled}
      error={Boolean(error) || over}
      helperText={help}
      fullWidth
      slotProps={{ htmlInput: testIds(testId) }}
    />
  );
}
