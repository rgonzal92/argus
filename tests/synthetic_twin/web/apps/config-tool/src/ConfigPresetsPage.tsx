import { useEffect, type FormEvent } from 'react';
import { observer } from 'mobx-react-lite';
import { Alert, Box, Button, Card, CardActionArea, CardContent, Stack, TextField, Typography } from '@mui/material';
import { bridge } from './bridge';
import { presetStore } from './stores/PresetStore';
import { PageTitle, ReadonlyTooltip } from './ui';

export const ConfigPresetsPage = observer(function ConfigPresetsPage() {
  useEffect(() => {
    void presetStore.load();
  }, []);
  const readonly = !bridge.isAdmin;
  const { selected, draft } = presetStore;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    presetStore.save();
  };
  return (
    <Box sx={{ p: 2 }}>
      <PageTitle>Presets</PageTitle>
      {presetStore.error && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {presetStore.error}
        </Alert>
      )}
      <Box
        data-testid="ConfigPresets-grid-container"
        sx={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 220px), 1fr))', gap: 1.5, mb: 3 }}
      >
        {presetStore.presets.map((p) => (
          <Card key={p.id} variant="outlined" sx={{ borderColor: p.id === presetStore.selectedId ? 'primary.main' : undefined }}>
            <CardActionArea
              data-testid="ConfigPresets-preset-button"
              data-itemid={p.id}
              aria-pressed={p.id === presetStore.selectedId}
              disabled={presetStore.dirty && p.id !== presetStore.selectedId}
              onClick={() => presetStore.select(p.id)}
            >
              <CardContent>
                <Typography sx={{ fontWeight: 600 }}>{p.name}</Typography>
                <Typography variant="body2">
                  {p.model}, airflow limit {p.airflowLimit}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  {p.description}
                </Typography>
              </CardContent>
            </CardActionArea>
          </Card>
        ))}
      </Box>
      {selected && draft && (
        <Box component="form" data-testid="PresetForm-container" onSubmit={submit} sx={{ maxWidth: 520 }}>
          <Typography variant="h6" component="h2" sx={{ mb: 1.5 }}>
            Edit preset
          </Typography>
          <Stack spacing={2}>
            <ReadonlyTooltip readonly={readonly} block>
              <TextField
                label="Name"
                value={draft.name}
                disabled={readonly}
                onChange={(e) => presetStore.edit('name', e.target.value)}
                slotProps={{ htmlInput: { 'data-testid': 'PresetForm-name-input' } }}
                fullWidth
              />
            </ReadonlyTooltip>
            <ReadonlyTooltip readonly={readonly} block>
              <TextField
                label="Description"
                value={draft.description}
                disabled={readonly}
                onChange={(e) => presetStore.edit('description', e.target.value)}
                slotProps={{ htmlInput: { 'data-testid': 'PresetForm-description-input' } }}
                multiline
                minRows={2}
                fullWidth
              />
            </ReadonlyTooltip>
            <Stack direction="row" spacing={1}>
              <ReadonlyTooltip readonly={readonly}>
                <Button type="submit" variant="contained" disabled={readonly || !presetStore.dirty} data-testid="PresetForm-save-button">
                  Save
                </Button>
              </ReadonlyTooltip>
              <Button data-testid="PresetForm-cancel-button" onClick={() => presetStore.cancel()}>
                Cancel
              </Button>
            </Stack>
          </Stack>
        </Box>
      )}
    </Box>
  );
});
