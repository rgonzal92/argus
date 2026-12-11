import { StatusChip, dayjs, formatDuration } from '@atlas/components';
import AcUnitIcon from '@mui/icons-material/AcUnit';
import LocalFireDepartmentIcon from '@mui/icons-material/LocalFireDepartment';
import WaterDropIcon from '@mui/icons-material/WaterDrop';
import { Box, Chip, Link } from '@mui/material';
import type { ColDef, ICellRendererParams, IHeaderParams } from 'ag-grid-community';
import { useEffect, useRef, useState, type ElementType } from 'react';
import { Link as RouterLink } from 'react-router-dom';
import type { Unit } from '../graphql/types';
import { formatInOrg } from '../time';

/** The row checkbox (`UnitsGrid-row-checkbox`, `data-itemid`), in step with AG Grid's selection. */
function RowCheckbox({ node, data }: ICellRendererParams<Unit>) {
  const [checked, setChecked] = useState(Boolean(node.isSelected()));
  useEffect(() => {
    const sync = () => setChecked(Boolean(node.isSelected()));
    node.addEventListener('rowSelected', sync);
    return () => node.removeEventListener('rowSelected', sync);
  }, [node]);
  if (!data) return null;
  return (
    <input
      type="checkbox"
      checked={checked}
      aria-label={`Select ${data.name}`}
      data-testid="UnitsGrid-row-checkbox"
      data-itemid={data.id}
      onChange={(e) => node.setSelected(e.target.checked)}
      style={{ width: 18, height: 18, margin: 0, verticalAlign: 'middle', cursor: 'pointer' }}
    />
  );
}

/** Select-all for the rows that pass the filters (`UnitsGrid-selectAll-checkbox`). */
function SelectAllHeader({ api }: IHeaderParams<Unit>) {
  const ref = useRef<HTMLInputElement>(null);
  const [state, setState] = useState<'none' | 'some' | 'all'>('none');
  useEffect(() => {
    const sync = () => {
      let shown = 0;
      let picked = 0;
      api.forEachNodeAfterFilter((n) => {
        shown += 1;
        if (n.isSelected()) picked += 1;
      });
      setState(picked === 0 ? 'none' : picked === shown ? 'all' : 'some');
    };
    sync();
    api.addEventListener('selectionChanged', sync);
    api.addEventListener('modelUpdated', sync);
    return () => {
      api.removeEventListener('selectionChanged', sync);
      api.removeEventListener('modelUpdated', sync);
    };
  }, [api]);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = state === 'some';
  }, [state]);
  return (
    <input
      ref={ref}
      type="checkbox"
      checked={state === 'all'}
      aria-label="Select all shown units"
      data-testid="UnitsGrid-selectAll-checkbox"
      onChange={(e) => (e.target.checked ? api.selectAll('filtered') : api.deselectAll())}
      style={{ width: 18, height: 18, margin: 0, cursor: 'pointer' }}
    />
  );
}

/** The unit's name as a link to its page; the live test unit carries a badge. */
function NameCell({ data }: ICellRendererParams<Unit>) {
  if (!data) return null;
  return (
    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, minWidth: 0 }}>
      <Link component={RouterLink} to={`/devices/units/${data.id}/overview`} data-testid="UnitsGrid-name-link" data-itemid={data.id} noWrap>
        {data.name}
      </Link>
      {data.isLiveCommandTarget && (
        <Chip size="small" color="secondary" label="Live hardware" data-testid="UnitsGrid-liveTarget-badge" data-itemid={data.id} />
      )}
    </Box>
  );
}

function StatusCell({ data }: ICellRendererParams<Unit>) {
  return data ? <StatusChip status={data.status} itemId={data.id} /> : null;
}

