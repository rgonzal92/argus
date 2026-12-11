import {
  AliasField,
  ChipMultiSelect,
  DURATION_PATTERN,
  DateTimeField,
  DurationField,
  InlineEditText,
  NumberField,
  PermissionButton,
  SliderField,
  ToggleItemsField,
  clockToIsoDuration,
  isoDurationToClock,
} from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import CloseIcon from '@mui/icons-material/Close';
import HelpOutlineIcon from '@mui/icons-material/HelpOutline';
import { Box, Button, Drawer, FormControlLabel, IconButton, Paper, Switch, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Controller, useForm } from 'react-hook-form';
import { useSearchParams } from 'react-router-dom';
import { z } from 'zod';
import { useCapabilities } from '../auth/useCapabilities';
import { useBlockClose } from '../bridge/shell';
import { useRunUnitDiagnosticsMutation, useUpdateUnitSettingsMutation } from '../graphql/hooks';
import type { Unit } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { useRunAction } from '../ui/useRunAction';

/** The airflow limit a unit without one starts at (m³/h). */
export const DEFAULT_AIRFLOW_LIMIT = 120;

/** Client-side rules. The contract allows airflowLimit 20 to 200 (the server is laxer: a planted defect). */
export const unitSettingsSchema = z.object({
  alias: z.string().max(12, 'At most 12 characters'),
  airflowLimit: z
    .number({ error: 'Enter a number from 20 to 200' })
    .int('Whole numbers only')
    .min(20, 'At least 20')
    .max(200, 'At most 200'),
  commissionedAt: z.string().min(1, 'Pick a date and time'),
  purgeDuration: z.string().regex(DURATION_PATTERN, 'Use hh:mm:ss, for example 00:15:00'),
  fanSpeed: z.number().min(0).max(100),
  enabledStages: z.array(z.string()),
  tags: z.array(z.string()),
  notes: z.string().max(500, 'At most 500 characters'),
  ecoMode: z.boolean(),
});
type SettingsForm = z.infer<typeof unitSettingsSchema>;

const STAGES = ['Stage 1', 'Stage 2', 'Stage 3', 'Stage 4'].map((s) => ({ id: s, label: s }));
const TAGS = ['critical', 'tenant space', 'lobby', 'server room', 'retail'].map((t) => ({ id: t, label: t }));
const SECTIONS = ['general', 'airflow', 'schedule', 'stages'] as const;

function toForm(unit: Unit): SettingsForm {
  const s = unit.settings;
  return {
    alias: s.alias,
    airflowLimit: s.airflowLimit || DEFAULT_AIRFLOW_LIMIT,
    commissionedAt: s.commissionedAt,
    purgeDuration: isoDurationToClock(s.purgeDuration) || '00:00:00',
    fanSpeed: s.fanSpeed,
    enabledStages: [...s.enabledStages],
    tags: [...s.tags],
    notes: s.notes,
    ecoMode: s.ecoMode,
  };
}

function Section({ id, title, active, children }: { id: string; title: string; active: boolean; children: ReactNode }) {
  return (
    <Paper
      id={`unit-settings-${id}`}
      variant="outlined"
      data-testid="UnitSettings-section-container"
      data-itemid={id}
      aria-current={active ? 'true' : undefined}
      sx={{
        p: 2,
        display: 'grid',
        gap: 2,
        minWidth: 0,
        gridTemplateColumns: 'minmax(0, 1fr)',
        borderColor: active ? 'primary.main' : undefined,
      }}
    >
      <Typography variant="subtitle1" component="h2">
        {title}
      </Typography>
      {children}
    </Paper>
  );
}

