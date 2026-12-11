import { DataTable, EmptyState, LoadingSpinner, PageTitle, TabBar } from '@atlas/components';
import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import { Box, Button, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { Link as RouterLink, useNavigate, useParams } from 'react-router-dom';
import { useWindowTitle } from '../bridge/shell';
import { useDayPlanDetailQuery } from '../graphql/hooks';
import { NotFoundPage } from '../misc/NotFoundPage';
import { useStores } from '../stores/useStores';
import { describeMinutes, timelineOf } from './dayPlan';

const TABS = [
  { id: 'entries', label: 'Entries' },
  { id: 'preview', label: 'Preview' },
];

/** `/schedule/day-plans/:dayPlanId/:tabId`: tabs entries and preview (a `<table>` timeline of the day). */
export const DayPlanDetailPage = observer(function DayPlanDetailPage() {
  const { dayPlanId = '', tabId = 'entries' } = useParams();
  const navigate = useNavigate();
  const { sessionStore } = useStores();
  const { data, loading } = useDayPlanDetailQuery({ variables: { id: dayPlanId } });
  const plan = data?.dayPlan ?? null;
  useWindowTitle(plan ? `${plan.name}: ${TABS.find((t) => t.id === tabId)?.label ?? 'Day plan'}` : 'Day plan');

  if (!TABS.some((t) => t.id === tabId)) return <NotFoundPage />;
  if (!plan) {
    if (loading) return <LoadingSpinner name="DayPlanDetail" label="Loading day plan" />;
    return (
      <Box>
        <PageTitle title="Day plan not found" />
        <EmptyState
          testId="DayPlanDetail-notFound-container"
          title={`There is no day plan ${dayPlanId}.`}
          action={
            <Button component={RouterLink} to="/schedule/day-plans" variant="outlined">
              All day plans
            </Button>
          }
        />
      </Box>
    );
  }
  const entries = [...plan.entries].sort((a, b) => a.time.localeCompare(b.time)).map((e, i) => ({ ...e, key: `${i}-${e.time}` }));
  const timeline = timelineOf(plan.entries);
  return (
    <Box data-testid="DayPlanDetail-container" data-itemid={plan.id}>
      <Button
        component={RouterLink}
        to="/schedule/day-plans"
        size="small"
        startIcon={<ArrowBackIcon />}
        sx={{ mb: 1 }}
        data-testid="DayPlanDetail-back-link"
      >
        All day plans
      </Button>
      <PageTitle title={plan.name} totalCount={plan.entries.length} />
      <TabBar
        name="DayPlanDetail"
        label="Day plan sections"
        tabs={TABS}
        value={tabId}
        onChange={(t) => navigate(`/schedule/day-plans/${plan.id}/${t}`)}
      />
      {tabId === 'entries' && (
        <DataTable
          testId="DayPlanEntries-list-table"
          caption={`Entries of ${plan.name}`}
          rows={entries}
          rowKey={(e) => e.key}
          emptyText="This day plan has no entries"
          columns={[
            { key: 'time', header: 'Time', render: (e) => e.time },
            { key: 'command', header: 'Command', render: (e) => e.command },
          ]}
        />
      )}
      {tabId === 'preview' && (
        <>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
            Each command holds until the next entry. Times are local to the organization ({sessionStore.timezone}).
          </Typography>
          {timeline.length === 0 ? (
            <EmptyState testId="DayPlanPreview-empty-container" title="Nothing to preview: this day plan has no entries." />
          ) : (
            <TableContainer sx={{ overflowX: 'auto', maxWidth: '100%' }}>
              <Table size="small" data-testid="DayPlanPreview-timeline-table">
                <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>
                  Timeline of {plan.name}
                </caption>
                <TableHead>
                  <TableRow>
                    <TableCell component="th" scope="col">
                      From
                    </TableCell>
                    <TableCell component="th" scope="col">
                      Until
                    </TableCell>
                    <TableCell component="th" scope="col">
                      Command
                    </TableCell>
                    <TableCell component="th" scope="col">
                      Length
                    </TableCell>
                    <TableCell component="th" scope="col">
                      Share of the day
                    </TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {timeline.map((s) => (
                    <TableRow key={s.key} data-testid="DayPlanPreview-timeline-row" data-itemid={s.from}>
                      <TableCell>{s.from}</TableCell>
                      <TableCell>{s.wraps ? `${s.until} next day` : s.until}</TableCell>
                      <TableCell>{s.command}</TableCell>
                      <TableCell>{describeMinutes(s.minutes)}</TableCell>
                      <TableCell sx={{ minWidth: 120 }}>
                        <Box
                          role="img"
                          aria-label={`${Math.round((s.minutes / 1440) * 100)} % of the day`}
                          sx={{ height: 10, borderRadius: 1, bgcolor: 'primary.main', width: `${Math.max(2, (s.minutes / 1440) * 100)}%` }}
                        />
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </>
      )}
    </Box>
  );
});
