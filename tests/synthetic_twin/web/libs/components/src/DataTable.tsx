import { Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from '@mui/material';
import type { ReactNode } from 'react';

export interface DataColumn<T> {
  key: string;
  header: string;
  render: (row: T) => ReactNode;
}

export interface DataTableProps<T> {
  /** On the `<table>`, e.g. `CommandQueue-history-table`; body rows get the same id ending in `-row` + `data-itemid`. */
  testId: string;
  columns: DataColumn<T>[];
  rows: T[];
  rowKey: (row: T) => string;
  /** Read by screen readers; visually hidden. */
  caption: string;
  emptyText?: string;
}

/** A real `<table><thead><th>…<tbody><tr><td>`, scrolling sideways inside its own container. */
export function DataTable<T>({ testId, columns, rows, rowKey, caption, emptyText = 'Nothing to show' }: DataTableProps<T>) {
  const rowTestId = testId.replace(/-[A-Za-z]+$/, '') + '-row';
  return (
    <TableContainer sx={{ overflowX: 'auto', maxWidth: '100%' }}>
      <Table size="small" data-testid={testId}>
        <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>{caption}</caption>
        <TableHead>
          <TableRow>
            {columns.map((c) => (
              <TableCell key={c.key} component="th" scope="col">
                {c.header}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((r) => (
            <TableRow key={rowKey(r)} data-testid={rowTestId} data-itemid={rowKey(r)}>
              {columns.map((c) => (
                <TableCell key={c.key}>{c.render(r)}</TableCell>
              ))}
            </TableRow>
          ))}
          {rows.length === 0 && (
            <TableRow>
              <TableCell colSpan={columns.length}>
                <Typography variant="body2" color="text.secondary">
                  {emptyText}
                </Typography>
              </TableCell>
            </TableRow>
          )}
        </TableBody>
      </Table>
    </TableContainer>
  );
}
