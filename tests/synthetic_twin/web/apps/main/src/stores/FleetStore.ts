import { makeAutoObservable, reaction } from 'mobx';
import { sessionStore } from './SessionStore';

/** The widgets a unit's side panel can show. */
export const WIDGET_KINDS = ['status', 'telemetry', 'facts', 'capabilities'] as const;
export type WidgetKind = (typeof WIDGET_KINDS)[number];

/** UI state of the device pages: list filters, selection, side panel, saved view, command queue. */
export class FleetStore {
  search = '';
  statusFilter: string[] = [];
  selectedUnitIds: string[] = [];
  panelUnitId: string | null = null;
  widgets: WidgetKind[] = ['status', 'telemetry', 'facts'];
  hiddenColumns: string[] = [];
  activeViewId: string | null = null;
  commandQueueOpen = false;

  constructor() {
    makeAutoObservable(this, {}, { autoBind: true });
    reaction(() => sessionStore.organizationId, () => this.resetForOrg());
  }

  setSearch(text: string): void {
    this.search = text;
  }

  toggleStatus(status: string): void {
    this.statusFilter = this.statusFilter.includes(status)
      ? this.statusFilter.filter((s) => s !== status)
      : [...this.statusFilter, status];
  }

  setStatusFilter(statuses: string[]): void {
    this.statusFilter = statuses;
  }

  clearFilters(): void {
    this.search = '';
    this.statusFilter = [];
  }

  setSelectedUnitIds(ids: string[]): void {
    this.selectedUnitIds = ids;
  }

  openPanel(unitId: string): void {
    this.panelUnitId = unitId;
  }

  closePanel(): void {
    this.panelUnitId = null;
  }

  addWidget(kind: WidgetKind): void {
    if (!this.widgets.includes(kind)) this.widgets = [...this.widgets, kind];
  }

  removeWidget(kind: WidgetKind): void {
    this.widgets = this.widgets.filter((w) => w !== kind);
  }

  setHiddenColumns(ids: string[]): void {
    this.hiddenColumns = ids;
  }

  toggleColumn(id: string): void {
    this.hiddenColumns = this.hiddenColumns.includes(id)
      ? this.hiddenColumns.filter((c) => c !== id)
      : [...this.hiddenColumns, id];
  }

  setActiveViewId(id: string | null): void {
    this.activeViewId = id;
  }

  setCommandQueueOpen(open: boolean): void {
    this.commandQueueOpen = open;
  }

  /** Another org's units are different units: drop selection, panel and the saved view. */
  resetForOrg(): void {
    this.selectedUnitIds = [];
    this.panelUnitId = null;
    this.activeViewId = null;
  }
}

/** The one fleet store. */
export const fleetStore = new FleetStore();
