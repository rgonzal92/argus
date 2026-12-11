// Result and variable types of the main module's operations (hand-written to match server/src/schema.graphql
// and the selections in ./*.graphql). Naming: <Op>Query | <Op>Mutation | <Op>Subscription, plus <…>Variables.

export type UnitStatus = 'Online' | 'Offline' | 'Fault';
export type GroupMode = 'Auto' | 'Manual' | 'Off';
export type CommandStatus = 'Queued' | 'Running' | 'Done' | 'Failed';

export interface UnitSettings {
  airflowLimit: number;
  alias: string;
  commissionedAt: string;
  purgeDuration: string;
  fanSpeed: number;
  enabledStages: string[];
  tags: string[];
  notes: string;
  ecoMode: boolean;
}

export interface Unit {
  id: string;
  organizationId: string;
  name: string;
  status: UnitStatus;
  model: string;
  firmware: string;
  zone: string;
  groupId: string | null;
  lat: number;
  lng: number;
  lastSeenAt: string;
  uptimeSeconds: number;
  supplyTempC: number;
  setpointC: number;
  hasHeating: boolean;
  hasCooling: boolean;
  hasHumidity: boolean;
  isLiveCommandTarget: boolean;
  mode: string;
  decommissioned: boolean;
  override: string | null;
  settings: UnitSettings;
}

export interface Organization {
  id: string;
  name: string;
  timezone: string;
  shortZone: string;
  address: string;
  contactEmail: string;
  alarmDelayMinutes: number;
}

export interface User {
  id: string;
  username: string;
  displayName: string;
  email: string;
  role: string;
  organizationId: string;
  active: boolean;
  lastLoginAt: string;
}

export interface Banner {
  id: string;
  message: string;
  severity: string;
  active: boolean;
  updatedAt: string;
}
export interface UnitCheck {
  id: string;
  unitId: string;
  note: string;
  requestedBy: string;
  createdAt: string;
}
export interface SharedView {
  id: string;
  page: string;
  name: string;
  columns: string[];
  filterModel: string;
  owner: string;
}
export interface Group {
  id: string;
  organizationId: string;
  name: string;
  mode: string;
  unitIds: string[];
  unitCount: number;
}
export interface DayPlanEntry {
  time: string;
  command: string;
}
export interface DayPlan {
  id: string;
  organizationId: string;
  name: string;
  entries: DayPlanEntry[];
}

export interface ScheduledTask {
  id: string;
  organizationId: string;
  name: string;
  /** "all", "unit:<id>" or "group:<id>". */
  target: string;
  targetLabel: string;
  command: string;
  nextRunAt: string;
  durationMinutes: number;
  recurrence: { weekdays: number[]; specialDates: string[] };
  dayPlanId: string | null;
  status: string;
  lastRunAt: string | null;
}

export interface Alert {
  id: string;
  organizationId: string;
  unitId: string;
  severity: string;
  message: string;
  raisedAt: string;
  clearedAt: string | null;
  kind: string;
  state: string;
  acknowledged: boolean;
}

export interface ActivityEntry {
  id: string;
  organizationId: string;
  entityType: string;
  entityId: string;
  action: string;
  outcome: string;
  actor: string;
  source: string;
  at: string;
}

export interface Command {
  id: string;
  organizationId: string;
  entityType: string;
  targetId: string;
  command: string;
  value: string | null;
  status: CommandStatus;
  sentAt: string;
  updatedAt: string;
  sentBy: string;
}

export interface ReportPreview {
  template: string;
  title: string;
  rows: { label: string; value: string }[];
}
export interface ZoneReportStats {
  zones: number;
  compliant: number;
  faultSensorCount: number | null;
  driftMinutes: number;
}
export interface AlertRule {
  id: string;
  name: string;
  threshold: number;
  enabled: boolean;
  notify: string;
}

