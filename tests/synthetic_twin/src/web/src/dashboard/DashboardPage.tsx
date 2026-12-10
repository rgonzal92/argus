import { useDashboardStatsQuery } from '@toolshed/graphql/generated';
import { usePermission } from '@toolshed/shell/usePermission';
import { Badge } from '@toolshed/shared/Badge';

export function DashboardPage() {
  const range = localStorage.getItem('toolshed.dashboard.range') ?? '30d';
  const canSeeReports = usePermission('reports:view');
  const { data } = useDashboardStatsQuery({ variables: { branch: 'north' } });
  return (
    <main data-range={range}>
      <Badge count={data?.stats.overdue} label="overdue" />
      {canSeeReports && <table className="wide-report" />}
    </main>
  );
}
