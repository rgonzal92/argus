import { useEffect, useState } from 'react';
import { reaction } from 'mobx';
import dayjs from 'dayjs';
import timezone from 'dayjs/plugin/timezone';
import utc from 'dayjs/plugin/utc';
import { bridge } from './bridge';
import { useAnalyticsSummaryQuery } from './graphql/hooks';

dayjs.extend(utc);
dayjs.extend(timezone);

const numberFormat = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 });

/** A number for display; never `NaN`. */
export function formatNumber(n: number | null | undefined): string {
  return typeof n === 'number' && Number.isFinite(n) ? numberFormat.format(n) : '-';
}

/** The active org's summary, refetched on `cacheRevalidation`, with when it arrived in the org's time zone. */
export function useSummary() {
  const organizationId = bridge.organizationId;
  const [fetchedAt, setFetchedAt] = useState<number | null>(null);
  const query = useAnalyticsSummaryQuery({
    variables: { organizationId: organizationId ?? '' },
    skip: !organizationId,
    notifyOnNetworkStatusChange: true,
  });
  const { data, refetch } = query;
  useEffect(() => {
    if (data) setFetchedAt(Date.now());
  }, [data]);
  useEffect(
    () =>
      reaction(
        () => bridge.revalidation.seq,
        () => {
          const { entities } = bridge.revalidation;
          if (!entities || entities.includes('analytics') || entities.includes('units')) void refetch();
        },
      ),
    [refetch],
  );
  const updatedAt = fetchedAt === null ? null : dayjs(fetchedAt).tz(bridge.timezone).format('YYYY-MM-DD HH:mm');
  return { ...query, summary: query.data?.analyticsSummary, updatedAt };
}
