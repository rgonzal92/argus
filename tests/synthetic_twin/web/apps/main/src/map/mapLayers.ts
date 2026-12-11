import type { Unit } from '../graphql/types';

/** The map's layer toggles: one per unit status (markers) and the point layer under them. */
export const MAP_LAYERS = [
  { id: 'online', label: 'Online units' },
  { id: 'offline', label: 'Offline units' },
  { id: 'fault', label: 'Fault units' },
  { id: 'points', label: 'Coverage points' },
] as const;
export type MapLayerId = (typeof MAP_LAYERS)[number]['id'];

/** Marker colours by status. */
export const STATUS_COLORS: Record<string, string> = { Online: '#2e7d32', Offline: '#757575', Fault: '#c62828' };

/** What both map renderers take. */
export interface MapViewProps {
  /** Every unit of the org (sets the view). */
  units: Unit[];
  /** The units whose markers show. */
  shownUnits: Unit[];
  showPoints: boolean;
  selectedId: string | null;
  onSelect: (unitId: string) => void;
}

/** The units' bounding box as [[west, south], [east, north]], padded so no marker sits on the edge. */
export function boundsOf(units: Unit[]): [[number, number], [number, number]] {
  const lngs = units.map((u) => u.lng);
  const lats = units.map((u) => u.lat);
  const pad = 0.0015;
  return [
    [Math.min(...lngs) - pad, Math.min(...lats) - pad],
    [Math.max(...lngs) + pad, Math.max(...lats) + pad],
  ];
}