export interface UnitSettingsInput extends Partial<UnitSettings> {
  unitId: string;
}
export interface CreateGroupInput {
  organizationId: string;
  name: string;
  mode: string;
  unitIds: string[];
}
export interface CreateScheduledTaskInput {
  organizationId: string;
  name: string;
  target: string;
  command: string;
  nextRunAt: string;
  durationMinutes: number;
  weekdays: number[];
  specialDates: string[];
  dayPlanId?: string | null;
}
export interface SendCommandInput {
  organizationId: string;
  entityType: string;
  targetId: string;
  command: string;
  value?: string | null;
}
export interface BannerInput {
  id?: string | null;
  message: string;
  severity: string;
  active: boolean;
}

type OrgVars = { organizationId: string };
type IdVars = { id: string };

// ---- units.graphql
export type UnitsQuery = { units: Unit[] };
export type UnitsQueryVariables = OrgVars & { search?: string | null };
export type UnitDetailQuery = { unit: Unit | null };
export type UnitDetailQueryVariables = IdVars;
export type UpdateUnitSettingsMutation = { updateUnitSettings: Pick<Unit, 'id' | 'settings'> };
export type UpdateUnitSettingsMutationVariables = { input: UnitSettingsInput };
export type CreateUnitMutation = { createUnit: Pick<Unit, 'id' | 'organizationId' | 'name' | 'status'> };
export type CreateUnitMutationVariables = { input: { organizationId: string; name: string } };
export type DeleteUnitMutation = { deleteUnit: boolean };
export type DeleteUnitMutationVariables = IdVars;
export type BulkUpdateUnitsMutation = { bulkUpdateUnits: Pick<Unit, 'id' | 'mode'>[] };
export type BulkUpdateUnitsMutationVariables = { ids: string[]; mode: string };
export type BulkDecommissionUnitsMutation = { bulkDecommissionUnits: Pick<Unit, 'id' | 'status' | 'mode' | 'decommissioned'>[] };
export type BulkDecommissionUnitsMutationVariables = { ids: string[] };
export type CreateUnitCheckMutation = { createUnitCheck: UnitCheck };
export type CreateUnitCheckMutationVariables = { input: { unitId: string; note: string } };
export type DeleteUnitCheckMutation = { deleteUnitCheck: boolean };
export type DeleteUnitCheckMutationVariables = IdVars;
export type RunUnitDiagnosticsMutation = { runUnitDiagnostics: { jobId: string; accepted: boolean } };
export type RunUnitDiagnosticsMutationVariables = { input: { unitId: string; depth: number } };
export type UnitStatusUpdatedSubscription = {
  unitStatusUpdated: Pick<
    Unit,
    'id' | 'status' | 'lastSeenAt' | 'uptimeSeconds' | 'supplyTempC' | 'setpointC' | 'mode' | 'override' | 'decommissioned'
  >;
};
export type UnitStatusUpdatedSubscriptionVariables = OrgVars;

// ---- views.graphql
export type SharedViewsQuery = { sharedViews: SharedView[] };
export type SharedViewsQueryVariables = { page: string };
export type SaveSharedViewMutation = { saveSharedView: SharedView };
export type SaveSharedViewMutationVariables = { input: { page: string; name: string; columns: string[]; filterModel: string } };
export type RenameSharedViewMutation = { renameSharedView: Pick<SharedView, 'id' | 'name'> };
export type RenameSharedViewMutationVariables = { id: string; name: string };
export type DeleteSharedViewMutation = { deleteSharedView: boolean };
export type DeleteSharedViewMutationVariables = IdVars;

// ---- groups.graphql
export type GroupsQuery = { groups: Group[] };
export type GroupsQueryVariables = OrgVars;
export type GroupDetailQuery = { group: Group | null };
export type GroupDetailQueryVariables = IdVars;
export type CreateGroupMutation = { createGroup: Group };
export type CreateGroupMutationVariables = { input: CreateGroupInput };
export type UpdateGroupModeMutation = { updateGroupMode: Pick<Group, 'id' | 'mode'> };
export type UpdateGroupModeMutationVariables = { id: string; mode: string };

