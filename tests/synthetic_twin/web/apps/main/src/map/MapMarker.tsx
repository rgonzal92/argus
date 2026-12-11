import type { CSSProperties } from 'react';
import type { Unit } from '../graphql/types';
import { STATUS_COLORS } from './mapLayers';

/** One unit marker (`MapPage-marker-button`, `data-itemid`): a round button in the unit's status colour. */
export function MapMarker({
  unit,
  selected,
  onSelect,
  style,
}: {
  unit: Unit;
  selected: boolean;
  onSelect: (unitId: string) => void;
  style?: CSSProperties;
}) {
  return (
    <button
      type="button"
      data-testid="MapPage-marker-button"
      data-itemid={unit.id}
      data-status={unit.status}
      aria-label={`${unit.name} (${unit.status})`}
      aria-pressed={selected}
      title={unit.name}
      onClick={(e) => {
        e.stopPropagation();
        onSelect(unit.id);
      }}
      style={{
        width: selected ? 24 : 18,
        height: selected ? 24 : 18,
        borderRadius: '50%',
        border: '2px solid #fff',
        outline: selected ? '3px solid #1d5fbf' : 'none',
        background: STATUS_COLORS[unit.status] ?? '#757575',
        boxShadow: '0 1px 4px rgba(0,0,0,0.4)',
        cursor: 'pointer',
        padding: 0,
        ...style,
      }}
    />
  );
}
