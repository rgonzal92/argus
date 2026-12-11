import { EmptyState, LoadingSpinner, PageTitle, PermissionButton, ToggleItemsField, dayjs } from '@atlas/components';
import ChevronLeftIcon from '@mui/icons-material/ChevronLeft';
import ChevronRightIcon from '@mui/icons-material/ChevronRight';
import CloseIcon from '@mui/icons-material/Close';
import { Box, Button, ButtonBase, Chip, IconButton, Link, Paper, Tooltip, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useMemo, useState } from 'react';
import { Link as RouterLink } from 'react-router-dom';
import { useCapabilities } from '../auth/useCapabilities';
import { useWindowTitle } from '../bridge/shell';
import { UnitFacts } from '../devices/UnitFacts';
import { useScheduledTasksQuery } from '../graphql/hooks';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';
import {
  CALENDAR_MODES,
  WEEKDAYS,
  describeWeekdays,
  occurrencesOn,
  rangeLabel,
  shiftDate,
  todayIn,
  visibleDates,
  type CalendarMode,
  type Occurrence,
} from './calendar';
import { CreateTaskDialog } from './CreateTaskDialog';

const STATUS_COLORS: Record<string, 'default' | 'info' | 'success' | 'error'> = {
  Scheduled: 'default',
  Running: 'info',
  Done: 'success',
  Failed: 'error',
};

/** One event chip (`Calendar-event-button`, `data-itemid` = task id, `data-date` = the run's date). */
function EventButton({ occ, selected, compact, onOpen }: { occ: Occurrence; selected: boolean; compact: boolean; onOpen: () => void }) {
  const time = formatInOrg(occ.startIso, 'HH:mm');
  return (
    <ButtonBase
      onClick={onOpen}
      data-testid="Calendar-event-button"
      data-itemid={occ.task.id}
      data-date={occ.date}
      aria-pressed={selected}
      aria-label={`${occ.task.name} at ${time}`}
      sx={{
        display: 'block',
        width: '100%',
        minWidth: 0,
        textAlign: 'left',
        borderRadius: 1,
        px: 0.5,
        py: 0.25,
        fontSize: compact ? 12 : 14,
        whiteSpace: 'nowrap',
        overflow: 'hidden',
        textOverflow: 'ellipsis',
        bgcolor: selected ? 'primary.main' : 'action.hover',
        color: selected ? 'primary.contrastText' : 'text.primary',
        borderLeft: 3,
        borderColor: occ.task.status === 'Failed' && occ.first ? 'error.main' : 'primary.main',
      }}
    >
      {time} {occ.task.name}
    </ButtonBase>
  );
}

