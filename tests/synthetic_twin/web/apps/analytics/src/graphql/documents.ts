import { gql, type TypedDocumentNode } from '@apollo/client';

export interface AnalyticsSummaryQuery {
  analyticsSummary: {
    organizationId: string;
    onlinePct: number;
    faultCount: number;
    energyKwh: number;
    byZone: { zone: string; kwh: number; sharePct: number }[];
  };
}

export interface AnalyticsSummaryQueryVariables {
  organizationId: string;
}

export const AnalyticsSummaryDocument: TypedDocumentNode<AnalyticsSummaryQuery, AnalyticsSummaryQueryVariables> = gql`
  query AnalyticsSummary($organizationId: ID!) {
    analyticsSummary(organizationId: $organizationId) {
      organizationId
      onlinePct
      faultCount
      energyKwh
      byZone { zone kwh sharePct }
    }
  }
`;