function capabilityCell(Icon: ElementType, what: string) {
  return function CapabilityCell({ value }: ICellRendererParams<Unit, boolean>) {
    return (
      <Box
        component="span"
        role="img"
        aria-label={`${what}: ${value ? 'yes' : 'no'}`}
        title={`${what}: ${value ? 'yes' : 'no'}`}
        sx={{ display: 'inline-flex', verticalAlign: 'middle', color: value ? 'primary.main' : 'text.disabled', opacity: value ? 1 : 0.4 }}
      >
        <Icon fontSize="small" />
      </Box>
    );
  };
}

/** Columns the column menu can hide (all but the checkbox), in display order. */
export const TOGGLEABLE_COLUMNS: { id: string; label: string }[] = [
  { id: 'name', label: 'Name' },
  { id: 'status', label: 'Status' },
  { id: 'zone', label: 'Zone' },
  { id: 'mode', label: 'Mode' },
  { id: 'model', label: 'Model' },
  { id: 'firmware', label: 'Firmware' },
  { id: 'lastSeenAt', label: 'Last seen' },
  { id: 'uptimeSeconds', label: 'Uptime' },
  { id: 'supplyTempC', label: 'Supply temperature' },
  { id: 'hasHeating', label: 'Heating' },
  { id: 'hasCooling', label: 'Cooling' },
  { id: 'hasHumidity', label: 'Humidity' },
];

/** The units grid's columns: text, set, org-zone date-time, duration, live status and capability icons. */
export function unitColumns(timezone: string): ColDef<Unit>[] {
  const orgDay = (iso: string) => dayjs.utc(iso).tz(timezone).format('YYYY-MM-DD');
  const icon = (Icon: ElementType, what: string): Partial<ColDef<Unit>> => ({
    cellRenderer: capabilityCell(Icon, what),
    width: 110,
    minWidth: 90,
    filter: false,
    headerName: what,
  });
  return [
    {
      colId: 'select',
      headerName: 'Select',
      headerComponent: SelectAllHeader,
      cellRenderer: RowCheckbox,
      pinned: 'left',
      width: 56,
      minWidth: 56,
      maxWidth: 56,
      sortable: false,
      filter: false,
      resizable: false,
      lockVisible: true,
      suppressMovable: true,
      suppressHeaderMenuButton: true,
      suppressHeaderFilterButton: true,
    },
    { field: 'name', headerName: 'Name', pinned: 'left', minWidth: 170, cellRenderer: NameCell, filter: 'agTextColumnFilter' },
    { field: 'status', headerName: 'Status', width: 120, cellRenderer: StatusCell, filter: 'agTextColumnFilter' },
    { field: 'zone', headerName: 'Zone', filter: 'agTextColumnFilter' },
    { field: 'mode', headerName: 'Mode', width: 120, filter: 'agTextColumnFilter' },
    { field: 'model', headerName: 'Model', filter: 'agTextColumnFilter' },
    { field: 'firmware', headerName: 'Firmware', width: 120, filter: 'agTextColumnFilter' },
    {
      field: 'lastSeenAt',
      headerName: 'Last seen',
      minWidth: 160,
      filter: 'agDateColumnFilter',
      valueFormatter: (p) => formatInOrg(p.value),
      filterParams: {
        comparator: (filterDate: Date, cell: string) => {
          const a = orgDay(cell);
          const b = dayjs(filterDate).format('YYYY-MM-DD');
          return a === b ? 0 : a < b ? -1 : 1;
        },
      },
    },
    {
      field: 'uptimeSeconds',
      headerName: 'Uptime',
      width: 130,
      filter: 'agNumberColumnFilter',
      valueFormatter: (p) => formatDuration(p.value ?? 0),
    },
    {
      field: 'supplyTempC',
      headerName: 'Supply °C',
      width: 120,
      filter: 'agNumberColumnFilter',
      valueFormatter: (p) => (typeof p.value === 'number' ? p.value.toFixed(1) : ''),
    },
    { field: 'hasHeating', ...icon(LocalFireDepartmentIcon, 'Heating') },
    { field: 'hasCooling', ...icon(AcUnitIcon, 'Cooling') },
    { field: 'hasHumidity', ...icon(WaterDropIcon, 'Humidity') },
  ];
}
