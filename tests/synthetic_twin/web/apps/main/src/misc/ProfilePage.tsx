import { PageTitle } from '@atlas/components';
import { postToShell, type ColorSchemeMode } from '@atlas/module-messaging';
import { zodResolver } from '@hookform/resolvers/zod';
import { Box, Button, FormControl, FormControlLabel, FormLabel, Paper, Radio, RadioGroup, TextField, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { Controller, useForm } from 'react-hook-form';
import { z } from 'zod';
import { useWindowTitle } from '../bridge/shell';
import { UnitFacts } from '../devices/UnitFacts';
import { useChangePasswordMutation, useUpdateProfilePreferencesMutation } from '../graphql/hooks';
import { useStores } from '../stores/useStores';
import { useRunAction } from '../ui/useRunAction';

const SCHEMES: { id: ColorSchemeMode; label: string }[] = [
  { id: 'system', label: 'Same as my device' },
  { id: 'light', label: 'Light' },
  { id: 'dark', label: 'Dark' },
];

const passwordSchema = z
  .object({
    current: z.string().min(1, 'Enter your current password'),
    next: z.string().min(8, 'Use at least 8 characters').max(128, 'At most 128 characters'),
    confirm: z.string().min(1, 'Type the new password again'),
  })
  .refine((v) => v.next === v.confirm, { path: ['confirm'], message: 'The new passwords do not match' })
  .refine((v) => v.next !== v.current, { path: ['next'], message: 'Pick a password different from the current one' });
type PasswordForm = z.infer<typeof passwordSchema>;
const EMPTY: PasswordForm = { current: '', next: '', confirm: '' };

/** `/profile`: the signed-in user's appearance (synced to the shell) and password. Allowed for readonly too. */
export const ProfilePage = observer(function ProfilePage() {
  useWindowTitle('Profile');
  const { sessionStore } = useStores();
  const run = useRunAction();
  const [updateProfilePreferences] = useUpdateProfilePreferencesMutation();
  const [changePassword, changing] = useChangePasswordMutation();
  const { control, handleSubmit, reset, formState } = useForm<PasswordForm>({
    resolver: zodResolver(passwordSchema),
    defaultValues: EMPTY,
  });

  const pickScheme = (mode: ColorSchemeMode) => {
    sessionStore.setColorScheme(mode);
    postToShell('main', { type: 'colorScheme', mode });
    void run(() => updateProfilePreferences({ variables: { colorScheme: mode } }), 'Appearance saved');
  };
  const submit = handleSubmit(async (v) => {
    const ok = await run(() => changePassword({ variables: { current: v.current, next: v.next } }), 'Password changed');
    if (ok) reset(EMPTY);
  });
  const err = (name: keyof PasswordForm) => formState.errors[name]?.message;
  const passwordField = (name: keyof PasswordForm, label: string, autoComplete: string, help?: string) => (
    <Controller
      name={name}
      control={control}
      render={({ field }) => (
        <TextField
          type="password"
          label={label}
          {...field}
          fullWidth
          autoComplete={autoComplete}
          error={Boolean(err(name))}
          helperText={err(name) ?? help}
          slotProps={{ htmlInput: { 'data-testid': `Profile-${name}Password-input`, maxLength: 128 } }}
        />
      )}
    />
  );

  return (
    <>
      <PageTitle title="Profile" />
      <Box
        sx={{
          display: 'grid',
          gap: 2,
          gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'repeat(2, minmax(0, 1fr))' },
          alignItems: 'start',
        }}
      >
        <Paper variant="outlined" component="section" aria-labelledby="profile-account-title" sx={{ p: 2, minWidth: 0 }}>
          <Typography id="profile-account-title" variant="h6" component="h2" sx={{ mb: 1 }}>
            Account
          </Typography>
          <UnitFacts
            testIdPrefix="Profile"
            items={[
              { key: 'username', label: 'Username', value: sessionStore.username },
              { key: 'role', label: 'Role', value: sessionStore.persona === 'admin' ? 'Administrator' : 'Read only' },
              { key: 'organization', label: 'Organization', value: sessionStore.organizationName },
              { key: 'timezone', label: 'Time zone', value: sessionStore.timezone },
            ]}
          />
          <FormControl component="fieldset" sx={{ mt: 2 }}>
            <FormLabel component="legend" id="profile-appearance-label">
              Appearance
            </FormLabel>
            <RadioGroup
              aria-labelledby="profile-appearance-label"
              value={sessionStore.colorScheme}
              row
              onChange={(e) => pickScheme(e.target.value as ColorSchemeMode)}
            >
              {SCHEMES.map((s) => (
                <FormControlLabel
                  key={s.id}
                  value={s.id}
                  label={s.label}
                  control={<Radio slotProps={{ input: { 'data-testid': 'Profile-colorScheme-radio', 'data-itemid': s.id } as object }} />}
                />
              ))}
            </RadioGroup>
          </FormControl>
        </Paper>
        <Paper
          variant="outlined"
          component="form"
          noValidate
          aria-labelledby="profile-password-title"
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
          sx={{ p: 2, display: 'grid', gap: 2, minWidth: 0, gridTemplateColumns: 'minmax(0, 1fr)' }}
        >
          <Typography id="profile-password-title" variant="h6" component="h2">
            Change password
          </Typography>
          <input type="text" name="username" autoComplete="username" value={sessionStore.username} readOnly hidden />
          {passwordField('current', 'Current password', 'current-password')}
          {passwordField('next', 'New password', 'new-password', 'At least 8 characters')}
          {passwordField('confirm', 'Confirm new password', 'new-password')}
          <Box>
            <Button type="submit" variant="contained" disabled={changing.loading} data-testid="Profile-changePassword-button">
              Change password
            </Button>
          </Box>
        </Paper>
      </Box>
    </>
  );
});
