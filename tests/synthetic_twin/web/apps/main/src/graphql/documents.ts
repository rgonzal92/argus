// gql documents for every main-module operation, one per operation in ./*.graphql (keep the two in step).
// Each is typed with its result and variables from ./types.
import { gql, type TypedDocumentNode } from '@apollo/client';
import type * as T from './types';

/** The ActivityHistory query (activity.graphql). */
export const ActivityHistoryDocument: TypedDocumentNode<T.ActivityHistoryQuery, T.ActivityHistoryQueryVariables> = gql`
  query ActivityHistory($organizationId: ID!, $entityType: String) {
    activityHistory(organizationId: $organizationId, entityType: $entityType) {
      id organizationId entityType entityId action outcome actor source at
    }
  }
`;

/** The AdminOrganization query (admin.graphql). */
export const AdminOrganizationDocument: TypedDocumentNode<T.AdminOrganizationQuery, T.AdminOrganizationQueryVariables> = gql`
  query AdminOrganization($id: ID!) {
    adminOrganization(id: $id) { id name timezone shortZone address contactEmail alarmDelayMinutes }
  }
`;

/** The AdminAlertRules query (admin.graphql). */
export const AdminAlertRulesDocument: TypedDocumentNode<T.AdminAlertRulesQuery, T.AdminAlertRulesQueryVariables> = gql`
  query AdminAlertRules($organizationId: ID!) {
    adminAlertRules(organizationId: $organizationId) { id name threshold enabled notify }
  }
`;

/** The AdminUsers query (admin.graphql). */
export const AdminUsersDocument: TypedDocumentNode<T.AdminUsersQuery, T.AdminUsersQueryVariables> = gql`
  query AdminUsers($organizationId: ID!) {
    adminUsers(organizationId: $organizationId) {
      id username displayName email role organizationId active lastLoginAt
    }
  }
`;

/** The UpdateOrganizationField mutation (admin.graphql). */
export const UpdateOrganizationFieldDocument: TypedDocumentNode<
  T.UpdateOrganizationFieldMutation,
  T.UpdateOrganizationFieldMutationVariables
> = gql`
  mutation UpdateOrganizationField($id: ID!, $field: String!, $value: String!) {
    updateOrganizationField(id: $id, field: $field, value: $value) {
      id name timezone shortZone address contactEmail alarmDelayMinutes
    }
  }
`;

/** The SaveAdminAlertRules mutation (admin.graphql). */
export const SaveAdminAlertRulesDocument: TypedDocumentNode<T.SaveAdminAlertRulesMutation, T.SaveAdminAlertRulesMutationVariables> = gql`
  mutation SaveAdminAlertRules($organizationId: ID!, $rules: [AlertRuleInput!]!) {
    saveAdminAlertRules(organizationId: $organizationId, rules: $rules) { ok }
  }
`;

/** The Alerts query (alerts.graphql). */
export const AlertsDocument: TypedDocumentNode<T.AlertsQuery, T.AlertsQueryVariables> = gql`
  query Alerts($organizationId: ID!) {
    alerts(organizationId: $organizationId) {
      id organizationId unitId severity message raisedAt clearedAt kind state acknowledged
    }
  }
`;

/** The AcknowledgeAlert mutation (alerts.graphql). */
export const AcknowledgeAlertDocument: TypedDocumentNode<T.AcknowledgeAlertMutation, T.AcknowledgeAlertMutationVariables> = gql`
  mutation AcknowledgeAlert($id: ID!) {
    acknowledgeAlert(id: $id) { id acknowledged state clearedAt }
  }
`;

/** The CommandHistory query (commands.graphql). */
export const CommandHistoryDocument: TypedDocumentNode<T.CommandHistoryQuery, T.CommandHistoryQueryVariables> = gql`
  query CommandHistory($organizationId: ID!) {
    commandHistory(organizationId: $organizationId) {
      id organizationId entityType targetId command value status sentAt updatedAt sentBy
    }
  }
`;

/** The SendCommand mutation (commands.graphql). */
export const SendCommandDocument: TypedDocumentNode<T.SendCommandMutation, T.SendCommandMutationVariables> = gql`
  mutation SendCommand($input: SendCommandInput!) {
    sendCommand(input: $input) {
      id organizationId entityType targetId command value status sentAt updatedAt sentBy
    }
  }
`;

