import { gql, type TypedDocumentNode } from '@apollo/client';

/** The operations in shell.graphql, as documents with their result types. */

export interface MeQuery {
  me: {
    user: { id: string; username: string; displayName: string; organizationId: string };
    persona: string;
    roles: string[];
    preferences: { colorScheme: string };
  };
}

export interface OrganizationsQuery {
  organizations: { id: string; name: string; timezone: string; shortZone: string }[];
}

export interface ActiveBannersQuery {
  activeBanners: { id: string; message: string; severity: string; updatedAt: string }[];
}

export const MeDocument: TypedDocumentNode<MeQuery> = gql`
  query Me {
    me {
      user { id username displayName organizationId }
      persona
      roles
      preferences { colorScheme }
    }
  }
`;

export const OrganizationsDocument: TypedDocumentNode<OrganizationsQuery> = gql`
  query Organizations {
    organizations { id name timezone shortZone }
  }
`;

export const ActiveBannersDocument: TypedDocumentNode<ActiveBannersQuery> = gql`
  query ActiveBanners {
    activeBanners { id message severity updatedAt }
  }
`;
