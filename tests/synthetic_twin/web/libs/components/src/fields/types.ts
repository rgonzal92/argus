import type { Ref } from 'react';

/** Props every field shares. `testId` lands on the real `<input>` (or the repeated item for toggle fields). */
export interface FieldBase {
  label: string;
  testId: string;
  disabled?: boolean;
  /** An error message; shown instead of the helper text. */
  error?: string;
  helperText?: string;
  onBlur?: () => void;
  name?: string;
  inputRef?: Ref<HTMLInputElement>;
}