/** The CommandUpdated subscription (commands.graphql). */
export const CommandUpdatedDocument: TypedDocumentNode<T.CommandUpdatedSubscription, T.CommandUpdatedSubscriptionVariables> = gql`
  subscription CommandUpdated($organizationId: ID!) {
    commandUpdated(organizationId: $organizationId) {
      id organizationId entityType targetId command value status sentAt updatedAt sentBy
    }
  }
`;

/** The Groups query (groups.graphql). */
export const GroupsDocument: TypedDocumentNode<T.GroupsQuery, T.GroupsQueryVariables> = gql`
  query Groups($organizationId: ID!) {
    groups(organizationId: $organizationId) { id organizationId name mode unitIds unitCount }
  }
`;

/** The GroupDetail query (groups.graphql). */
export const GroupDetailDocument: TypedDocumentNode<T.GroupDetailQuery, T.GroupDetailQueryVariables> = gql`
  query GroupDetail($id: ID!) {
    group(id: $id) { id organizationId name mode unitIds unitCount }
  }
`;

/** The CreateGroup mutation (groups.graphql). */
export const CreateGroupDocument: TypedDocumentNode<T.CreateGroupMutation, T.CreateGroupMutationVariables> = gql`
  mutation CreateGroup($input: CreateGroupInput!) {
    createGroup(input: $input) { id organizationId name mode unitIds unitCount }
  }
`;

/** The UpdateGroupMode mutation (groups.graphql). */
export const UpdateGroupModeDocument: TypedDocumentNode<T.UpdateGroupModeMutation, T.UpdateGroupModeMutationVariables> = gql`
  mutation UpdateGroupMode($id: ID!, $mode: String!) {
    updateGroupMode(id: $id, mode: $mode) { id mode }
  }
`;

/** The UpdateProfilePreferences mutation (profile.graphql). */
export const UpdateProfilePreferencesDocument: TypedDocumentNode<
  T.UpdateProfilePreferencesMutation,
  T.UpdateProfilePreferencesMutationVariables
> = gql`
  mutation UpdateProfilePreferences($colorScheme: String!) {
    updateProfilePreferences(colorScheme: $colorScheme) { colorScheme }
  }
`;

/** The ChangePassword mutation (profile.graphql). */
export const ChangePasswordDocument: TypedDocumentNode<T.ChangePasswordMutation, T.ChangePasswordMutationVariables> = gql`
  mutation ChangePassword($current: String!, $next: String!) {
    changePassword(current: $current, next: $next) { ok }
  }
`;

/** The ReportPreview query (reports.graphql). */
export const ReportPreviewDocument: TypedDocumentNode<T.ReportPreviewQuery, T.ReportPreviewQueryVariables> = gql`
  query ReportPreview($template: String!, $organizationId: ID!, $from: String!, $to: String!) {
    reportPreview(template: $template, organizationId: $organizationId, from: $from, to: $to) {
      template title rows { label value }
    }
  }
`;

/** The ZoneReportStats query (reports.graphql). */
export const ZoneReportStatsDocument: TypedDocumentNode<T.ZoneReportStatsQuery, T.ZoneReportStatsQueryVariables> = gql`
  query ZoneReportStats($organizationId: ID!) {
    zoneReportStats(organizationId: $organizationId) { zones compliant faultSensorCount driftMinutes }
  }
`;

/** The ScheduledTasks query (schedule.graphql). */
export const ScheduledTasksDocument: TypedDocumentNode<T.ScheduledTasksQuery, T.ScheduledTasksQueryVariables> = gql`
  query ScheduledTasks($organizationId: ID!) {
    scheduledTasks(organizationId: $organizationId) {
      id organizationId name target targetLabel command nextRunAt durationMinutes
      recurrence { weekdays specialDates }
      dayPlanId status lastRunAt
    }
  }
`;

/** The DayPlans query (schedule.graphql). */
export const DayPlansDocument: TypedDocumentNode<T.DayPlansQuery, T.DayPlansQueryVariables> = gql`
  query DayPlans($organizationId: ID!) {
    dayPlans(organizationId: $organizationId) { id organizationId name entries { time command } }
  }
`;

