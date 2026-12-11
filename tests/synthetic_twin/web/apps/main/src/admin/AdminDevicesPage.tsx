import { NumberField, PageTitle, SelectField, ToggleItemsField, useToast } from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import { Box, Button, FormControlLabel, Paper, Switch, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect } from 'react';
import { Controller, useForm } from 'react-hook-form';
import { z } from 'zod';
import { useBlockClose, useWindowTitle } from '../bridge/shell';
import { GROUP_MODES } from '../devices/CreateGroupDialog';
import { useGroupsQuery } from '../graphql/hooks';
import { useStores } from '../stores/useStores';

const schema = z.object({
  autoApprove: z.boolean(),
  defaultGroupId: z.string(),
  defaultMode: z.enum(['Auto', 'Manual', 'Off']),
  firmwareChannel: z.enum(['stable', 'preview']),
  heartbeatSeconds: z
    .number({ error: 'Enter seconds from 10 to 600' })
    .int('Whole seconds only')
    .min(10, 'At least 10 seconds')
    .max(600, 'At most 600 seconds'),
});
type ProvisioningForm = z.infer<typeof schema>;

const DEFAULTS: ProvisioningForm = {
  autoApprove: false,
  defaultGroupId: '',
  defaultMode: 'Auto',
  firmwareChannel: 'stable',
  heartbeatSeconds: 60,
};

// The GraphQL schema has no operation for these settings, so they are kept in this browser, per org.
const storageKey = (organizationId: string) => `atlas.provisioning.${organizationId}`;

function load(organizationId: string): ProvisioningForm {
  try {
    const parsed = schema.safeParse(JSON.parse(localStorage.getItem(storageKey(organizationId)) ?? 'null'));
    return parsed.success ? parsed.data : DEFAULTS;
  } catch {
    return DEFAULTS;
  }
}

/** `/admin/devices`: how new units join the fleet (approval, default group and mode, firmware, heartbeat). */
export const AdminDevicesPage = observer(function AdminDevicesPage() {
  useWindowTitle('Device provisioning');
  const { sessionStore } = useStores();
  const organizationId = sessionStore.organizationId;
  const toast = useToast();
  const groups = useGroupsQuery({ variables: { organizationId } });
  const { control, handleSubmit, reset, formState } = useForm<ProvisioningForm>({
    resolver: zodResolver(schema),
    defaultValues: load(organizationId),
  });
  useEffect(() => reset(load(organizationId)), [organizationId, reset]);
  useBlockClose(formState.isDirty, 'Unsaved provisioning settings');

  const save = handleSubmit((values) => {
    localStorage.setItem(storageKey(organizationId), JSON.stringify(values));
    reset(values);
    toast.show('Provisioning settings saved', 'success');
  });
  const err = (name: keyof ProvisioningForm) => formState.errors[name]?.message;
  const groupOptions = [{ value: '', label: 'No group' }, ...(groups.data?.groups ?? []).map((g) => ({ value: g.id, label: g.name }))];

  return (
    <>
      <PageTitle title="Device provisioning" />
      <Paper
        variant="outlined"
        component="form"
        noValidate
        aria-label="Provisioning settings"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
        sx={{ p: 2, display: 'grid', gap: 2, maxWidth: 640, gridTemplateColumns: 'minmax(0, 1fr)' }}
      >
        <Typography variant="body2" color="text.secondary">
          These settings apply to units added to {sessionStore.organizationName || 'this organization'} from now on.
        </Typography>
        <Controller
          name="autoApprove"
          control={control}
          render={({ field }) => (
            <FormControlLabel
              label="Approve new units automatically"
              control={
                <Switch
                  checked={field.value}
                  onChange={(e) => field.onChange(e.target.checked)}
                  onBlur={field.onBlur}
                  slotProps={{ input: { 'data-testid': 'AdminDevices-autoApprove-switch' } as object }}
                />
              }
            />
          )}
        />
        <Controller
          name="defaultGroupId"
          control={control}
          render={({ field }) => (
            <SelectField
              label="Default group"
              testId="AdminDevices-defaultGroup-select"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              options={groupOptions}
            />
          )}
        />
        <Controller
          name="defaultMode"
          control={control}
          render={({ field }) => (
            <ToggleItemsField
              label="Default mode"
              testId="AdminDevices-defaultMode-toggle"
              items={GROUP_MODES}
              exclusive
              value={[field.value]}
              onChange={(v) => field.onChange(v[0] ?? field.value)}
            />
          )}
        />
        <Controller
          name="firmwareChannel"
          control={control}
          render={({ field }) => (
            <SelectField
              label="Firmware channel"
              testId="AdminDevices-firmwareChannel-select"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              options={[
                { value: 'stable', label: 'Stable' },
                { value: 'preview', label: 'Preview' },
              ]}
            />
          )}
        />
        <Controller
          name="heartbeatSeconds"
          control={control}
          render={({ field }) => (
            <NumberField
              label="Heartbeat interval"
              testId="AdminDevices-heartbeat-input"
              value={field.value}
              onChange={(v) => field.onChange(v ?? Number.NaN)}
              onBlur={field.onBlur}
              inputRef={field.ref}
              min={10}
              max={600}
              unit="seconds"
              error={err('heartbeatSeconds')}
            />
          )}
        />
        <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1 }}>
          <Button type="submit" variant="contained" data-testid="AdminDevices-save-button">
            Save
          </Button>
          <Button disabled={!formState.isDirty} onClick={() => reset(load(organizationId))} data-testid="AdminDevices-reset-button">
            Discard changes
          </Button>
        </Box>
      </Paper>
    </>
  );
});
