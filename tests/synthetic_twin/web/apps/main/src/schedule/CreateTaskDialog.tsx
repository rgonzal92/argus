import { DataTable, DateTimeField, NumberField, SelectField, TabBar, ToggleItemsField, dayjs, testIds } from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import AddIcon from '@mui/icons-material/Add';
import DeleteIcon from '@mui/icons-material/Delete';
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  TextField,
  Tooltip,
  Typography,
  useMediaQuery,
  useTheme,
} from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect, useId, useMemo, useState } from 'react';
import { Controller, useFieldArray, useForm, useWatch, type FieldErrors } from 'react-hook-form';
import { z } from 'zod';
import {
  useCreateDayPlanMutation,
  useCreateScheduledTaskMutation,
  useDayPlansQuery,
  useGroupsQuery,
  useUnitsQuery,
} from '../graphql/hooks';
import type { ScheduledTask } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';
import { useRunAction } from '../ui/useRunAction';
import { TASK_COMMANDS, WEEKDAYS, occurrencesOn, shiftDate } from './calendar';

const TIME = /^([01]\d|2[0-3]):[0-5]\d$/;
const DATE = /^\d{4}-\d{2}-\d{2}$/;
const PREVIEW_RUNS = 8;

const entrySchema = z.object({
  time: z.string().regex(TIME, 'Use HH:mm, for example 06:30'),
  command: z.string().min(1, 'Pick a command'),
});

const schema = z
  .object({
    name: z.string().trim().min(1, 'Give the task a name').max(60, 'At most 60 characters'),
    command: z.string().min(1, 'Pick a command'),
    target: z.string().min(1, 'Pick a target'),
    nextRunAt: z.string().min(1, 'Pick a start date and time'),
    durationMinutes: z
      .number({ error: 'Enter minutes from 1 to 1440' })
      .int('Whole minutes only')
      .min(1, 'At least 1 minute')
      .max(1440, 'At most 1440 minutes'),
    weekdays: z.array(z.string()),
    specialDates: z.array(z.string().regex(DATE)),
    /** 'none', 'new' (from `entries`) or an existing day plan's id. */
    dayPlan: z.string(),
    entries: z.array(entrySchema),
  })
  .superRefine((v, ctx) => {
    if (v.dayPlan === 'new' && v.entries.length === 0) {
      ctx.addIssue({ code: 'custom', path: ['entries'], message: 'Add at least one entry, or pick another day plan option' });
    }
  });
export type TaskForm = z.infer<typeof schema>;

function defaults(): TaskForm {
  return {
    name: '',
    command: TASK_COMMANDS[0],
    target: 'all',
    nextRunAt: dayjs.utc().add(1, 'hour').startOf('hour').toISOString(),
    durationMinutes: 30,
    weekdays: [],
    specialDates: [],
    dayPlan: 'none',
    entries: [{ time: '06:00', command: 'Set mode Comfort' }],
  };
}

const TABS = [
  { id: 'general', label: 'General' },
  { id: 'dayPlan', label: 'Day plan' },
  { id: 'preview', label: 'Preview' },
];

/** The next runs of the task the form describes, read in the org's zone. */
function previewRuns(v: TaskForm, tz: string): { key: string; startIso: string }[] {
  if (!v.nextRunAt || !dayjs.utc(v.nextRunAt).isValid()) return [];
  const first = dayjs.utc(v.nextRunAt).tz(tz).format('YYYY-MM-DD');
  const lastSpecial = [...v.specialDates].sort().pop();
  const span = Math.min(800, Math.max(120, lastSpecial ? dayjs.utc(lastSpecial).diff(dayjs.utc(first), 'day') + 1 : 0));
  const dates = Array.from({ length: span }, (_, i) => shiftDate(first, i, 'day'));
  const task = {
    id: 'preview',
    name: v.name,
    nextRunAt: v.nextRunAt,
    recurrence: { weekdays: v.weekdays.map(Number), specialDates: v.specialDates },
  } as ScheduledTask;
  return occurrencesOn([task], dates, tz)
    .slice(0, PREVIEW_RUNS)
    .map((o) => ({ key: o.key, startIso: o.startIso }));
}

/** The tab that holds the first invalid field. */
function tabOf(errors: FieldErrors<TaskForm>): string {
  return errors.entries ? 'dayPlan' : 'general';
}

/**
 * "Create task" (`CreateTaskDialog-container`): tabs General / Day plan / Preview. The target starts at
 * **All units** (value `all`), so a task touches every unit of the org unless the user narrows it.
 */
