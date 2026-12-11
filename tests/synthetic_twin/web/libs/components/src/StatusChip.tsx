import { Chip } from '@mui/material';

/** A unit's live status. */
export type UnitStatusValue = 'Online' | 'Offline' | 'Fault';

const COLORS = { Online: 'success', Offline: 'default', Fault: 'error' } as const;

export interface StatusChipProps {
  status: UnitStatusValue | string;
  /** The id of the thing whose status this is (`data-itemid`). */
  itemId: string;
  /** Default `Status-chip`. */
  testId?: string;
}

/** A coloured status chip (`Status-chip`, `data-itemid`, `data-status`). */
export function StatusChip({ status, itemId, testId = 'Status-chip' }: StatusChipProps) {
  const color = COLORS[status as UnitStatusValue] ?? 'default';
  return <Chip size="small" label={status} color={color} data-testid={testId} data-itemid={itemId} data-status={status} />;
}
