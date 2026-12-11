// Wrapper hooks, one per operation: use<Op>Query / use<Op>Mutation / use<Op>Subscription.
import {
  useMutation,
  useQuery,
  useSubscription,
  type MutationHookOptions,
  type QueryHookOptions,
  type SubscriptionHookOptions,
} from '@apollo/client';
import {
  ActivityHistoryDocument,
  AdminOrganizationDocument,
  AdminAlertRulesDocument,
  AdminUsersDocument,
  UpdateOrganizationFieldDocument,
  SaveAdminAlertRulesDocument,
  AlertsDocument,
  AcknowledgeAlertDocument,
  CommandHistoryDocument,
  SendCommandDocument,
  CommandUpdatedDocument,
  GroupsDocument,
  GroupDetailDocument,
  CreateGroupDocument,
  UpdateGroupModeDocument,
  UpdateProfilePreferencesDocument,
  ChangePasswordDocument,
  ReportPreviewDocument,
  ZoneReportStatsDocument,
  ScheduledTasksDocument,
  DayPlansDocument,
  DayPlanDetailDocument,
  CreateScheduledTaskDocument,
  CreateDayPlanDocument,
  SystemOrganizationsDocument,
  SystemUsersDocument,
  SystemBannersDocument,
  SaveSystemBannerDocument,
  UnitsDocument,
  UnitDetailDocument,
  UpdateUnitSettingsDocument,
  CreateUnitDocument,
  DeleteUnitDocument,
  BulkUpdateUnitsDocument,
  BulkDecommissionUnitsDocument,
  CreateUnitCheckDocument,
  DeleteUnitCheckDocument,
  RunUnitDiagnosticsDocument,
  UnitStatusUpdatedDocument,
  SharedViewsDocument,
  SaveSharedViewDocument,
  RenameSharedViewDocument,
  DeleteSharedViewDocument,
} from './documents';
import type * as T from './types';

/** Runs the ActivityHistory query. */
export function useActivityHistoryQuery(options?: QueryHookOptions<T.ActivityHistoryQuery, T.ActivityHistoryQueryVariables>) {
  return useQuery(ActivityHistoryDocument, options);
}

/** Runs the AdminOrganization query. */
export function useAdminOrganizationQuery(options?: QueryHookOptions<T.AdminOrganizationQuery, T.AdminOrganizationQueryVariables>) {
  return useQuery(AdminOrganizationDocument, options);
}

/** Runs the AdminAlertRules query. */
export function useAdminAlertRulesQuery(options?: QueryHookOptions<T.AdminAlertRulesQuery, T.AdminAlertRulesQueryVariables>) {
  return useQuery(AdminAlertRulesDocument, options);
}

/** Runs the AdminUsers query. */
export function useAdminUsersQuery(options?: QueryHookOptions<T.AdminUsersQuery, T.AdminUsersQueryVariables>) {
  return useQuery(AdminUsersDocument, options);
}

/** Prepares the UpdateOrganizationField mutation. */
export function useUpdateOrganizationFieldMutation(
  options?: MutationHookOptions<T.UpdateOrganizationFieldMutation, T.UpdateOrganizationFieldMutationVariables>,
) {
  return useMutation(UpdateOrganizationFieldDocument, options);
}

/** Prepares the SaveAdminAlertRules mutation. */
export function useSaveAdminAlertRulesMutation(
  options?: MutationHookOptions<T.SaveAdminAlertRulesMutation, T.SaveAdminAlertRulesMutationVariables>,
) {
  return useMutation(SaveAdminAlertRulesDocument, options);
}

/** Runs the Alerts query. */
export function useAlertsQuery(options?: QueryHookOptions<T.AlertsQuery, T.AlertsQueryVariables>) {
  return useQuery(AlertsDocument, options);
}

/** Prepares the AcknowledgeAlert mutation. */
export function useAcknowledgeAlertMutation(
  options?: MutationHookOptions<T.AcknowledgeAlertMutation, T.AcknowledgeAlertMutationVariables>,
) {
  return useMutation(AcknowledgeAlertDocument, options);
}

/** Runs the CommandHistory query. */
export function useCommandHistoryQuery(options?: QueryHookOptions<T.CommandHistoryQuery, T.CommandHistoryQueryVariables>) {
  return useQuery(CommandHistoryDocument, options);
}

/** Prepares the SendCommand mutation. */
export function useSendCommandMutation(options?: MutationHookOptions<T.SendCommandMutation, T.SendCommandMutationVariables>) {
  return useMutation(SendCommandDocument, options);
}

