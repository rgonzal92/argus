import { TextField } from '@mui/material';
import { testIds } from '../testids';
import type { FieldBase } from './types';

export interface NumberFieldProps extends FieldBase {
  value: number | null;
  /** null when the box is empty or not a number. */
  onChange: (value: number | null) => void;
  min?: number;
  max?: number;
  step?: number;
  /** e.g. "m³/h", shown after the range in the helper text. */
  unit?: string;
}

/** A number input with native `min`/`max`/`step`; the helper text shows the allowed range. */
export function NumberField({ value, onChange, min, max, step = 1, unit, label, testId, error, helperText, ...rest }: NumberFieldProps) {
  const range = min !== undefined && max !== undefined ? `${min} to ${max}${unit ? ` ${unit}` : ''}` : (unit ?? '');
  return (
    <TextField
      type="number"
      label={label}
      value={value === null || !Number.isFinite(value) ? '' : value}
      onChange={(e) => {
        const n = e.target.value === '' ? null : Number(e.target.value);
        onChange(n === null || Number.isFinite(n) ? n : null);
      }}
      onBlur={rest.onBlur}
      name={rest.name}
      inputRef={rest.inputRef}
      disabled={rest.disabled}
      error={Boolean(error)}
      helperText={error ?? helperText ?? range}
      fullWidth
      slotProps={{ htmlInput: { ...testIds(testId), min, max, step, inputMode: 'numeric' } }}
    />
  );
}
