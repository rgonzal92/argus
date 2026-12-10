import { gql } from '@apollo/client';

export const CATALOG_ITEM = gql`
  query CatalogItem($id: ID!) {
    item(id: $id) { id name available description }
  }
`;