// ---- schedule.graphql
export type ScheduledTasksQuery = { scheduledTasks: ScheduledTask[] };
export type ScheduledTasksQueryVariables = OrgVars;
export type DayPlansQuery = { dayPlans: DayPlan[] };
export type DayPlansQueryVariables = OrgVars;
export type DayPlanDetailQuery = { dayPlan: DayPlan | null };
export type DayPlanDetailQueryVariables = IdVars;
export type CreateScheduledTaskMutation = { createScheduledTask: ScheduledTask };
export type CreateScheduledTaskMutationVariables = { input: CreateScheduledTaskInput };
export type CreateDayPlanMutation = { createDayPlan: DayPlan };
export type CreateDayPlanMutationVariables = { input: { organizationId: string; name: string; entries: DayPlanEntry[] } };

// ---- alerts.graphql
export type AlertsQuery = { alerts: Alert[] };
export type AlertsQueryVariables = OrgVars;
export type AcknowledgeAlertMutation = { acknowledgeAlert: Pick<Alert, 'id' | 'acknowledged' | 'state' | 'clearedAt'> };
export type AcknowledgeAlertMutationVariables = IdVars;

// ---- reports.graphql
export type ReportPreviewQuery = { reportPreview: ReportPreview };
export type ReportPreviewQueryVariables = OrgVars & { template: string; from: string; to: string };
export type ZoneReportStatsQuery = { zoneReportStats: ZoneReportStats };
export type ZoneReportStatsQueryVariables = OrgVars;

// ---- activity.graphql
export type ActivityHistoryQuery = { activityHistory: ActivityEntry[] };
export type ActivityHistoryQueryVariables = OrgVars & { entityType?: string | null };

// ---- commands.graphql
export type CommandHistoryQuery = { commandHistory: Command[] };
export type CommandHistoryQueryVariables = OrgVars;
export type SendCommandMutation = { sendCommand: Command };
export type SendCommandMutationVariables = { input: SendCommandInput };
export type CommandUpdatedSubscription = { commandUpdated: Command };
export type CommandUpdatedSubscriptionVariables = OrgVars;

// ---- admin.graphql
export type AdminOrganizationQuery = { adminOrganization: Organization | null };
export type AdminOrganizationQueryVariables = IdVars;
export type AdminAlertRulesQuery = { adminAlertRules: AlertRule[] };
export type AdminAlertRulesQueryVariables = OrgVars;
export type AdminUsersQuery = { adminUsers: User[] };
export type AdminUsersQueryVariables = OrgVars;
export type UpdateOrganizationFieldMutation = { updateOrganizationField: Organization };
export type UpdateOrganizationFieldMutationVariables = { id: string; field: string; value: string };
export type SaveAdminAlertRulesMutation = { saveAdminAlertRules: { ok: boolean } };
export type SaveAdminAlertRulesMutationVariables = OrgVars & { rules: AlertRule[] };

// ---- system.graphql
export type SystemOrganizationsQuery = { systemOrganizations: Organization[] };
export type SystemOrganizationsQueryVariables = Record<string, never>;
export type SystemUsersQuery = { systemUsers: User[] };
export type SystemUsersQueryVariables = Record<string, never>;
export type SystemBannersQuery = { systemBanners: Banner[] };
export type SystemBannersQueryVariables = Record<string, never>;
export type SaveSystemBannerMutation = { saveSystemBanner: Banner };
export type SaveSystemBannerMutationVariables = { input: BannerInput };

// ---- profile.graphql
export type UpdateProfilePreferencesMutation = { updateProfilePreferences: { colorScheme: string } };
export type UpdateProfilePreferencesMutationVariables = { colorScheme: string };
export type ChangePasswordMutation = { changePassword: { ok: boolean } };
export type ChangePasswordMutationVariables = { current: string; next: string };