/** The DayPlanDetail query (schedule.graphql). */
export const DayPlanDetailDocument: TypedDocumentNode<T.DayPlanDetailQuery, T.DayPlanDetailQueryVariables> = gql`
  query DayPlanDetail($id: ID!) {
    dayPlan(id: $id) { id organizationId name entries { time command } }
  }
`;

/** The CreateScheduledTask mutation (schedule.graphql). */
export const CreateScheduledTaskDocument: TypedDocumentNode<T.CreateScheduledTaskMutation, T.CreateScheduledTaskMutationVariables> = gql`
  mutation CreateScheduledTask($input: CreateScheduledTaskInput!) {
    createScheduledTask(input: $input) {
      id organizationId name target targetLabel command nextRunAt durationMinutes
      recurrence { weekdays specialDates }
      dayPlanId status lastRunAt
    }
  }
`;

/** The CreateDayPlan mutation (schedule.graphql). */
export const CreateDayPlanDocument: TypedDocumentNode<T.CreateDayPlanMutation, T.CreateDayPlanMutationVariables> = gql`
  mutation CreateDayPlan($input: CreateDayPlanInput!) {
    createDayPlan(input: $input) { id organizationId name entries { time command } }
  }
`;

/** The SystemOrganizations query (system.graphql). */
export const SystemOrganizationsDocument: TypedDocumentNode<T.SystemOrganizationsQuery, T.SystemOrganizationsQueryVariables> = gql`
  query SystemOrganizations {
    systemOrganizations { id name timezone shortZone address contactEmail alarmDelayMinutes }
  }
`;

/** The SystemUsers query (system.graphql). */
export const SystemUsersDocument: TypedDocumentNode<T.SystemUsersQuery, T.SystemUsersQueryVariables> = gql`
  query SystemUsers {
    systemUsers { id username displayName email role organizationId active lastLoginAt }
  }
`;

/** The SystemBanners query (system.graphql). */
export const SystemBannersDocument: TypedDocumentNode<T.SystemBannersQuery, T.SystemBannersQueryVariables> = gql`
  query SystemBanners {
    systemBanners { id message severity active updatedAt }
  }
`;

/** The SaveSystemBanner mutation (system.graphql). */
export const SaveSystemBannerDocument: TypedDocumentNode<T.SaveSystemBannerMutation, T.SaveSystemBannerMutationVariables> = gql`
  mutation SaveSystemBanner($input: BannerInput!) {
    saveSystemBanner(input: $input) { id message severity active updatedAt }
  }
`;

/** The Units query (units.graphql). */
export const UnitsDocument: TypedDocumentNode<T.UnitsQuery, T.UnitsQueryVariables> = gql`
  query Units($organizationId: ID!, $search: String) {
    units(organizationId: $organizationId, search: $search) {
      id organizationId name status model firmware zone groupId lat lng lastSeenAt uptimeSeconds supplyTempC setpointC
      hasHeating hasCooling hasHumidity isLiveCommandTarget mode decommissioned override
      settings { airflowLimit alias commissionedAt purgeDuration fanSpeed enabledStages tags notes ecoMode }
    }
  }
`;

/** The UnitDetail query (units.graphql). */
export const UnitDetailDocument: TypedDocumentNode<T.UnitDetailQuery, T.UnitDetailQueryVariables> = gql`
  query UnitDetail($id: ID!) {
    unit(id: $id) {
      id organizationId name status model firmware zone groupId lat lng lastSeenAt uptimeSeconds supplyTempC setpointC
      hasHeating hasCooling hasHumidity isLiveCommandTarget mode decommissioned override
      settings { airflowLimit alias commissionedAt purgeDuration fanSpeed enabledStages tags notes ecoMode }
    }
  }
`;

/** The UpdateUnitSettings mutation (units.graphql). */
export const UpdateUnitSettingsDocument: TypedDocumentNode<T.UpdateUnitSettingsMutation, T.UpdateUnitSettingsMutationVariables> = gql`
  mutation UpdateUnitSettings($input: UnitSettingsInput!) {
    updateUnitSettings(input: $input) {
      id
      settings { airflowLimit alias commissionedAt purgeDuration fanSpeed enabledStages tags notes ecoMode }
    }
  }
`;

