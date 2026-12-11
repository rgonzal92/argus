import { TextField } from '@mui/material';
import { useState } from 'react';
import { DURATION_PATTERN } from '../time';
import { testIds } from '../testids';
import type { FieldBase } from './types';

export interface DurationFieldProps extends FieldBase {
  /** `hh:mm:ss`. */
  value: string;
  onChange: (value: string) => void;
}

/** An `hh:mm:ss` input; flags a malformed value once the user leaves the field. */
export function DurationField({ value, onChange, label, testId, error, helperText, ...rest }: DurationFieldProps) {
  const [touched, setTouched] = useState(false);
  const bad = touched && !DURATION_PATTERN.test(value);
  const message = error ?? (bad ? 'Use hh:mm:ss, for example 00:05:00' : (helperText ?? 'hh:mm:ss'));
  return (
    <TextField
      label={label}
      value={value}
      placeholder="hh:mm:ss"
      onChange={(e) => onChange(e.target.value)}
      onBlur={() => {
        setTouched(true);
        rest.onBlur?.();
      }}
      name={rest.name}
      inputRef={rest.inputRef}
      disabled={rest.disabled}
      error={Boolean(error) || bad}
      helperText={message}
      fullWidth
      slotProps={{ htmlInput: { ...testIds(testId), inputMode: 'numeric', pattern: '\\d{2,}:[0-5]\\d:[0-5]\\d' } }}
    />
  );
}
