import { AtlasGrid, FilterChips, PageTitle, SearchField, SharedViewsButtonGroup, SplitView, useToast } from '@atlas/components';
import ViewColumnIcon from '@mui/icons-material/ViewColumn';
import { Box, Button, Checkbox, FormControlLabel, Menu, MenuItem } from '@mui/material';
import type { GridApi, RowClickedEvent } from 'ag-grid-community';
import type { AgGridReact } from 'ag-grid-react';
import { toJS } from 'mobx';
import { observer } from 'mobx-react-lite';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useCapabilities } from '../auth/useCapabilities';
import { useWindowTitle } from '../bridge/shell';
import {
  useDeleteSharedViewMutation,
  useRenameSharedViewMutation,
  useSaveSharedViewMutation,
  useSharedViewsQuery,
  useUnitStatusUpdatedSubscription,
  useUnitsQuery,
} from '../graphql/hooks';
import type { Unit } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { useRunAction } from '../ui/useRunAction';
import { BulkActions } from './BulkActions';
import { CommandQueueSidebar } from './CommandQueueSidebar';
import { TOGGLEABLE_COLUMNS, unitColumns } from './UnitsGrid';
import { UnitSidePanel } from './UnitSidePanel';

const STATUS_OPTIONS = [
  { id: 'Online', label: 'Online' },
  { id: 'Offline', label: 'Offline' },
  { id: 'Fault', label: 'Fault' },
];

/** What a shared view stores in `filterModel` (JSON). */
interface ViewFilters {
  search?: string;
  statuses?: string[];
  columnFilters?: Record<string, unknown>;
}

function parseFilters(json: string): ViewFilters {
  try {
    const v = JSON.parse(json) as unknown;
    return v && typeof v === 'object' ? (v as ViewFilters) : {};
  } catch {
    return {};
  }
}

