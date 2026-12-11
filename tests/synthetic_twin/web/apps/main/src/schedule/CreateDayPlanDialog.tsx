import { ConfirmDialog, SelectField } from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import AddIcon from '@mui/icons-material/Add';
import DeleteIcon from '@mui/icons-material/Delete';
import { Box, Button, IconButton, TextField, Tooltip, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect } from 'react';
import { Controller, useFieldArray, useForm } from 'react-hook-form';
import { z } from 'zod';
import { useCreateDayPlanMutation } from '../graphql/hooks';
import { useStores } from '../stores/useStores';
import { useRunAction } from '../ui/useRunAction';
import { TASK_COMMANDS } from './calendar';

const schema = z.object({
  name: z.string().trim().min(1, 'Give the day plan a name').max(60, 'At most 60 characters'),
  entries: z
    .array(
      z.object({
        time: z.string().regex(/^([01]\d|2[0-3]):[0-5]\d$/, 'Use HH:mm, for example 06:30'),
        command: z.string().min(1, 'Pick a command'),
      }),
    )
    .min(1, 'Add at least one entry'),
});
type PlanForm = z.infer<typeof schema>;
const empty = (): PlanForm => ({
  name: '',
  entries: [
    { time: '06:00', command: 'Set mode Comfort' },
    { time: '19:00', command: 'Set mode Eco' },
  ],
});

/** "Create day plan" (`CreateDayPlanDialog-container`): a name and time + command entries. */
export const CreateDayPlanDialog = observer(function CreateDayPlanDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { sessionStore } = useStores();
  const run = useRunAction();
  const [createDayPlan, created] = useCreateDayPlanMutation({ refetchQueries: ['DayPlans'] });
  const { control, handleSubmit, reset, formState } = useForm<PlanForm>({ resolver: zodResolver(schema), defaultValues: empty() });
  const entries = useFieldArray({ control, name: 'entries' });
  const options = TASK_COMMANDS.map((c) => ({ value: c, label: c }));

  useEffect(() => {
    if (open) reset(empty());
  }, [open, reset]);

  const create = handleSubmit(async (v) => {
    const input = { organizationId: sessionStore.organizationId, name: v.name.trim(), entries: v.entries };
    const ok = await run(() => createDayPlan({ variables: { input } }), `Day plan "${input.name}" created`);
    if (ok) onClose();
  });

  return (
    <ConfirmDialog
      name="CreateDayPlan"
      open={open}
      title="Create day plan"
      confirmLabel="Create"
      busy={created.loading}
      onConfirm={() => void create()}
      onCancel={onClose}
    >
      <Box sx={{ display: 'grid', gap: 2, pt: 1, gridTemplateColumns: 'minmax(0, 1fr)' }}>
        <Controller
          name="name"
          control={control}
          render={({ field }) => (
            <TextField
              label="Day plan name"
              {...field}
              error={Boolean(formState.errors.name)}
              helperText={formState.errors.name?.message}
              fullWidth
              slotProps={{ htmlInput: { 'data-testid': 'CreateDayPlanDialog-name-input', maxLength: 60 } }}
            />
          )}
        />
        <Box role="list" aria-label="Entries" sx={{ display: 'grid', gap: 1.5 }}>
          {entries.fields.map((f, i) => (
            <Box
              key={f.id}
              role="listitem"
              data-testid="CreateDayPlanDialog-entry-container"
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
                      htmlInput: { 'data-testid': 'CreateDayPlanDialog-entryTime-input', 'data-itemid': String(i) },
                    }}
                  />
                )}
              />
              <Box sx={{ flex: '1 1 160px', minWidth: 0 }}>
                <Controller
                  name={`entries.${i}.command`}
                  control={control}
                  render={({ field }) => (
                    <SelectField
                      label={`Entry ${i + 1} command`}
                      testId="CreateDayPlanDialog-entryCommand-select"
                      value={field.value}
                      onChange={field.onChange}
                      onBlur={field.onBlur}
                      options={options}
                    />
                  )}
                />
              </Box>
              <Tooltip title={`Remove entry ${i + 1}`}>
                <IconButton
                  aria-label={`Remove entry ${i + 1}`}
                  onClick={() => entries.remove(i)}
                  data-testid="CreateDayPlanDialog-removeEntry-button"
                  data-itemid={String(i)}
                >
                  <DeleteIcon />
                </IconButton>
              </Tooltip>
            </Box>
          ))}
        </Box>
        {formState.errors.entries?.message && (
          <Typography color="error" variant="body2" role="alert">
            {formState.errors.entries.message}
          </Typography>
        )}
        <Box>
          <Button
            startIcon={<AddIcon />}
            onClick={() => entries.append({ time: '12:00', command: TASK_COMMANDS[0] })}
            data-testid="CreateDayPlanDialog-addEntry-button"
          >
            Add entry
          </Button>
        </Box>
      </Box>
    </ConfirmDialog>
  );
});
