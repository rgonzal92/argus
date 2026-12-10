import { observer } from 'mobx-react-lite';
import { Outlet } from 'react-router-dom';
import { useStores } from '@toolshed/stores/useStores';
import { Button } from '@toolshed/shared/Button';

export const Shell = observer(function Shell() {
  const { branchStore } = useStores();
  const saved = localStorage.getItem('toolshed.branch');
  return (
    <div className="shell">
      <header>
        <select data-testid="branch-switcher" value={saved ?? branchStore.current} onChange={(e) => branchStore.switchTo(e.target.value)} />
        <Button variant="ghost" onClick={() => branchStore.refresh()}>Refresh</Button>
      </header>
      <Outlet />
    </div>
  );
});