export const CreateTaskDialog = observer(function CreateTaskDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { sessionStore } = useStores();
  const organizationId = sessionStore.organizationId;
  const tz = sessionStore.timezone;
  const run = useRunAction();
  const titleId = useId();
  const narrow = useMediaQuery(useTheme().breakpoints.down('sm'));
  const units = useUnitsQuery({ variables: { organizationId }, skip: !open });
  const groups = useGroupsQuery({ variables: { organizationId }, skip: !open });
  const plans = useDayPlansQuery({ variables: { organizationId }, skip: !open });
  const [createScheduledTask, created] = useCreateScheduledTaskMutation({ refetchQueries: ['ScheduledTasks'] });
  const [createDayPlan, planned] = useCreateDayPlanMutation({ refetchQueries: ['DayPlans'] });
  const [tab, setTab] = useState('general');
  const [specialDraft, setSpecialDraft] = useState('');
  const { control, handleSubmit, reset, setValue, formState } = useForm<TaskForm>({
    resolver: zodResolver(schema),
    defaultValues: defaults(),
  });
  const entries = useFieldArray({ control, name: 'entries' });
  const values = useWatch({ control }) as TaskForm;

  useEffect(() => {
    if (!open) return;
    reset(defaults());
    setTab('general');
    setSpecialDraft('');
  }, [open, reset]);

  const targetOptions = useMemo(
    () => [
      { value: 'all', label: 'All units' },
      ...(groups.data?.groups ?? []).map((g) => ({ value: `group:${g.id}`, label: `Group: ${g.name}` })),
      ...(units.data?.units ?? []).map((u) => ({ value: `unit:${u.id}`, label: `Unit: ${u.name}` })),
    ],
    [groups.data, units.data],
  );
  const targetLabel = targetOptions.find((o) => o.value === values.target)?.label ?? values.target;
  const planList = plans.data?.dayPlans ?? [];
  const pickedPlan = planList.find((p) => p.id === values.dayPlan);
  const planEntries = values.dayPlan === 'new' ? (values.entries ?? []) : (pickedPlan?.entries ?? []);
  const runs = useMemo(() => (tab === 'preview' ? previewRuns(values, tz) : []), [tab, values, tz]);
  const err = (name: keyof TaskForm) => formState.errors[name]?.message;
  const busy = created.loading || planned.loading;
  const commandOptions = TASK_COMMANDS.map((c) => ({ value: c, label: c }));

  const addSpecialDate = () => {
    if (!DATE.test(specialDraft) || values.specialDates.includes(specialDraft)) return;
    setValue('specialDates', [...values.specialDates, specialDraft].sort(), { shouldDirty: true });
    setSpecialDraft('');
  };

  const submit = handleSubmit(
    async (v) => {
      const name = v.name.trim();
      const ok = await run(async () => {
        let dayPlanId: string | null = v.dayPlan === 'none' ? null : v.dayPlan;
        if (v.dayPlan === 'new') {
          const plan = await createDayPlan({ variables: { input: { organizationId, name: `${name} plan`, entries: v.entries } } });
          dayPlanId = plan.data?.createDayPlan.id ?? null;
        }
        return createScheduledTask({
          variables: {
            input: {
              organizationId,
              name,
              target: v.target,
              command: v.command,
              nextRunAt: v.nextRunAt,
              durationMinutes: v.durationMinutes,
              weekdays: v.weekdays.map(Number).sort(),
              specialDates: v.specialDates,
              dayPlanId,
            },
          },
        });
      }, `Task "${name}" created`);
      if (ok) onClose();
    },
    (errors) => setTab(tabOf(errors)),
  );

  return (
    <Dialog
      open={open}
      onClose={onClose}
      aria-labelledby={titleId}
      fullWidth
      maxWidth="md"
      fullScreen={narrow}
      slotProps={{ paper: testIds('CreateTaskDialog-container') }}
    >
      <DialogTitle id={titleId} data-testid="CreateTaskDialog-title-display">
        Create task
      </DialogTitle>
      <DialogContent>
        <TabBar name="CreateTaskDialog" label="Task sections" tabs={TABS} value={tab} onChange={setTab} />
        <Box
          component="form"
          noValidate
          aria-labelledby={titleId}
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <Box
            sx={{
              display: tab === 'general' ? 'grid' : 'none',
              gap: 2,
              gridTemplateColumns: { xs: 'minmax(0, 1fr)', sm: 'repeat(2, minmax(0, 1fr))' },
            }}
          >
            <Controller
              name="name"
              control={control}
              render={({ field }) => (
                <TextField
                  label="Task name"
                  {...field}
                  error={Boolean(err('name'))}
                  helperText={err('name')}
                  fullWidth
                  slotProps={{ htmlInput: { 'data-testid': 'CreateTaskDialog-name-input', maxLength: 60 } }}
                />
              )}
            />
            <Controller
              name="command"
              control={control}
              render={({ field }) => (
                <SelectField
                  label="Command"
                  testId="CreateTaskDialog-command-select"
                  value={field.value}
                  onChange={field.onChange}
                  onBlur={field.onBlur}
                  options={commandOptions}
                  error={err('command')}
                />
              )}
            />
            <Controller
              name="target"
              control={control}
              render={({ field }) => (
                <SelectField
                  label="Target"
                  testId="CreateTaskDialog-target-select"
                  value={field.value}
                  onChange={field.onChange}
                  onBlur={field.onBlur}
                  options={targetOptions}
                  error={err('target')}
                  helperText={field.value === 'all' ? 'Runs on every unit of this organization' : undefined}
                />
              )}
            />
            <Controller
              name="nextRunAt"
              control={control}
              render={({ field }) => (
                <DateTimeField
                  label="Starts at"
                  testId="CreateTaskDialog-startsAt-input"
                  value={field.value || null}
                  onChange={(v) => field.onChange(v ?? '')}
                  onBlur={field.onBlur}
                  timezone={tz}
                  error={err('nextRunAt')}
                />
              )}
            />
            <Controller
              name="durationMinutes"
              control={control}
              render={({ field }) => (
                <NumberField
                  label="Duration (minutes)"
                  testId="CreateTaskDialog-duration-input"
                  value={field.value}
                  onChange={(v) => field.onChange(v ?? Number.NaN)}
                  onBlur={field.onBlur}
                  inputRef={field.ref}
                  min={1}
                  max={1440}
                  unit="min"
                  error={err('durationMinutes')}
                />
              )}
            />
            <Controller
              name="weekdays"
              control={control}
              render={({ field }) => (
                <ToggleItemsField
                  label="Repeats weekly on"
                  testId="CreateTaskDialog-weekday-toggle"
                  items={WEEKDAYS.map((d, i) => ({ id: String(i), label: d }))}
                  value={field.value}
                  onChange={field.onChange}
                  helperText={field.value.length ? undefined : 'Pick no day for a one-off task'}
                />
              )}
            />
            <Box sx={{ gridColumn: { sm: '1 / -1' }, display: 'grid', gap: 1 }}>
              <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, alignItems: 'flex-start' }}>
                <TextField
                  type="date"
                  label="Special date"
                  value={specialDraft}
                  onChange={(e) => setSpecialDraft(e.target.value)}
                  size="small"
                  helperText="Also runs on this date"
                  slotProps={{ inputLabel: { shrink: true }, htmlInput: { 'data-testid': 'CreateTaskDialog-specialDate-input' } }}
                />
                <Button
                  variant="outlined"
                  startIcon={<AddIcon />}
                  onClick={addSpecialDate}
                  disabled={!DATE.test(specialDraft)}
                  data-testid="CreateTaskDialog-addSpecialDate-button"
                >
                  Add date
                </Button>
              </Box>
              <Box role="list" aria-label="Special dates" sx={{ display: 'flex', flexWrap: 'wrap', gap: 1 }}>
                {values.specialDates.map((d) => (
                  <Chip
                    key={d}
                    role="listitem"
                    label={d}
                    data-testid="CreateTaskDialog-specialDate-chip"
                    data-itemid={d}
                    onDelete={() =>
                      setValue(
                        'specialDates',
                        values.specialDates.filter((x) => x !== d),
                        { shouldDirty: true },
                      )
                    }
                  />
                ))}
                {values.specialDates.length === 0 && (
                  <Typography variant="body2" color="text.secondary">
                    No special dates
                  </Typography>
                )}
              </Box>
            </Box>
          </Box>

          <Box sx={{ display: tab === 'dayPlan' ? 'grid' : 'none', gap: 2, gridTemplateColumns: 'minmax(0, 1fr)' }}>
            <Controller
              name="dayPlan"
              control={control}
              render={({ field }) => (
                <SelectField
                  label="Day plan"
                  testId="CreateTaskDialog-dayPlan-select"
                  value={field.value}
                  onChange={field.onChange}
                  onBlur={field.onBlur}
                  options={[
                    { value: 'none', label: 'No day plan' },
                    { value: 'new', label: 'New day plan from the entries below' },
                    ...planList.map((p) => ({ value: p.id, label: p.name })),
                  ]}
                />
              )}
            />
            {values.dayPlan === 'new' && (
              <Box role="list" aria-label="Day plan entries" sx={{ display: 'grid', gap: 1.5 }}>
                {entries.fields.map((f, i) => (
                  <Box
                    key={f.id}
                    role="listitem"
                    data-testid="CreateTaskDialog-entry-container"
                    data-itemid={String(i)}
                    sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, alignItems: 'flex-start' }}
                  >
                    <Controller
                      name={`entries.${i}.time`}
                      control={control}
                      render={({ field, fieldState }) => (
                        <TextField
                          type="time"
                          label={`Entry ${i + 1} time`}
                          {...field}
                          size="small"
                          sx={{ width: 150 }}
                          error={Boolean(fieldState.error)}
                          helperText={fieldState.error?.message}
                          slotProps={{
                            inputLabel: { shrink: true },
                            htmlInput: { 'data-testid': 'CreateTaskDialog-entryTime-input', 'data-itemid': String(i) },
                          }}
                        />
                      )}
                    />
                    <Box sx={{ flex: '1 1 180px', minWidth: 0 }}>
                      <Controller
                        name={`entries.${i}.command`}
                        control={control}
                        render={({ field }) => (
                          <SelectField
                            label={`Entry ${i + 1} command`}
                            testId="CreateTaskDialog-entryCommand-select"
                            value={field.value}
                            onChange={field.onChange}
                            onBlur={field.onBlur}
                            options={commandOptions}
                          />
                        )}
                      />
                    </Box>
                    <Tooltip title={`Remove entry ${i + 1}`}>
                      <IconButton
                        aria-label={`Remove entry ${i + 1}`}
                        onClick={() => entries.remove(i)}
                        data-testid="CreateTaskDialog-removeEntry-button"
                        data-itemid={String(i)}
                      >
                        <DeleteIcon />
                      </IconButton>
                    </Tooltip>
                  </Box>
                ))}
                {formState.errors.entries?.message && (
                  <Typography color="error" variant="body2" role="alert">
                    {formState.errors.entries.message}
                  </Typography>
                )}
                <Box>
                  <Button
                    startIcon={<AddIcon />}
                    onClick={() => entries.append({ time: '12:00', command: TASK_COMMANDS[0] })}
                    data-testid="CreateTaskDialog-addEntry-button"
                  >
                    Add entry
                  </Button>
                </Box>
              </Box>
            )}
            {pickedPlan && (
              <DataTable
                testId="CreateTaskDialog-planEntries-table"
                caption={`Entries of ${pickedPlan.name}`}
                rows={pickedPlan.entries.map((e, i) => ({ ...e, key: String(i) }))}
                rowKey={(e) => e.key}
                columns={[
                  { key: 'time', header: 'Time', render: (e) => e.time },
                  { key: 'command', header: 'Command', render: (e) => e.command },
                ]}
              />
            )}
            {values.dayPlan === 'none' && (
              <Typography variant="body2" color="text.secondary">
                The task runs its command once per run, with no day plan.
              </Typography>
            )}
          </Box>

          <Box sx={{ display: tab === 'preview' ? 'grid' : 'none', gap: 2, gridTemplateColumns: 'minmax(0, 1fr)' }}>
            <Typography variant="body2" data-testid="CreateTaskDialog-summary-display">
              {(values.name || 'This task').trim()} runs {values.command} on {targetLabel}. Times are in {tz}.
            </Typography>
            <DataTable
              testId="CreateTaskDialog-preview-table"
              caption="The task's next runs"
              rows={runs}
              rowKey={(r) => r.key}
              emptyText="Pick a start date and time to see the runs"
              columns={[
                { key: 'n', header: 'Run', render: (r) => runs.indexOf(r) + 1 },
                { key: 'date', header: 'Date', render: (r) => formatInOrg(r.startIso, 'ddd YYYY-MM-DD') },
                { key: 'start', header: 'Starts', render: (r) => formatInOrg(r.startIso, 'HH:mm') },
                {
                  key: 'end',
                  header: 'Ends',
                  render: (r) =>
                    formatInOrg(
                      dayjs
                        .utc(r.startIso)
                        .add(values.durationMinutes || 0, 'minute')
                        .toISOString(),
                      'HH:mm',
                    ),
                },
                { key: 'target', header: 'Target', render: () => targetLabel },
                { key: 'command', header: 'Command', render: () => values.command },
              ]}
            />
            {planEntries.length > 0 && (
              <DataTable
                testId="CreateTaskDialog-previewPlan-table"
                caption="Day plan entries each run follows"
                rows={planEntries.map((e, i) => ({ ...e, key: String(i) }))}
                rowKey={(e) => e.key}
                columns={[
                  { key: 'time', header: 'Time', render: (e) => e.time },
                  { key: 'command', header: 'Command', render: (e) => e.command },
                ]}
              />
            )}
          </Box>
          <button type="submit" hidden aria-hidden tabIndex={-1} />
        </Box>
      </DialogContent>
      <DialogActions sx={{ flexWrap: 'wrap', gap: 1 }}>
        <Button onClick={onClose} data-testid="CreateTaskDialog-cancel-button">
          Cancel
        </Button>
        <Button
          variant="contained"
          onClick={() => void submit()}
          disabled={busy}
          data-testid="CreateTaskDialog-submit-button"
          startIcon={
            busy ? <CircularProgress size={16} aria-label="Creating task" data-testid="CreateTaskDialog-submit-spinner" /> : undefined
          }
        >
          Create task
        </Button>
      </DialogActions>
    </Dialog>
  );
});
