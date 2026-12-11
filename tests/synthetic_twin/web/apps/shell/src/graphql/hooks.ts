import { useQuery, type QueryHookOptions } from '@apollo/client';
import {
  ActiveBannersDocument,
  MeDocument,
  OrganizationsDocument,
  type ActiveBannersQuery,
  type MeQuery,
  type OrganizationsQuery,
} from './documents';

export function useMeQuery(options?: QueryHookOptions<MeQuery>) {
  return useQuery(MeDocument, options);
}

export function useOrganizationsQuery(options?: QueryHookOptions<OrganizationsQuery>) {
  return useQuery(OrganizationsDocument, options);
}

export function useActiveBannersQuery(options?: QueryHookOptions<ActiveBannersQuery>) {
  return useQuery(ActiveBannersDocument, options);
}