/** The settings tab: view, then Edit / Save / Cancel; guards unsaved edits with `blockClose`. */
export const UnitSettingsTab = observer(function UnitSettingsTab({ unit }: { unit: Unit }) {
  const { sessionStore } = useStores();
  const capabilities = useCapabilities();
  const run = useRunAction();
  const [searchParams] = useSearchParams();
  const section = searchParams.get('section');
  const [editing, setEditing] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [updateUnitSettings, update] = useUpdateUnitSettingsMutation();
  const [runUnitDiagnostics] = useRunUnitDiagnosticsMutation();
  const form = useForm<SettingsForm>({ resolver: zodResolver(unitSettingsSchema), defaultValues: toForm(unit), mode: 'onChange' });
  const { control, handleSubmit, reset, formState } = form;

  useBlockClose(editing && formState.isDirty, `Unsaved settings for ${unit.name}`);

  // Fresh values when another unit opens or the server's copy changes, unless the user is editing.
  const settingsKey = JSON.stringify(unit.settings);
  useEffect(() => {
    if (!editing) reset(toForm(unit));
  }, [unit.id, settingsKey]); // eslint-disable-line react-hooks/exhaustive-deps

  // An org switch drops the edits (the shell asked first); useBlockClose then sends blockReleased.
  const org = useRef(sessionStore.organizationId);
  useEffect(() => {
    if (org.current === sessionStore.organizationId) return;
    org.current = sessionStore.organizationId;
    reset(toForm(unit));
    setEditing(false);
  }, [sessionStore.organizationId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (section) document.getElementById(`unit-settings-${section}`)?.scrollIntoView({ block: 'start' });
  }, [section]);

  const save = handleSubmit(async (values) => {
    const input = { unitId: unit.id, ...values, purgeDuration: clockToIsoDuration(values.purgeDuration) ?? values.purgeDuration };
    const ok = await run(() => updateUnitSettings({ variables: { input } }), 'Settings saved');
    if (ok) {
      reset(values);
      setEditing(false);
    }
  });
  const cancel = () => {
    reset(toForm(unit));
    setEditing(false);
  };
  const diagnostics = () => run(() => runUnitDiagnostics({ variables: { input: { unitId: unit.id, depth: 1 } } }), 'Diagnostics started');

  const off = !editing;
  const write = { allowed: capabilities.canEditUnits, reason: capabilities.readOnlyReason };
  const err = (name: keyof SettingsForm) => formState.errors[name]?.message;

  return (
    <Box
      component="form"
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
      aria-label="Unit settings"
    >
      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, mb: 2 }}>
        {!editing && (
          <PermissionButton variant="contained" permission={write} onClick={() => setEditing(true)} data-testid="UnitSettings-edit-button">
            Edit
          </PermissionButton>
        )}
        {editing && (
          <>
            <Button type="submit" variant="contained" disabled={update.loading} data-testid="UnitSettings-save-button">
              Save
            </Button>
            <Button onClick={cancel} data-testid="UnitSettings-cancel-button">
              Cancel
            </Button>
          </>
        )}
        <PermissionButton
          variant="outlined"
          permission={{ allowed: capabilities.canRunDiagnostics, reason: capabilities.readOnlyReason }}
          onClick={diagnostics}
          data-testid="UnitSettings-runDiagnostics-button"
        >
          Run diagnostics
        </PermissionButton>
        <Button
          startIcon={<HelpOutlineIcon />}
          onClick={() => setHelpOpen(true)}
          data-testid="UnitSettings-help-button"
          sx={{ ml: 'auto' }}
        >
          Help
        </Button>
      </Box>
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'repeat(2, minmax(0, 1fr))' } }}>
        <Section id="general" title="General" active={section === 'general'}>
          <Controller
            name="alias"
            control={control}
            render={({ field }) => (
              <AliasField
                label="Alias"
                testId="UnitSettings-alias-input"
                value={field.value}
                onChange={field.onChange}
                onBlur={field.onBlur}
                inputRef={field.ref}
                disabled={off}
                error={err('alias')}
              />
            )}
          />
          <Controller
            name="tags"
            control={control}
            render={({ field }) => (
              <ChipMultiSelect
                label="Tags"
                testId="UnitSettings-tags-input"
                options={TAGS}
                value={field.value}
                onChange={field.onChange}
                onBlur={field.onBlur}
                disabled={off}
              />
            )}
          />
          <Controller
            name="notes"
            control={control}
            render={({ field }) => (
              <InlineEditText
                label="Notes"
                testIdPrefix="UnitSettings-notes"
                value={field.value}
                onChange={field.onChange}
                disabled={off}
                multiline
                emptyText="No notes"
              />
            )}
          />
        </Section>
        <Section id="airflow" title="Airflow" active={section === 'airflow'}>
          <Controller
            name="airflowLimit"
            control={control}
            render={({ field }) => (
              <NumberField
                label="Airflow limit"
                testId="UnitSettings-airflowLimit-input"
                value={field.value}
                onChange={(v) => field.onChange(v ?? Number.NaN)}
                onBlur={field.onBlur}
                inputRef={field.ref}
                min={20}
                max={200}
                unit="m³/h"
                disabled={off || !capabilities.canEditAirflow}
                error={err('airflowLimit')}
                helperText={capabilities.canEditAirflow ? undefined : 'Your role cannot change the airflow limit'}
              />
            )}
          />
          <Controller
            name="fanSpeed"
            control={control}
            render={({ field }) => (
              <SliderField
                label="Fan speed"
                testId="UnitSettings-fanSpeed-input"
                value={field.value}
                onChange={field.onChange}
                onBlur={field.onBlur}
                unit="%"
                disabled={off}
              />
            )}
          />
          <Controller
            name="ecoMode"
            control={control}
            render={({ field }) => (
              <FormControlLabel
                label="Eco mode"
                control={
                  <Switch
                    checked={field.value}
                    onChange={(e) => field.onChange(e.target.checked)}
                    disabled={off}
                    slotProps={{ input: { 'data-testid': 'UnitSettings-ecoMode-switch' } as object }}
                  />
                }
              />
            )}
          />
        </Section>
        <Section id="schedule" title="Commissioning and purge" active={section === 'schedule'}>
          <Controller
            name="commissionedAt"
            control={control}
            render={({ field }) => (
              <DateTimeField
                label="Commissioned at"
                testId="UnitSettings-commissionedAt-input"
                value={field.value || null}
                onChange={(v) => field.onChange(v ?? '')}
                onBlur={field.onBlur}
                timezone={sessionStore.timezone}
                disabled={off}
                error={err('commissionedAt')}
              />
            )}
          />
          <Controller
            name="purgeDuration"
            control={control}
            render={({ field }) => (
              <DurationField
                label="Purge duration"
                testId="UnitSettings-purgeDuration-input"
                value={field.value}
                onChange={field.onChange}
                onBlur={field.onBlur}
                inputRef={field.ref}
                disabled={off}
                error={err('purgeDuration')}
              />
            )}
          />
        </Section>
        <Section id="stages" title="Stages" active={section === 'stages'}>
          <Controller
            name="enabledStages"
            control={control}
            render={({ field }) => (
              <ToggleItemsField
                label="Enabled stages"
                testId="UnitSettings-enabledStages-toggle"
                items={STAGES}
                value={field.value}
                onChange={field.onChange}
                disabled={off}
              />
            )}
          />
        </Section>
      </Box>
      <Drawer
        anchor="right"
        open={helpOpen}
        onClose={() => setHelpOpen(false)}
        slotProps={{
          paper: {
            role: 'dialog',
            'aria-label': 'Settings help',
            sx: { width: { xs: '100%', sm: 380 }, p: 2 },
            ...{ 'data-testid': 'UnitSettingsHelp-container' },
          },
        }}
      >
        <Box sx={{ display: 'flex', alignItems: 'center', mb: 1 }}>
          <Typography variant="h6" component="h2" sx={{ flex: 1 }}>
            Settings help
          </Typography>
          <IconButton aria-label="Close help" onClick={() => setHelpOpen(false)} data-testid="UnitSettingsHelp-close-button">
            <CloseIcon />
          </IconButton>
        </Box>
        <Typography paragraph>Press Edit, change the values, then Save. Cancel puts back what was saved.</Typography>
        <Typography paragraph>The airflow limit is a whole number from 20 to 200 m³/h. The alias shows at most 12 characters.</Typography>
        <Typography paragraph>
          The purge duration reads hh:mm:ss. Dates and times are in the organization&apos;s time zone ({sessionStore.timezone}).
        </Typography>
        <Typography paragraph>Open a section directly with ?section= and one of: {SECTIONS.join(', ')}.</Typography>
      </Drawer>
    </Box>
  );
});