/** The details of the picked run (`Calendar-eventView-container`). */
const EventView = observer(function EventView({ occ, onClose }: { occ: Occurrence; onClose: () => void }) {
  const { sessionStore } = useStores();
  const t = occ.task;
  const end = dayjs.utc(occ.startIso).add(t.durationMinutes, 'minute').toISOString();
  return (
    <Paper
      variant="outlined"
      component="section"
      aria-label={`Task ${t.name}`}
      data-testid="Calendar-eventView-container"
      data-itemid={t.id}
      sx={{ p: 2, mb: 2, minWidth: 0 }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1 }}>
        <Typography
          variant="h6"
          component="h2"
          sx={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}
          data-testid="Calendar-eventTitle-display"
        >
          {t.name}
        </Typography>
        <Chip
          size="small"
          label={occ.first ? t.status : 'Scheduled'}
          color={STATUS_COLORS[occ.first ? t.status : 'Scheduled']}
          data-testid="Calendar-eventStatus-chip"
          data-itemid={t.id}
        />
        <Tooltip title="Close task details">
          <IconButton aria-label="Close task details" onClick={onClose} data-testid="Calendar-eventClose-button">
            <CloseIcon />
          </IconButton>
        </Tooltip>
      </Box>
      <UnitFacts
        testIdPrefix="CalendarEvent"
        items={[
          { key: 'starts', label: 'Starts', value: formatInOrg(occ.startIso, 'ddd YYYY-MM-DD HH:mm') },
          { key: 'ends', label: 'Ends', value: formatInOrg(end, 'ddd YYYY-MM-DD HH:mm') },
          { key: 'timezone', label: 'Time zone', value: sessionStore.timezone },
          { key: 'target', label: 'Target', value: t.targetLabel },
          { key: 'command', label: 'Command', value: t.command },
          { key: 'duration', label: 'Duration', value: `${t.durationMinutes} min` },
          { key: 'repeats', label: 'Repeats', value: describeWeekdays(t.recurrence.weekdays) },
          { key: 'specialDates', label: 'Special dates', value: t.recurrence.specialDates.join(', ') || 'None' },
          {
            key: 'dayPlan',
            label: 'Day plan',
            value: t.dayPlanId ? (
              <Link component={RouterLink} to={`/schedule/day-plans/${t.dayPlanId}/entries`} data-testid="CalendarEvent-dayPlan-link">
                {t.dayPlanId}
              </Link>
            ) : (
              'None'
            ),
          },
          { key: 'lastRun', label: 'Last run', value: t.lastRunAt ? formatInOrg(t.lastRunAt) : 'Never' },
        ]}
      />
    </Paper>
  );
});