/** Subscribes to the CommandUpdated subscription. */
export function useCommandUpdatedSubscription(
  options?: SubscriptionHookOptions<T.CommandUpdatedSubscription, T.CommandUpdatedSubscriptionVariables>,
) {
  return useSubscription(CommandUpdatedDocument, options);
}

/** Runs the Groups query. */
export function useGroupsQuery(options?: QueryHookOptions<T.GroupsQuery, T.GroupsQueryVariables>) {
  return useQuery(GroupsDocument, options);
}

/** Runs the GroupDetail query. */
export function useGroupDetailQuery(options?: QueryHookOptions<T.GroupDetailQuery, T.GroupDetailQueryVariables>) {
  return useQuery(GroupDetailDocument, options);
}

/** Prepares the CreateGroup mutation. */
export function useCreateGroupMutation(options?: MutationHookOptions<T.CreateGroupMutation, T.CreateGroupMutationVariables>) {
  return useMutation(CreateGroupDocument, options);
}

/** Prepares the UpdateGroupMode mutation. */
export function useUpdateGroupModeMutation(options?: MutationHookOptions<T.UpdateGroupModeMutation, T.UpdateGroupModeMutationVariables>) {
  return useMutation(UpdateGroupModeDocument, options);
}

/** Prepares the UpdateProfilePreferences mutation. */
export function useUpdateProfilePreferencesMutation(
  options?: MutationHookOptions<T.UpdateProfilePreferencesMutation, T.UpdateProfilePreferencesMutationVariables>,
) {
  return useMutation(UpdateProfilePreferencesDocument, options);
}

/** Prepares the ChangePassword mutation. */
export function useChangePasswordMutation(options?: MutationHookOptions<T.ChangePasswordMutation, T.ChangePasswordMutationVariables>) {
  return useMutation(ChangePasswordDocument, options);
}

/** Runs the ReportPreview query. */
export function useReportPreviewQuery(options?: QueryHookOptions<T.ReportPreviewQuery, T.ReportPreviewQueryVariables>) {
  return useQuery(ReportPreviewDocument, options);
}

/** Runs the ZoneReportStats query. */
export function useZoneReportStatsQuery(options?: QueryHookOptions<T.ZoneReportStatsQuery, T.ZoneReportStatsQueryVariables>) {
  return useQuery(ZoneReportStatsDocument, options);
}

/** Runs the ScheduledTasks query. */
export function useScheduledTasksQuery(options?: QueryHookOptions<T.ScheduledTasksQuery, T.ScheduledTasksQueryVariables>) {
  return useQuery(ScheduledTasksDocument, options);
}

/** Runs the DayPlans query. */
export function useDayPlansQuery(options?: QueryHookOptions<T.DayPlansQuery, T.DayPlansQueryVariables>) {
  return useQuery(DayPlansDocument, options);
}

/** Runs the DayPlanDetail query. */
export function useDayPlanDetailQuery(options?: QueryHookOptions<T.DayPlanDetailQuery, T.DayPlanDetailQueryVariables>) {
  return useQuery(DayPlanDetailDocument, options);
}

/** Prepares the CreateScheduledTask mutation. */
export function useCreateScheduledTaskMutation(
  options?: MutationHookOptions<T.CreateScheduledTaskMutation, T.CreateScheduledTaskMutationVariables>,
) {
  return useMutation(CreateScheduledTaskDocument, options);
}

/** Prepares the CreateDayPlan mutation. */
export function useCreateDayPlanMutation(options?: MutationHookOptions<T.CreateDayPlanMutation, T.CreateDayPlanMutationVariables>) {
  return useMutation(CreateDayPlanDocument, options);
}

/** Runs the SystemOrganizations query. */
export function useSystemOrganizationsQuery(options?: QueryHookOptions<T.SystemOrganizationsQuery, T.SystemOrganizationsQueryVariables>) {
  return useQuery(SystemOrganizationsDocument, options);
}

/** Runs the SystemUsers query. */
export function useSystemUsersQuery(options?: QueryHookOptions<T.SystemUsersQuery, T.SystemUsersQueryVariables>) {
  return useQuery(SystemUsersDocument, options);
}

/** Runs the SystemBanners query. */
export function useSystemBannersQuery(options?: QueryHookOptions<T.SystemBannersQuery, T.SystemBannersQueryVariables>) {
  return useQuery(SystemBannersDocument, options);
}

