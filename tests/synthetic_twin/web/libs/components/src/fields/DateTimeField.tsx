import { LocalizationProvider } from '@mui/x-date-pickers/LocalizationProvider';
import { AdapterDayjs } from '@mui/x-date-pickers/AdapterDayjs';
import { DateTimePicker } from '@mui/x-date-pickers/DateTimePicker';
import type { ReactNode } from 'react';
import { dayjs } from '../time';
import { testIds } from '../testids';
import type { FieldBase } from './types';

/** The date-picker context every app mounts once (dayjs adapter, 24-hour clock). */
export function AtlasLocalizationProvider({ children }: { children: ReactNode }) {
  return <LocalizationProvider dateAdapter={AdapterDayjs}>{children}</LocalizationProvider>;
}

export interface DateTimeFieldProps extends FieldBase {
  /** An ISO-8601 UTC instant, or null. */
  value: string | null;
  onChange: (iso: string | null) => void;
  /** The IANA zone the user reads and types in: the active org's, never the browser's. */
  timezone: string;
}

/** A date and time picker that shows and edits an instant in the org's time zone. */
export function DateTimeField({ value, onChange, timezone, label, testId, error, helperText, ...rest }: DateTimeFieldProps) {
  const parsed = value ? dayjs.utc(value) : null;
  return (
    <DateTimePicker
      label={label}
      value={parsed && parsed.isValid() ? parsed.tz(timezone) : null}
      timezone={timezone}
      ampm={false}
      format="YYYY-MM-DD HH:mm"
      disabled={rest.disabled}
      inputRef={rest.inputRef}
      name={rest.name}
      onChange={(v) => onChange(v && v.isValid() ? v.toISOString() : null)}
      slotProps={{
        textField: {
          fullWidth: true,
          onBlur: rest.onBlur,
          error: Boolean(error),
          helperText: error ?? helperText ?? `Time zone: ${timezone}`,
          inputProps: testIds(testId),
        },
      }}
    />
  );
}