/** `/schedule/tasks`: the org's scheduled tasks on a day / week / month calendar, in the org's time zone. */
export const TasksCalendarPage = observer(function TasksCalendarPage() {
  useWindowTitle('Scheduled tasks');
  const { sessionStore } = useStores();
  const capabilities = useCapabilities();
  const organizationId = sessionStore.organizationId;
  const tz = sessionStore.timezone;
  const { data, loading } = useScheduledTasksQuery({ variables: { organizationId } });
  const tasks = useMemo(() => data?.scheduledTasks ?? [], [data]);
  const [mode, setMode] = useState<CalendarMode>('week');
  const [anchor, setAnchor] = useState(() => todayIn(tz));
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  const dates = useMemo(() => visibleDates(anchor, mode), [anchor, mode]);
  const occurrences = useMemo(() => occurrencesOn(tasks, dates, tz), [tasks, dates, tz]);
  const selected = occurrences.find((o) => o.key === selectedKey) ?? null;
  const byDate = (date: string) => occurrences.filter((o) => o.date === date);
  const today = todayIn(tz);
  const unit = mode;
  const month = anchor.slice(0, 7);

  const dayCell = (date: string, compact: boolean) => {
    const events = byDate(date);
    const outside = mode === 'month' && !date.startsWith(month);
    return (
      <Box
        key={date}
        component="li"
        data-testid="Calendar-day-cell"
        data-itemid={date}
        aria-label={dayjs.utc(date).format('dddd D MMMM YYYY')}
        sx={{
          listStyle: 'none',
          minWidth: 0,
          minHeight: compact ? 88 : 120,
          p: 0.5,
          border: 1,
          borderColor: 'divider',
          bgcolor: outside ? 'action.hover' : 'background.paper',
          display: 'flex',
          flexDirection: 'column',
          gap: 0.25,
        }}
      >
        <Typography
          variant="caption"
          component="p"
          color={date === today ? 'primary' : 'text.secondary'}
          sx={{ fontWeight: date === today ? 700 : 400 }}
        >
          {mode === 'month' ? dayjs.utc(date).format('D') : dayjs.utc(date).format('ddd D MMM')}
        </Typography>
        {events.map((o) => (
          <EventButton key={o.key} occ={o} compact={compact} selected={o.key === selectedKey} onOpen={() => setSelectedKey(o.key)} />
        ))}
        {mode !== 'month' && events.length === 0 && (
          <Typography variant="body2" color="text.secondary">
            No tasks
          </Typography>
        )}
      </Box>
    );
  };

  return (
    <>
      <PageTitle
        title="Scheduled tasks"
        totalCount={tasks.length}
        actions={
          <PermissionButton
            variant="contained"
            permission={{ allowed: capabilities.canSendCommands, reason: capabilities.readOnlyReason }}
            onClick={() => setCreating(true)}
            data-testid="TasksCalendar-create-button"
          >
            Create task
          </PermissionButton>
        }
      />
      <Box sx={{ display: 'flex', flexWrap: 'wrap', alignItems: 'flex-end', gap: 2, mb: 2 }}>
        <ToggleItemsField
          label="View"
          testId="Calendar-mode-button"
          items={CALENDAR_MODES}
          exclusive
          value={[mode]}
          onChange={(v) => setMode((v[0] as CalendarMode | undefined) ?? mode)}
        />
        <Box role="group" aria-label="Date navigator" sx={{ display: 'flex', alignItems: 'center', gap: 0.5, flexWrap: 'wrap' }}>
          <Tooltip title={`Previous ${unit}`}>
            <IconButton
              aria-label={`Previous ${unit}`}
              onClick={() => setAnchor((a) => shiftDate(a, -1, unit))}
              data-testid="Calendar-previous-button"
            >
              <ChevronLeftIcon />
            </IconButton>
          </Tooltip>
          <Button variant="outlined" size="small" onClick={() => setAnchor(todayIn(tz))} data-testid="Calendar-today-button">
            Today
          </Button>
          <Tooltip title={`Next ${unit}`}>
            <IconButton
              aria-label={`Next ${unit}`}
              onClick={() => setAnchor((a) => shiftDate(a, 1, unit))}
              data-testid="Calendar-next-button"
            >
              <ChevronRightIcon />
            </IconButton>
          </Tooltip>
          <Typography component="h2" variant="subtitle1" aria-live="polite" data-testid="Calendar-range-display" sx={{ ml: 1 }}>
            {rangeLabel(anchor, mode)}
          </Typography>
        </Box>
        <Typography variant="body2" color="text.secondary" data-testid="Calendar-timezone-display" sx={{ ml: { sm: 'auto' } }}>
          Times in {tz}
        </Typography>
      </Box>
      {selected && <EventView occ={selected} onClose={() => setSelectedKey(null)} />}
      {loading && tasks.length === 0 && <LoadingSpinner name="Calendar" label="Loading scheduled tasks" />}
      {!loading && tasks.length === 0 && (
        <EmptyState
          testId="Calendar-empty-container"
          title="No scheduled tasks yet."
          description="Create a task to see it on the calendar."
        />
      )}
      {tasks.length > 0 && (
        <Box data-testid="Calendar-container" data-mode={mode}>
          {mode === 'month' && (
            <Box aria-hidden sx={{ display: 'grid', gridTemplateColumns: 'repeat(7, minmax(0, 1fr))' }}>
              {WEEKDAYS.map((d) => (
                <Typography key={d} variant="caption" color="text.secondary" sx={{ textAlign: 'center', minWidth: 0 }}>
                  {d}
                </Typography>
              ))}
            </Box>
          )}
          <Box
            component="ul"
            aria-label={rangeLabel(anchor, mode)}
            sx={{
              m: 0,
              p: 0,
              display: 'grid',
              minWidth: 0,
              gridTemplateColumns:
                mode === 'month'
                  ? 'repeat(7, minmax(0, 1fr))'
                  : mode === 'week'
                    ? { xs: 'minmax(0, 1fr)', md: 'repeat(7, minmax(0, 1fr))' }
                    : 'minmax(0, 1fr)',
            }}
          >
            {dates.map((d) => dayCell(d, mode === 'month'))}
          </Box>
        </Box>
      )}
      <CreateTaskDialog open={creating} onClose={() => setCreating(false)} />
    </>
  );
});
