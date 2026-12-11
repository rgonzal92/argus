import { Autocomplete, TextField } from '@mui/material';
import type { FieldBase } from './types';
import type { FieldOption } from './ToggleItemsField';

export interface ChipMultiSelectProps extends FieldBase {
  options: FieldOption[];
  /** Selected option ids. */
  value: string[];
  onChange: (value: string[]) => void;
  placeholder?: string;
}

/** A multi-select Autocomplete showing picks as chips; options are `role="option"` with `data-itemid`. */
export function ChipMultiSelect({
  options,
  value,
  onChange,
  label,
  testId,
  error,
  helperText,
  placeholder,
  ...rest
}: ChipMultiSelectProps) {
  const selected = value.map((id) => options.find((o) => o.id === id) ?? { id, label: id });
  return (
    <Autocomplete
      multiple
      fullWidth
      options={options}
      value={selected}
      disabled={rest.disabled}
      filterSelectedOptions
      getOptionLabel={(o) => o.label}
      isOptionEqualToValue={(a, b) => a.id === b.id}
      onChange={(_, v) => onChange(v.map((o) => o.id))}
      onBlur={rest.onBlur}
      renderOption={(props, o) => {
        const { key, ...li } = props as typeof props & { key: string };
        return (
          <li key={key} {...li} data-itemid={o.id}>
            {o.label}
          </li>
        );
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          label={label}
          name={rest.name}
          inputRef={rest.inputRef}
          placeholder={value.length ? undefined : placeholder}
          error={Boolean(error)}
          helperText={error ?? helperText}
          inputProps={{ ...params.inputProps, 'data-testid': testId }}
        />
      )}
    />
  );
}
