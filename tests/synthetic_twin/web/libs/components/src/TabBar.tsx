import { Tab, Tabs } from '@mui/material';

export interface TabItem {
  id: string;
  label: string;
}

export interface TabBarProps {
  /** Test ids are `<name>-section-tab` with `data-itemid=<tab id>`. */
  name: string;
  tabs: TabItem[];
  value: string;
  onChange: (id: string) => void;
  /** Accessible name of the tab list. */
  label: string;
}

/** Route-driven tabs (`role="tab"`, `data-itemid`); scrolls inside itself instead of widening the page. */
export function TabBar({ name, tabs, value, onChange, label }: TabBarProps) {
  const current = tabs.some((t) => t.id === value) ? value : false;
  return (
    <Tabs
      value={current}
      onChange={(_, v: string) => onChange(v)}
      aria-label={label}
      variant="scrollable"
      scrollButtons={false}
      sx={{ borderBottom: 1, borderColor: 'divider', mb: 2, minWidth: 0 }}
    >
      {tabs.map((t) => (
        <Tab key={t.id} value={t.id} label={t.label} data-testid={`${name}-section-tab`} data-itemid={t.id} />
      ))}
    </Tabs>
  );
}