/** `/devices/units`: the canonical list page (README "The units list page"). */
export const UnitsListPage = observer(function UnitsListPage() {
  useWindowTitle('Units');
  const { sessionStore, fleetStore } = useStores();
  const capabilities = useCapabilities();
  const toast = useToast();
  const run = useRunAction();
  const organizationId = sessionStore.organizationId;
  const { data, loading } = useUnitsQuery({ variables: { organizationId } });
  useUnitStatusUpdatedSubscription({ variables: { organizationId } });
  const units = useMemo(() => data?.units ?? [], [data]);

  const views = useSharedViewsQuery({ variables: { page: 'units' } });
  const [saveView] = useSaveSharedViewMutation({ refetchQueries: ['SharedViews'] });
  const [renameView] = useRenameSharedViewMutation();
  const [deleteView] = useDeleteSharedViewMutation({ refetchQueries: ['SharedViews'] });

  const gridRef = useRef<AgGridReact<Unit>>(null);
  const api = (): GridApi<Unit> | undefined => gridRef.current?.api;
  const [filteredCount, setFilteredCount] = useState<number | undefined>(undefined);
  // Quirk 1 (planted): the reset button freezes the shown count until the next filter change by the user.
  const countLive = useRef(true);
  const statusRef = useRef<string[]>(fleetStore.statusFilter);
  statusRef.current = fleetStore.statusFilter;
  const [columnMenu, setColumnMenu] = useState<HTMLElement | null>(null);

  const columnDefs = useMemo(() => unitColumns(sessionStore.timezone), [sessionStore.timezone]);
  const isExternalFilterPresent = useCallback(() => statusRef.current.length > 0, []);
  const doesExternalFilterPass = useCallback((node: { data?: Unit }) => !node.data || statusRef.current.includes(node.data.status), []);

  // Hidden columns follow the store (column menu and saved views).
  const hidden = fleetStore.hiddenColumns;
  useEffect(() => {
    const a = api();
    if (!a) return;
    a.setColumnsVisible(
      TOGGLEABLE_COLUMNS.map((c) => c.id).filter((id) => !hidden.includes(id)),
      true,
    );
    a.setColumnsVisible([...hidden], false);
  }, [hidden]);

  const userFilterChange = () => {
    countLive.current = true;
  };
  const onSearch = (text: string) => {
    userFilterChange();
    fleetStore.setSearch(text);
    api()?.setGridOption('quickFilterText', text);
  };
  const onToggleStatus = (status: string) => {
    userFilterChange();
    fleetStore.toggleStatus(status);
    statusRef.current = fleetStore.statusFilter;
    api()?.onFilterChanged();
  };
  const onReset = () => {
    countLive.current = false;
    fleetStore.clearFilters();
    statusRef.current = [];
    const a = api();
    a?.setGridOption('quickFilterText', '');
    a?.setFilterModel(null);
    a?.onFilterChanged();
  };

  const applyView = (id: string | null) => {
    fleetStore.setActiveViewId(id);
    const view = views.data?.sharedViews.find((v) => v.id === id);
    if (!view) {
      fleetStore.setHiddenColumns([]);
      return;
    }
    const f = parseFilters(view.filterModel);
    userFilterChange();
    fleetStore.setHiddenColumns(TOGGLEABLE_COLUMNS.map((c) => c.id).filter((c) => !view.columns.includes(c)));
    fleetStore.setSearch(f.search ?? '');
    fleetStore.setStatusFilter(f.statuses ?? []);
    statusRef.current = f.statuses ?? [];
    const a = api();
    a?.setGridOption('quickFilterText', f.search ?? '');
    a?.setFilterModel(f.columnFilters ?? null);
    a?.onFilterChanged();
  };
  const currentView = () => ({
    page: 'units',
    columns: TOGGLEABLE_COLUMNS.map((c) => c.id).filter((id) => !fleetStore.hiddenColumns.includes(id)),
    filterModel: JSON.stringify({
      search: fleetStore.search,
      statuses: toJS(fleetStore.statusFilter),
      columnFilters: api()?.getFilterModel() ?? {},
    }),
  });

  const onRowClicked = (e: RowClickedEvent<Unit>) => {
    const target = e.event?.target as HTMLElement | null;
    if (!e.data || target?.closest('input,a,button')) return;
    fleetStore.openPanel(e.data.id);
  };

  const panelUnit = units.find((u) => u.id === fleetStore.panelUnitId);
  const bulkPermission = { allowed: capabilities.canBulkEdit, reason: capabilities.readOnlyReason };
  const viewPermission = { allowed: capabilities.canManageViews, reason: capabilities.readOnlyReason };

  return (
    <Box>
      <PageTitle title="Units" totalCount={units.length} filteredCount={filteredCount ?? units.length} />
      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1.5, alignItems: 'center', mb: 1.5 }}>
        <SearchField value={fleetStore.search} onChange={onSearch} label="Search units" />
        <p>Status: {fleetStore.statusFilter.join(', ') || 'All'}</p>
        <FilterChips
          options={STATUS_OPTIONS}
          selected={fleetStore.statusFilter}
          onToggle={onToggleStatus}
          onReset={onReset}
          label="Filter by status"
        />
      </Box>
      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, alignItems: 'center', mb: 1.5 }}>
        <SharedViewsButtonGroup
          views={views.data?.sharedViews ?? []}
          activeId={fleetStore.activeViewId}
          onSelect={applyView}
          permission={viewPermission}
          onCreate={async (name) => {
            const res = await run(() => saveView({ variables: { input: { ...currentView(), name } } }), `View "${name}" saved`);
            if (res?.data) fleetStore.setActiveViewId(res.data.saveSharedView.id);
          }}
          onRename={(id, name) => run(() => renameView({ variables: { id, name } }), `View renamed to "${name}"`)}
          onDelete={async (id) => {
            const res = await run(() => deleteView({ variables: { id } }), 'View deleted');
            if (res) fleetStore.setActiveViewId(null);
          }}
        />
        <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, ml: { md: 'auto' } }}>
          <Button
            size="small"
            startIcon={<ViewColumnIcon />}
            onClick={(e) => setColumnMenu(e.currentTarget)}
            aria-haspopup="menu"
            data-testid="ColumnMenu-toggle-button"
          >
            Columns
          </Button>
          <Button
            size="small"
            data-testid="ListToolbar-csvExport-button"
            onClick={() => {
              api()?.exportDataAsCsv({
                fileName: 'units.csv',
                columnKeys: TOGGLEABLE_COLUMNS.map((c) => c.id).filter((c) => !hidden.includes(c)),
              });
              toast.show('Exported units.csv');
            }}
          >
            Export CSV
          </Button>
          <Button
            size="small"
            variant="outlined"
            onClick={() => fleetStore.setCommandQueueOpen(true)}
            data-testid="ListToolbar-commands-button"
          >
            Commands…
          </Button>
          <BulkActions selectedIds={fleetStore.selectedUnitIds} permission={bulkPermission} onDone={() => api()?.deselectAll()} />
        </Box>
      </Box>
      <Menu anchorEl={columnMenu} open={columnMenu !== null} onClose={() => setColumnMenu(null)} data-testid="ColumnMenu-list-menu">
        {TOGGLEABLE_COLUMNS.map((c) => (
          <MenuItem
            key={c.id}
            dense
            onClick={() => fleetStore.toggleColumn(c.id)}
            data-testid="ColumnMenu-column-menuItem"
            data-itemid={c.id}
          >
            <FormControlLabel
              label={c.label}
              onClick={(e) => e.preventDefault()}
              control={<Checkbox size="small" checked={!hidden.includes(c.id)} tabIndex={-1} />}
            />
          </MenuItem>
        ))}
      </Menu>
      <SplitView panel={panelUnit ? <UnitSidePanel unit={panelUnit} /> : null}>
        <AtlasGrid<Unit>
          gridRef={gridRef}
          testId="UnitsGrid-container"
          label="Units"
          height="clamp(360px, calc(100vh - 300px), 900px)"
          rowData={units}
          loading={loading && units.length === 0}
          columnDefs={columnDefs}
          getRowId={(p) => p.data.id}
          rowSelection={{ mode: 'multiRow', checkboxes: false, headerCheckbox: false, enableClickSelection: false }}
          isExternalFilterPresent={isExternalFilterPresent}
          doesExternalFilterPass={doesExternalFilterPass}
          onGridReady={(e) => {
            e.api.setGridOption('quickFilterText', fleetStore.search);
            if (hidden.length) e.api.setColumnsVisible([...hidden], false);
          }}
          onFilterChanged={(e) => {
            if (e.source === 'columnFilter') countLive.current = true;
          }}
          onModelUpdated={(e) => {
            if (countLive.current) setFilteredCount(e.api.getDisplayedRowCount());
          }}
          onSelectionChanged={(e) => fleetStore.setSelectedUnitIds(e.api.getSelectedRows().map((r) => r.id))}
          onRowClicked={onRowClicked}
        />
      </SplitView>
      <CommandQueueSidebar open={fleetStore.commandQueueOpen} onClose={() => fleetStore.setCommandQueueOpen(false)} units={units} />
    </Box>
  );
});
