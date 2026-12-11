import { ChipMultiSelect, ConfirmDialog, ToggleItemsField } from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import { Box, TextField } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { Controller, useForm } from 'react-hook-form';
import { z } from 'zod';
import { useCreateGroupMutation } from '../graphql/hooks';
import type { Unit } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { useRunAction } from '../ui/useRunAction';

/** A group's operating modes. */
export const GROUP_MODES = ['Auto', 'Manual', 'Off'].map((m) => ({ id: m, label: m }));

const schema = z.object({
  name: z.string().trim().min(1, 'Give the group a name').max(40, 'At most 40 characters'),
  unitIds: z.array(z.string()),
  mode: z.enum(['Auto', 'Manual', 'Off']),
});
type GroupForm = z.infer<typeof schema>;
const EMPTY: GroupForm = { name: '', unitIds: [], mode: 'Auto' };

/**
 * "Create group" (`CreateGroupDialog-container`). Planted quirk 2: Cancel only closes the dialog and does not reset
 * the form, so the old input is still there when it opens again. A successful create does reset it.
 */
export const CreateGroupDialog = observer(function CreateGroupDialog({
  open,
  onClose,
  units,
}: {
  open: boolean;
  onClose: () => void;
  units: Unit[];
}) {
  const { sessionStore } = useStores();
  const run = useRunAction();
  const [createGroup] = useCreateGroupMutation({ refetchQueries: ['Groups'] });
  const { control, handleSubmit, reset, formState } = useForm<GroupForm>({ resolver: zodResolver(schema), defaultValues: EMPTY });

  const create = handleSubmit(async (values) => {
    const input = { organizationId: sessionStore.organizationId, ...values, name: values.name.trim() };
    const ok = await run(() => createGroup({ variables: { input } }), `Group "${input.name}" created`);
    if (ok) {
      reset(EMPTY);
      onClose();
    }
  });

  return (
    <ConfirmDialog
      name="CreateGroup"
      open={open}
      title="Create group"
      confirmLabel="Create"
      onConfirm={() => void create()}
      onCancel={onClose}
    >
      <Box sx={{ display: 'grid', gap: 2, pt: 1, gridTemplateColumns: 'minmax(0, 1fr)' }}>
        <Controller
          name="name"
          control={control}
          render={({ field }) => (
            <TextField
              label="Group name"
              {...field}
              error={Boolean(formState.errors.name)}
              helperText={formState.errors.name?.message}
              fullWidth
              slotProps={{ htmlInput: { 'data-testid': 'CreateGroupDialog-name-input', maxLength: 60 } }}
            />
          )}
        />
        <Controller
          name="unitIds"
          control={control}
          render={({ field }) => (
            <ChipMultiSelect
              label="Units"
              testId="CreateGroupDialog-units-input"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              options={units.map((u) => ({ id: u.id, label: u.name }))}
              placeholder="Pick units"
            />
          )}
        />
        <Controller
          name="mode"
          control={control}
          render={({ field }) => (
            <ToggleItemsField
              label="Mode"
              testId="CreateGroupDialog-mode-toggle"
              items={GROUP_MODES}
              exclusive
              value={[field.value]}
              onChange={(v) => field.onChange(v[0] ?? 'Auto')}
            />
          )}
        />
      </Box>
    </ConfirmDialog>
  );
});
