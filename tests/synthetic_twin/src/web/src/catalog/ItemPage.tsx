import { useState } from 'react';
import { useQuery } from '@apollo/client';
import { useParams } from 'react-router-dom';
import Dialog from '@mui/material/Dialog';
import { CATALOG_ITEM } from '@toolshed/graphql/documents';
import { useReserveItemMutation } from '@toolshed/graphql/generated';
import { Badge } from '@toolshed/shared/Badge';
import { Button } from '@toolshed/shared/Button';
import { RequirePermission } from '@toolshed/shell/RequirePermission';
import { RetiredWidget } from '@toolshed/legacy/RetiredWidget';

export function ItemPage() {
  const { itemId } = useParams();
  if (!itemId) throw new Error('item id missing');
  const [confirmOpen, setConfirmOpen] = useState(false);
  const { data } = useQuery(CATALOG_ITEM, { variables: { id: itemId } });
  const [reserve] = useReserveItemMutation();
  return (
    <section>
      <h1>{data?.item.name}</h1>
      <Badge count={data?.item.available} label="available" />
      <RequirePermission perm="items:reserve">
        <Button variant="primary" testId="reserve-btn" onClick={() => setConfirmOpen(true)}>Reserve</Button>
      </RequirePermission>
      <Dialog open={confirmOpen}>
        <Button variant="primary" testId="confirm-reserve" onClick={() => reserve({ variables: { input: { itemId, days: 7 } } })}>Confirm</Button>
      </Dialog>
      <RetiredWidget />
    </section>
  );
}
