import { EmptyState, LoadingSpinner, PageTitle } from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import {
  Box,
  Button,
  Paper,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect } from 'react';
import { Controller, useFieldArray, useForm } from 'react-hook-form';
import { z } from 'zod';
import { useBlockClose, useWindowTitle } from '../bridge/shell';
import { useAdminAlertRulesQuery, useSaveAdminAlertRulesMutation } from '../graphql/hooks';
import type { AlertRule } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { useRunAction } from '../ui/useRunAction';

const schema = z.object({
  rules: z.array(
    z.object({
      id: z.string(),
      name: z.string().trim().min(1, 'Enter a name').max(60, 'At most 60 characters'),
      threshold: z.number({ error: 'Enter a number' }).min(-50, 'At least -50').max(500, 'At most 500'),
      enabled: z.boolean(),
      notify: z.string().trim().email('Enter an email address'),
    }),
  ),
});
type RulesForm = z.infer<typeof schema>;

/** The rules without Apollo's `__typename`, as `AlertRuleInput` wants them. */
const toForm = (rules: AlertRule[]): RulesForm => ({
  rules: rules.map(({ id, name, threshold, enabled, notify }) => ({ id, name, threshold, enabled, notify })),
});

/**
 * `/admin/alerts`: the org's alert rules. Planted quirk 3: Save says "Alert rules saved", but the server stores
 * nothing, so a reload shows the old values. The page keeps showing the edited values until then.
 */
export const AdminAlertsPage = observer(function AdminAlertsPage() {
  useWindowTitle('Alert rules');
  const { sessionStore } = useStores();
  const organizationId = sessionStore.organizationId;
  const run = useRunAction();
  const { data, loading } = useAdminAlertRulesQuery({ variables: { organizationId } });
  const [saveAdminAlertRules, saving] = useSaveAdminAlertRulesMutation();
  const { control, handleSubmit, reset, formState } = useForm<RulesForm>({ resolver: zodResolver(schema), defaultValues: { rules: [] } });
  const rules = useFieldArray({ control, name: 'rules', keyName: 'key' });
  const serverRules = data?.adminAlertRules;
  useEffect(() => {
    if (serverRules) reset(toForm(serverRules));
  }, [serverRules, reset]);
  useBlockClose(formState.isDirty, 'Unsaved alert rules');

  const save = handleSubmit(async (values) => {
    const input = values.rules.map((r) => ({ ...r, name: r.name.trim(), notify: r.notify.trim() }));
    const ok = await run(() => saveAdminAlertRules({ variables: { organizationId, rules: input } }), 'Alert rules saved');
    if (ok) reset({ rules: input });
  });
  const rowErr = (i: number, f: 'name' | 'threshold' | 'notify') => formState.errors.rules?.[i]?.[f]?.message;

  return (
    <>
      <PageTitle title="Alert rules" totalCount={rules.fields.length} />
      {loading && !serverRules && <LoadingSpinner name="AdminAlerts" label="Loading alert rules" />}
      {!loading && serverRules?.length === 0 && (
        <EmptyState testId="AdminAlerts-empty-container" title="This organization has no alert rules." />
      )}
      {rules.fields.length > 0 && (
        <Paper
          variant="outlined"
          component="form"
          noValidate
          aria-label="Alert rules"
          sx={{ p: 2, minWidth: 0 }}
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <TableContainer sx={{ overflowX: 'auto', maxWidth: '100%' }}>
            <Table size="small" data-testid="AdminAlerts-rules-table">
              <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>
                Alert rules
              </caption>
              <TableHead>
                <TableRow>
                  <TableCell component="th" scope="col">
                    Rule
                  </TableCell>
                  <TableCell component="th" scope="col">
                    Threshold
                  </TableCell>
                  <TableCell component="th" scope="col">
                    Enabled
                  </TableCell>
                  <TableCell component="th" scope="col">
                    Notify
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {rules.fields.map((r, i) => (
                  <TableRow key={r.key} data-testid="AdminAlerts-rule-row" data-itemid={r.id}>
                    <TableCell sx={{ minWidth: 200 }}>
                      <Controller
                        name={`rules.${i}.name`}
                        control={control}
                        render={({ field }) => (
                          <TextField
                            {...field}
                            size="small"
                            fullWidth
                            error={Boolean(rowErr(i, 'name'))}
                            helperText={rowErr(i, 'name')}
                            slotProps={{
                              htmlInput: {
                                'aria-label': `Name of rule ${r.id}`,
                                'data-testid': 'AdminAlerts-name-input',
                                'data-itemid': r.id,
                                maxLength: 60,
                              },
                            }}
                          />
                        )}
                      />
                    </TableCell>
                    <TableCell sx={{ minWidth: 120 }}>
                      <Controller
                        name={`rules.${i}.threshold`}
                        control={control}
                        render={({ field }) => (
                          <TextField
                            type="number"
                            size="small"
                            value={Number.isFinite(field.value) ? field.value : ''}
                            name={field.name}
                            inputRef={field.ref}
                            onBlur={field.onBlur}
                            onChange={(e) => field.onChange(e.target.value === '' ? Number.NaN : Number(e.target.value))}
                            error={Boolean(rowErr(i, 'threshold'))}
                            helperText={rowErr(i, 'threshold')}
                            slotProps={{
                              htmlInput: {
                                'aria-label': `Threshold of rule ${r.id}`,
                                'data-testid': 'AdminAlerts-threshold-input',
                                'data-itemid': r.id,
                                step: 1,
                              },
                            }}
                          />
                        )}
                      />
                    </TableCell>
                    <TableCell>
                      <Controller
                        name={`rules.${i}.enabled`}
                        control={control}
                        render={({ field }) => (
                          <Switch
                            checked={field.value}
                            onChange={(e) => field.onChange(e.target.checked)}
                            onBlur={field.onBlur}
                            slotProps={{
                              input: {
                                'aria-label': `Rule ${r.id} enabled`,
                                'data-testid': 'AdminAlerts-enabled-switch',
                                'data-itemid': r.id,
                              } as object,
                            }}
                          />
                        )}
                      />
                    </TableCell>
                    <TableCell sx={{ minWidth: 220 }}>
                      <Controller
                        name={`rules.${i}.notify`}
                        control={control}
                        render={({ field }) => (
                          <TextField
                            {...field}
                            type="email"
                            size="small"
                            fullWidth
                            error={Boolean(rowErr(i, 'notify'))}
                            helperText={rowErr(i, 'notify')}
                            slotProps={{
                              htmlInput: {
                                'aria-label': `Email to notify for rule ${r.id}`,
                                'data-testid': 'AdminAlerts-notify-input',
                                'data-itemid': r.id,
                              },
                            }}
                          />
                        )}
                      />
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, mt: 2, alignItems: 'center' }}>
            <Button type="submit" variant="contained" disabled={saving.loading} data-testid="AdminAlerts-save-button">
              Save
            </Button>
            <Button
              disabled={!formState.isDirty}
              onClick={() => serverRules && reset(toForm(serverRules))}
              data-testid="AdminAlerts-reset-button"
            >
              Discard changes
            </Button>
            {formState.isDirty && (
              <Typography variant="body2" color="text.secondary">
                You have unsaved changes.
              </Typography>
            )}
          </Box>
        </Paper>
      )}
    </>
  );
});
