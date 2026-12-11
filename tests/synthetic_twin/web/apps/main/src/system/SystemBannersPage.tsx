import { DataTable, EmptyState, LoadingSpinner, PageTitle, SelectField } from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import { postToShell } from '@atlas/module-messaging';
import AddIcon from '@mui/icons-material/Add';
import { Alert, Box, Button, Chip, FormControlLabel, Paper, Switch, TextField, Typography, type AlertColor } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { Controller, useForm, useWatch } from 'react-hook-form';
import { z } from 'zod';
import { useBlockClose, useWindowTitle } from '../bridge/shell';
import { useSaveSystemBannerMutation, useSystemBannersQuery } from '../graphql/hooks';
import type { Banner } from '../graphql/types';
import { formatInOrg } from '../time';
import { useRunAction } from '../ui/useRunAction';

/** The severities the server accepts for a banner. */
const SEVERITIES = [
  { value: 'info', label: 'Info' },
  { value: 'warning', label: 'Warning' },
  { value: 'error', label: 'Error' },
  { value: 'success', label: 'Success' },
];

const schema = z.object({
  id: z.string().nullable(),
  message: z.string().trim().min(1, 'Write the message people will see').max(300, 'At most 300 characters'),
  severity: z.enum(['info', 'warning', 'error', 'success']),
  active: z.boolean(),
});
type BannerForm = z.infer<typeof schema>;
const EMPTY: BannerForm = { id: null, message: '', severity: 'info', active: true };
const toForm = (b: Banner): BannerForm => ({
  id: b.id,
  message: b.message,
  severity: schema.shape.severity.safeParse(b.severity).data ?? 'info',
  active: b.active,
});

/** `/system/banners`: global banners with a live preview; saving tells the shell to refresh its banner. */
export const SystemBannersPage = observer(function SystemBannersPage() {
  useWindowTitle('Banners');
  const run = useRunAction();
  const { data, loading } = useSystemBannersQuery();
  const banners = data?.systemBanners ?? [];
  const [saveSystemBanner, saving] = useSaveSystemBannerMutation({ refetchQueries: ['SystemBanners'] });
  const { control, handleSubmit, reset, formState } = useForm<BannerForm>({ resolver: zodResolver(schema), defaultValues: EMPTY });
  const draft = useWatch({ control }) as BannerForm;
  useBlockClose(formState.isDirty, 'Unsaved banner');

  const save = handleSubmit(async (v) => {
    const input = { id: v.id, message: v.message.trim(), severity: v.severity, active: v.active };
    const result = await run(() => saveSystemBanner({ variables: { input } }), 'Banner saved');
    const saved = result?.data?.saveSystemBanner;
    if (!saved) return;
    reset(toForm(saved));
    postToShell('main', { type: 'cacheRevalidation', entities: ['banners'] });
  });

  return (
    <>
      <PageTitle
        title="Banners"
        totalCount={banners.length}
        actions={
          <Button variant="outlined" startIcon={<AddIcon />} onClick={() => reset(EMPTY)} data-testid="SystemBanners-new-button">
            New banner
          </Button>
        }
      />
      <Box
        sx={{
          display: 'grid',
          gap: 2,
          gridTemplateColumns: { xs: 'minmax(0, 1fr)', lg: 'minmax(0, 3fr) minmax(0, 2fr)' },
          alignItems: 'start',
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          {loading && banners.length === 0 && <LoadingSpinner name="SystemBanners" label="Loading banners" />}
          {!loading && banners.length === 0 && (
            <EmptyState testId="SystemBanners-empty-container" title="No banners yet." description="Write one in the form." />
          )}
          {banners.length > 0 && (
            <DataTable<Banner>
              testId="SystemBanners-list-table"
              caption="Banners"
              rows={banners}
              rowKey={(b) => b.id}
              columns={[
                {
                  key: 'message',
                  header: 'Message',
                  render: (b) => <Box sx={{ overflowWrap: 'anywhere', minWidth: 160 }}>{b.message}</Box>,
                },
                { key: 'severity', header: 'Severity', render: (b) => SEVERITIES.find((s) => s.value === b.severity)?.label ?? b.severity },
                {
                  key: 'active',
                  header: 'Shown',
                  render: (b) => (
                    <Chip size="small" label={b.active ? 'Active' : 'Off'} color={b.active ? 'success' : 'default'} variant="outlined" />
                  ),
                },
                {
                  key: 'updated',
                  header: 'Updated',
                  render: (b) => (
                    <Box component="span" sx={{ whiteSpace: 'nowrap' }}>
                      {formatInOrg(b.updatedAt)}
                    </Box>
                  ),
                },
                {
                  key: 'edit',
                  header: 'Edit',
                  render: (b) => (
                    <Button
                      size="small"
                      onClick={() => reset(toForm(b))}
                      aria-label={`Edit banner ${b.id}`}
                      data-testid="SystemBanners-edit-button"
                      data-itemid={b.id}
                    >
                      Edit
                    </Button>
                  ),
                },
              ]}
            />
          )}
        </Box>
        <Paper
          variant="outlined"
          component="form"
          noValidate
          aria-labelledby="banner-form-title"
          data-testid="BannerForm-container"
          data-itemid={draft.id ?? 'new'}
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
          sx={{ p: 2, display: 'grid', gap: 2, minWidth: 0, gridTemplateColumns: 'minmax(0, 1fr)' }}
        >
          <Typography id="banner-form-title" variant="h6" component="h2">
            {draft.id ? `Edit banner ${draft.id}` : 'New banner'}
          </Typography>
          <Controller
            name="message"
            control={control}
            render={({ field }) => (
              <TextField
                label="Message"
                {...field}
                multiline
                minRows={2}
                fullWidth
                error={Boolean(formState.errors.message)}
                helperText={formState.errors.message?.message ?? `${field.value.length}/300`}
                slotProps={{ htmlInput: { 'data-testid': 'BannerForm-message-input', maxLength: 300 } }}
              />
            )}
          />
          <Controller
            name="severity"
            control={control}
            render={({ field }) => (
              <SelectField
                label="Severity"
                testId="BannerForm-severity-select"
                value={field.value}
                onChange={field.onChange}
                onBlur={field.onBlur}
                options={SEVERITIES}
              />
            )}
          />
          <Controller
            name="active"
            control={control}
            render={({ field }) => (
              <FormControlLabel
                label="Show in the shell"
                control={
                  <Switch
                    checked={field.value}
                    onChange={(e) => field.onChange(e.target.checked)}
                    onBlur={field.onBlur}
                    slotProps={{ input: { 'data-testid': 'BannerForm-active-switch' } as object }}
                  />
                }
              />
            )}
          />
          <Box component="section" aria-label="Banner preview" data-testid="BannerPreview-container" data-severity={draft.severity}>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 0.5 }}>
              Preview{draft.active ? '' : ': the shell does not show inactive banners'}
            </Typography>
            <Alert
              severity={draft.severity as AlertColor}
              sx={{ opacity: draft.active ? 1 : 0.6, overflowWrap: 'anywhere' }}
              data-testid="BannerPreview-message-display"
            >
              {draft.message?.trim() || 'Your message appears here.'}
            </Alert>
          </Box>
          <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1 }}>
            <Button type="submit" variant="contained" disabled={saving.loading} data-testid="BannerForm-save-button">
              Save banner
            </Button>
            <Button disabled={!formState.isDirty} onClick={() => reset()} data-testid="BannerForm-reset-button">
              Discard changes
            </Button>
          </Box>
        </Paper>
      </Box>
    </>
  );
});
