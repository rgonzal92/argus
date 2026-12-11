import SearchIcon from '@mui/icons-material/Search';
import { InputAdornment, TextField } from '@mui/material';

export interface SearchFieldProps {
  value: string;
  onChange: (value: string) => void;
  /** The accessible name, also the placeholder. Default "Search". */
  label?: string;
  testId?: string;
}

/** A search box (`SearchField-search-input` on the `<input>`, labelled by `aria-label`). */
export function SearchField({ value, onChange, label = 'Search', testId = 'SearchField-search-input' }: SearchFieldProps) {
  return (
    <TextField
      size="small"
      type="search"
      value={value}
      placeholder={label}
      onChange={(e) => onChange(e.target.value)}
      sx={{ minWidth: 0, width: { xs: '100%', sm: 260 } }}
      slotProps={{
        htmlInput: { 'aria-label': label, 'data-testid': testId },
        input: {
          startAdornment: (
            <InputAdornment position="start">
              <SearchIcon fontSize="small" />
            </InputAdornment>
          ),
        },
      }}
    />
  );
}
