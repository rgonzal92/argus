import { Box, useTheme } from '@mui/material';
import {
  AllCommunityModule, ModuleRegistry, colorSchemeDark, colorSchemeLight, themeQuartz, type GridOptions,
} from 'ag-grid-community';
import { AgGridReact, type AgGridReactProps } from 'ag-grid-react';
import { forwardRef, useMemo, type ForwardedRef, type ReactElement } from 'react';

let registered = false;

/** Registers AG Grid's community modules, once per page (importing this file does it). */
export function registerAgGrid(): void {
  if (registered) return;
  ModuleRegistry.registerModules([AllCommunityModule]);
  registered = true;
}
registerAgGrid();

/** An AG Grid theme (Quartz) in the current MUI theme's colours, font and light/dark mode. */
export function useAtlasGridTheme() {
  const t = useTheme();
  return useMemo(
    () =>
      themeQuartz.withPart(t.palette.mode === 'dark' ? colorSchemeDark : colorSchemeLight).withParams({
        accentColor: t.palette.primary.main,
        backgroundColor: t.palette.background.paper,
        foregroundColor: t.palette.text.primary,
        borderColor: t.palette.divider,
        fontFamily: 'inherit',
        headerFontWeight: 600,
        wrapperBorderRadius: t.shape.borderRadius,
      }),
    [t],
  );
}

/** Plain-English labels AG Grid uses for its own inputs and aria names. */
export const ATLAS_GRID_LOCALE_TEXT: Record<string, string> = {
  ariaFilterInput: 'Filter',
  ariaFilterValue: 'Filter value',
  ariaFilterFromValue: 'Filter from value',
  ariaFilterToValue: 'Filter to value',
  ariaFilteringOperator: 'Filtering operator',
  ariaInputEditor: 'Cell editor',
  ariaRowSelect: 'Select row',
  ariaRowDeselect: 'Deselect row',
  ariaRowToggleSelection: 'Toggle row selection',
  ariaRowSelectAll: 'Select all rows',
  ariaSearch: 'Search',
  ariaSearchFilterValues: 'Search filter values',
  noRowsToShow: 'No rows to show',
};

/** Defaults for every Atlas grid: sortable, filterable, resizable columns; no column drag-out. */
export const ATLAS_GRID_OPTIONS: GridOptions = {
  defaultColDef: { sortable: true, filter: true, resizable: true, minWidth: 90 },
  suppressDragLeaveHidesColumns: true,
  ensureDomOrder: true,
  enableCellTextSelection: true,
  animateRows: false,
};

export interface AtlasGridProps<T> extends AgGridReactProps<T> {
  /** On the grid's container, e.g. `UnitsGrid-container`. */
  testId: string;
  /** The grid region's accessible name. */
  label: string;
  /** Container height; the grid scrolls inside it (both ways), so the page never widens. */
  height?: number | string;
}

function AtlasGridInner<T>({ testId, label, height = 480, ...props }: AtlasGridProps<T>, ref: ForwardedRef<AgGridReact<T>>) {
  const theme = useAtlasGridTheme();
  return (
    <Box data-testid={testId} role="region" aria-label={label} sx={{ height, width: '100%', minWidth: 0 }}>
      <AgGridReact<T> ref={ref} theme={theme} localeText={ATLAS_GRID_LOCALE_TEXT} {...ATLAS_GRID_OPTIONS} {...props} />
    </Box>
  );
}

/** AG Grid with the shared modules, theme, labels and defaults; pass any AG Grid prop through. */
export const AtlasGrid = forwardRef(AtlasGridInner) as <T>(
  props: AtlasGridProps<T> & { ref?: ForwardedRef<AgGridReact<T>> },
) => ReactElement;