/** The CreateUnit mutation (units.graphql). */
export const CreateUnitDocument: TypedDocumentNode<T.CreateUnitMutation, T.CreateUnitMutationVariables> = gql`
  mutation CreateUnit($input: CreateUnitInput!) {
    createUnit(input: $input) { id organizationId name status }
  }
`;

/** The DeleteUnit mutation (units.graphql). */
export const DeleteUnitDocument: TypedDocumentNode<T.DeleteUnitMutation, T.DeleteUnitMutationVariables> = gql`
  mutation DeleteUnit($id: ID!) {
    deleteUnit(id: $id)
  }
`;

/** The BulkUpdateUnits mutation (units.graphql). */
export const BulkUpdateUnitsDocument: TypedDocumentNode<T.BulkUpdateUnitsMutation, T.BulkUpdateUnitsMutationVariables> = gql`
  mutation BulkUpdateUnits($ids: [ID!]!, $mode: String!) {
    bulkUpdateUnits(ids: $ids, mode: $mode) { id mode }
  }
`;

/** The BulkDecommissionUnits mutation (units.graphql). */
export const BulkDecommissionUnitsDocument: TypedDocumentNode<T.BulkDecommissionUnitsMutation, T.BulkDecommissionUnitsMutationVariables> =
  gql`
  mutation BulkDecommissionUnits($ids: [ID!]!) {
    bulkDecommissionUnits(ids: $ids) { id status mode decommissioned }
  }
`;

/** The CreateUnitCheck mutation (units.graphql). */
export const CreateUnitCheckDocument: TypedDocumentNode<T.CreateUnitCheckMutation, T.CreateUnitCheckMutationVariables> = gql`
  mutation CreateUnitCheck($input: CreateUnitCheckInput!) {
    createUnitCheck(input: $input) { id unitId note requestedBy createdAt }
  }
`;

/** The DeleteUnitCheck mutation (units.graphql). */
export const DeleteUnitCheckDocument: TypedDocumentNode<T.DeleteUnitCheckMutation, T.DeleteUnitCheckMutationVariables> = gql`
  mutation DeleteUnitCheck($id: ID!) {
    deleteUnitCheck(id: $id)
  }
`;

/** The RunUnitDiagnostics mutation (units.graphql). */
export const RunUnitDiagnosticsDocument: TypedDocumentNode<T.RunUnitDiagnosticsMutation, T.RunUnitDiagnosticsMutationVariables> = gql`
  mutation RunUnitDiagnostics($input: RunUnitDiagnosticsInput!) {
    runUnitDiagnostics(input: $input) { jobId accepted }
  }
`;

/** The UnitStatusUpdated subscription (units.graphql). */
export const UnitStatusUpdatedDocument: TypedDocumentNode<T.UnitStatusUpdatedSubscription, T.UnitStatusUpdatedSubscriptionVariables> = gql`
  subscription UnitStatusUpdated($organizationId: ID!) {
    unitStatusUpdated(organizationId: $organizationId) {
      id status lastSeenAt uptimeSeconds supplyTempC setpointC mode override decommissioned
    }
  }
`;

/** The SharedViews query (views.graphql). */
export const SharedViewsDocument: TypedDocumentNode<T.SharedViewsQuery, T.SharedViewsQueryVariables> = gql`
  query SharedViews($page: String!) {
    sharedViews(page: $page) { id page name columns filterModel owner }
  }
`;

/** The SaveSharedView mutation (views.graphql). */
export const SaveSharedViewDocument: TypedDocumentNode<T.SaveSharedViewMutation, T.SaveSharedViewMutationVariables> = gql`
  mutation SaveSharedView($input: SharedViewInput!) {
    saveSharedView(input: $input) { id page name columns filterModel owner }
  }
`;

/** The RenameSharedView mutation (views.graphql). */
export const RenameSharedViewDocument: TypedDocumentNode<T.RenameSharedViewMutation, T.RenameSharedViewMutationVariables> = gql`
  mutation RenameSharedView($id: ID!, $name: String!) {
    renameSharedView(id: $id, name: $name) { id name }
  }
`;

/** The DeleteSharedView mutation (views.graphql). */
export const DeleteSharedViewDocument: TypedDocumentNode<T.DeleteSharedViewMutation, T.DeleteSharedViewMutationVariables> = gql`
  mutation DeleteSharedView($id: ID!) {
    deleteSharedView(id: $id)
  }
`;
