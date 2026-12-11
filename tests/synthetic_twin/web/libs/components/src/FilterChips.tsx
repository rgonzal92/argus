import { Box, Button, Chip } from '@mui/material';

export interface FilterChipOption {
  id: string;
  label: string;
}

export interface FilterChipsProps {
  /** The `<part>` of the chip test id: `FilterChips-<name>-chip`. Default "status". */
  name?: string;
  options: FilterChipOption[];
  selected: string[];
  onToggle: (id: string) => void;
  /** Shows `FilterChips-reset-button` when given. */
  onReset?: () => void;
  /** Accessible name of the chip group. */
  label?: string;
}

/** Toggle chips (`FilterChips-<name>-chip`, `data-itemid`, `aria-pressed`) plus an optional reset button. */
export function FilterChips({ name = 'status', options, selected, onToggle, onReset, label = 'Filters' }: FilterChipsProps) {
  return (
    <Box role="group" aria-label={label} sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, alignItems: 'center' }}>
      {options.map((o) => {
        const on = selected.includes(o.id);
        return (
          <Chip
            key={o.id}
            label={o.label}
            clickable
            color={on ? 'primary' : 'default'}
            variant={on ? 'filled' : 'outlined'}
            aria-pressed={on}
            data-testid={`FilterChips-${name}-chip`}
            data-itemid={o.id}
            onClick={() => onToggle(o.id)}
          />
        );
      })}
      {onReset && (
        <Button size="small" onClick={onReset} data-testid="FilterChips-reset-button">
          Reset filters
        </Button>
      )}
    </Box>
  );
}
