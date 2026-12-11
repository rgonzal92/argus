import { Box, FormHelperText, Slider, Typography } from '@mui/material';
import { useId } from 'react';
import { testIds } from '../testids';
import type { FieldBase } from './types';

export interface SliderFieldProps extends FieldBase {
  value: number;
  onChange: (value: number) => void;
  min?: number;
  max?: number;
  step?: number;
  /** Appended to the shown value, e.g. "%". */
  unit?: string;
}

/** A labelled slider showing its current value; `testId` is on the range `<input>`. */
export function SliderField({
  value,
  onChange,
  min = 0,
  max = 100,
  step = 1,
  unit = '',
  label,
  testId,
  error,
  helperText,
  ...rest
}: SliderFieldProps) {
  const labelId = useId();
  return (
    <Box sx={{ px: 1 }}>
      <Typography id={labelId} variant="body2" color={rest.disabled ? 'text.disabled' : 'text.secondary'}>
        {label}: {value}
        {unit}
      </Typography>
      <Slider
        value={value}
        min={min}
        max={max}
        step={step}
        disabled={rest.disabled}
        name={rest.name}
        aria-labelledby={labelId}
        valueLabelDisplay="auto"
        onChange={(_, v) => onChange(Array.isArray(v) ? v[0] : v)}
        onBlur={rest.onBlur}
        slotProps={{ input: testIds(testId) }}
      />
      {(error || helperText) && <FormHelperText error={Boolean(error)}>{error ?? helperText}</FormHelperText>}
    </Box>
  );
}
