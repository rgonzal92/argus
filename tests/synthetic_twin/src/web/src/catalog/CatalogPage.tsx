import { observer } from 'mobx-react-lite';
import { useSearchParams } from 'react-router-dom';
import { useCatalogItemsQuery } from '@toolshed/graphql/generated';
import { useStores } from '@toolshed/stores/useStores';
import { Button } from '@toolshed/shared/Button';

function CatalogPage() {
  const [searchParams] = useSearchParams();
  const { catalogStore, branchStore } = useStores();
  const { data } = useCatalogItemsQuery({ variables: { branch: branchStore.current, filter: searchParams.get('q') ?? catalogStore.filter } });
  return (
    <ul data-testid="catalog-list">
      {data?.items.map((item) => (
        <li key={item.id}>
          {item.name} <Button variant="primary" testId="open-item">Open</Button>
        </li>
      ))}
    </ul>
  );
}

export default observer(CatalogPage);
