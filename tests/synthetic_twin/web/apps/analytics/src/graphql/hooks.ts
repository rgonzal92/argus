import { useQuery, type QueryHookOptions } from '@apollo/client';
import { AnalyticsSummaryDocument, type AnalyticsSummaryQuery, type AnalyticsSummaryQueryVariables } from './documents';

export function useAnalyticsSummaryQuery(
  options?: QueryHookOptions<AnalyticsSummaryQuery, AnalyticsSummaryQueryVariables>,
) {
  return useQuery(AnalyticsSummaryDocument, options);
}
