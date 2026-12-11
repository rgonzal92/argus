import { EmptyState, LoadingSpinner, PageTitle, SelectField } from '@atlas/components';
import { Paper, TextField, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect, useState } from 'react';
import { z } from 'zod';
import { useWindowTitle } from '../bridge/shell';
import { useAdminOrganizationQuery, useUpdateOrganizationFieldMutation } from '../graphql/hooks';
import type { Organization } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { useRunAction } from '../ui/useRunAction';

/** Time zones an org can pick (the seeded ones first). */
const TIME_ZONES = [
  'America/Chicago',
  'UTC',
  'America/New_York',
  'America/Denver',
  'America/Los_Angeles',
  'America/Phoenix',
  'Europe/London',
  'Europe/Berlin',
  'Asia/Tokyo',
  'Australia/Sydney',
];

type FieldName = 'name' | 'address' | 'contactEmail' | 'alarmDelayMinutes' | 'timezone';

const RULES: Record<FieldName, z.ZodType<string>> = {
  name: z.string().trim().min(1, 'Enter a name').max(120, 'At most 120 characters'),
  address: z.string().trim().min(1, 'Enter an address').max(120, 'At most 120 characters'),
  contactEmail: z.string().trim().email('Enter an email address, for example ops@example.test'),
  alarmDelayMinutes: z
    .string()
    .regex(/^\d+$/, 'Enter whole minutes from 0 to 120')
    .refine((v) => Number(v) <= 120, 'At most 120 minutes'),
  timezone: z.string().min(1, 'Pick a time zone'),
};

const LABELS: Record<FieldName, string> = {
  name: 'Organization name',
  address: 'Address',
  contactEmail: 'Contact email',
  alarmDelayMinutes: 'Alarm delay (minutes)',
  timezone: 'Time zone',
};

const fieldValue = (org: Organization, field: FieldName) => String(org[field]);

/** One field that saves itself on blur (`UpdateOrganizationField`) when its value changed and is valid. */
const BlurField = observer(function BlurField({ org, field }: { org: Organization; field: FieldName }) {
  const { sessionStore } = useStores();
  const run = useRunAction();
  const [updateOrganizationField, update] = useUpdateOrganizationFieldMutation();
  const saved = fieldValue(org, field);
  const [draft, setDraft] = useState(saved);
  const [error, setError] = useState<string | undefined>();
  useEffect(() => {
    setDraft(saved);
    setError(undefined);
  }, [saved, org.id]);

  const label = LABELS[field];
  const save = async () => {
    const value = draft.trim();
    if (value === saved) {
      setDraft(saved);
      setError(undefined);
      return;
    }
    const check = RULES[field].safeParse(value);
    if (!check.success) {
      setError(check.error.issues[0]?.message);
      return;
    }
    setError(undefined);
    const ok = await run(() => updateOrganizationField({ variables: { id: org.id, field, value } }), `${label} saved`);
    if (!ok) setDraft(saved);
    else if (field === 'timezone' && org.id === sessionStore.organizationId) sessionStore.setOrganization(org.id, value);
  };
  const helper = error ?? (update.loading ? 'Saving' : 'Saves when you leave the field');
  const testId = `AdminOrganization-${field}-${field === 'timezone' ? 'select' : 'input'}`;

  if (field === 'timezone') {
    const options = (TIME_ZONES.includes(saved) ? TIME_ZONES : [saved, ...TIME_ZONES]).map((z) => ({ value: z, label: z }));
    return (
      <SelectField
        label={label}
        testId={testId}
        value={draft}
        onChange={setDraft}
        onBlur={() => void save()}
        options={options}
        error={error}
        helperText={helper}
      />
    );
  }
  return (
    <TextField
      label={label}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={() => void save()}
      onKeyDown={(e) => {
        if (e.key === 'Enter') (e.target as HTMLInputElement).blur();
        if (e.key === 'Escape') setDraft(saved);
      }}
      type={field === 'contactEmail' ? 'email' : field === 'alarmDelayMinutes' ? 'number' : 'text'}
      error={Boolean(error)}
      helperText={helper}
      fullWidth
      size="small"
      slotProps={{
        htmlInput: {
          'data-testid': testId,
          'aria-busy': update.loading,
          ...(field === 'alarmDelayMinutes' ? { min: 0, max: 120, step: 1, inputMode: 'numeric' } : { maxLength: 120 }),
        },
      }}
    />
  );
});

/** `/admin/organization`: the active org's details. There is no Save button: each field saves on blur. */
export const AdminOrganizationPage = observer(function AdminOrganizationPage() {
  useWindowTitle('Organization');
  const { sessionStore } = useStores();
  const { data, loading } = useAdminOrganizationQuery({ variables: { id: sessionStore.organizationId } });
  const org = data?.adminOrganization ?? null;
  return (
    <>
      <PageTitle title="Organization" />
      {loading && !org && <LoadingSpinner name="AdminOrganization" label="Loading the organization" />}
      {!loading && !org && <EmptyState testId="AdminOrganization-empty-container" title="This organization could not be found." />}
      {org && (
        <Paper
          variant="outlined"
          component="form"
          aria-label="Organization details"
          noValidate
          data-testid="AdminOrganization-form-container"
          data-itemid={org.id}
          onSubmit={(e) => e.preventDefault()}
          sx={{ p: 2, display: 'grid', gap: 2, maxWidth: 640, gridTemplateColumns: 'minmax(0, 1fr)' }}
        >
          <Typography variant="body2" color="text.secondary">
            Changes save on their own when you leave a field. Organization id: {org.id}.
          </Typography>
          {(['name', 'address', 'contactEmail', 'alarmDelayMinutes', 'timezone'] as FieldName[]).map((f) => (
            <BlurField key={f} org={org} field={f} />
          ))}
        </Paper>
      )}
    </>
  );
});
