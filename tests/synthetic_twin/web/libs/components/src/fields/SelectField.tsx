import { TextField } from '@mui/material';
import { testIds } from '../testids';
import type { FieldBase } from './types';

/** One `<option>`; a disabled one can carry its reason in the label. */
export interface SelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

export interface SelectFieldProps extends FieldBase {
  value: string;
  onChange: (value: string) => void;
  options: SelectOption[];
}

/** A labelled native `<select>` (`testId` on the `<select>`), so tests can pick options directly. */
export function SelectField({ value, onChange, options, label, testId, error, helperText, ...rest }: SelectFieldProps) {
  return (
    <TextField
      select
      label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      onBlur={rest.onBlur}
      name={rest.name}
      disabled={rest.disabled}
      error={Boolean(error)}
      helperText={error ?? helperText}
      fullWidth
      size="small"
      slotProps={{ select: { native: true }, htmlInput: testIds(testId), inputLabel: { shrink: true } }}
    >
      {options.map((o) => (
        <option key={o.value} value={o.value} disabled={o.disabled}>
          {o.label}
        </option>
      ))}
    </TextField>
  );
}