/** Prepares the SaveSystemBanner mutation. */
export function useSaveSystemBannerMutation(
  options?: MutationHookOptions<T.SaveSystemBannerMutation, T.SaveSystemBannerMutationVariables>,
) {
  return useMutation(SaveSystemBannerDocument, options);
}

/** Runs the Units query. */
export function useUnitsQuery(options?: QueryHookOptions<T.UnitsQuery, T.UnitsQueryVariables>) {
  return useQuery(UnitsDocument, options);
}

/** Runs the UnitDetail query. */
export function useUnitDetailQuery(options?: QueryHookOptions<T.UnitDetailQuery, T.UnitDetailQueryVariables>) {
  return useQuery(UnitDetailDocument, options);
}

/** Prepares the UpdateUnitSettings mutation. */
export function useUpdateUnitSettingsMutation(
  options?: MutationHookOptions<T.UpdateUnitSettingsMutation, T.UpdateUnitSettingsMutationVariables>,
) {
  return useMutation(UpdateUnitSettingsDocument, options);
}

/** Prepares the CreateUnit mutation. */
export function useCreateUnitMutation(options?: MutationHookOptions<T.CreateUnitMutation, T.CreateUnitMutationVariables>) {
  return useMutation(CreateUnitDocument, options);
}

/** Prepares the DeleteUnit mutation. */
export function useDeleteUnitMutation(options?: MutationHookOptions<T.DeleteUnitMutation, T.DeleteUnitMutationVariables>) {
  return useMutation(DeleteUnitDocument, options);
}

/** Prepares the BulkUpdateUnits mutation. */
export function useBulkUpdateUnitsMutation(options?: MutationHookOptions<T.BulkUpdateUnitsMutation, T.BulkUpdateUnitsMutationVariables>) {
  return useMutation(BulkUpdateUnitsDocument, options);
}

/** Prepares the BulkDecommissionUnits mutation. */
export function useBulkDecommissionUnitsMutation(
  options?: MutationHookOptions<T.BulkDecommissionUnitsMutation, T.BulkDecommissionUnitsMutationVariables>,
) {
  return useMutation(BulkDecommissionUnitsDocument, options);
}

/** Prepares the CreateUnitCheck mutation. */
export function useCreateUnitCheckMutation(options?: MutationHookOptions<T.CreateUnitCheckMutation, T.CreateUnitCheckMutationVariables>) {
  return useMutation(CreateUnitCheckDocument, options);
}

/** Prepares the DeleteUnitCheck mutation. */
export function useDeleteUnitCheckMutation(options?: MutationHookOptions<T.DeleteUnitCheckMutation, T.DeleteUnitCheckMutationVariables>) {
  return useMutation(DeleteUnitCheckDocument, options);
}

/** Prepares the RunUnitDiagnostics mutation. */
export function useRunUnitDiagnosticsMutation(
  options?: MutationHookOptions<T.RunUnitDiagnosticsMutation, T.RunUnitDiagnosticsMutationVariables>,
) {
  return useMutation(RunUnitDiagnosticsDocument, options);
}

/** Subscribes to the UnitStatusUpdated subscription. */
export function useUnitStatusUpdatedSubscription(
  options?: SubscriptionHookOptions<T.UnitStatusUpdatedSubscription, T.UnitStatusUpdatedSubscriptionVariables>,
) {
  return useSubscription(UnitStatusUpdatedDocument, options);
}

/** Runs the SharedViews query. */
export function useSharedViewsQuery(options?: QueryHookOptions<T.SharedViewsQuery, T.SharedViewsQueryVariables>) {
  return useQuery(SharedViewsDocument, options);
}

/** Prepares the SaveSharedView mutation. */
export function useSaveSharedViewMutation(options?: MutationHookOptions<T.SaveSharedViewMutation, T.SaveSharedViewMutationVariables>) {
  return useMutation(SaveSharedViewDocument, options);
}

/** Prepares the RenameSharedView mutation. */
export function useRenameSharedViewMutation(
  options?: MutationHookOptions<T.RenameSharedViewMutation, T.RenameSharedViewMutationVariables>,
) {
  return useMutation(RenameSharedViewDocument, options);
}

/** Prepares the DeleteSharedView mutation. */
export function useDeleteSharedViewMutation(
  options?: MutationHookOptions<T.DeleteSharedViewMutation, T.DeleteSharedViewMutationVariables>,
) {
  return useMutation(DeleteSharedViewDocument, options);
}
