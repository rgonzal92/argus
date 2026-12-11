import { EmptyState, LoadingSpinner, PageTitle, SidePanel, SplitView, StatusChip, formatDuration } from '@atlas/components';
import DeviceThermostatIcon from '@mui/icons-material/DeviceThermostat';
import { Box, Button, Checkbox, FormControlLabel, FormGroup, Paper, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useMemo, useState } from 'react';
import { Link as RouterLink, useSearchParams } from 'react-router-dom';
import { useWindowTitle } from '../bridge/shell';
import { UnitFacts } from '../devices/UnitFacts';
import { useUnitsQuery } from '../graphql/hooks';
import type { Unit } from '../graphql/types';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';
import { FallbackMap } from './FallbackMap';
import { GlMap } from './GlMap';
import { MAP_LAYERS, type MapLayerId } from './mapLayers';

/** Whether this browser can draw WebGL (MapLibre needs it). `?renderer=fallback` forces the plain canvas. */
function canUseWebGl(forceFallback: boolean): boolean {
  if (forceFallback) return false;
  try {
    const canvas = document.createElement('canvas');
    const gl = canvas.getContext('webgl2') ?? canvas.getContext('webgl');
    if (!gl) return false;
    gl.getExtension('WEBGL_lose_context')?.loseContext();
    return true;
  } catch {
    return false;
  }
}

const MAP_HEIGHT = 520;

/** The side panel for the clicked marker: the unit's facts and a link to its page. */
function MarkerPanel({ unit, onClose }: { unit: Unit; onClose: () => void }) {
  return (
    <SidePanel title={unit.name} icon={<DeviceThermostatIcon fontSize="small" />} onClose={onClose}>
      <Box data-testid="MapUnitPanel-container" data-itemid={unit.id}>
        <UnitFacts
          testIdPrefix="MapUnitPanel"
          items={[
            {
              key: 'status',
              label: 'Status',
              value: <StatusChip status={unit.status} itemId={unit.id} testId="MapUnitPanel-status-chip" />,
            },
            { key: 'zone', label: 'Zone', value: unit.zone },
            { key: 'model', label: 'Model', value: unit.model },
            { key: 'firmware', label: 'Firmware', value: unit.firmware },
            { key: 'mode', label: 'Mode', value: unit.mode },
            { key: 'supply', label: 'Supply', value: `${unit.supplyTempC.toFixed(1)} °C` },
            { key: 'lastSeen', label: 'Last seen', value: formatInOrg(unit.lastSeenAt) },
            { key: 'uptime', label: 'Uptime', value: formatDuration(unit.uptimeSeconds) },
            { key: 'position', label: 'Position', value: `${unit.lat.toFixed(4)}, ${unit.lng.toFixed(4)}` },
          ]}
        />
      </Box>
      <Button
        component={RouterLink}
        to={`/devices/units/${unit.id}/overview`}
        size="small"
        variant="outlined"
        data-testid="MapUnitPanel-openUnit-link"
        sx={{ alignSelf: 'flex-start' }}
      >
        Open unit page
      </Button>
    </SidePanel>
  );
}

/** `/map`: the active org's units on a MapLibre map (local style, no tiles), with layer toggles and a side panel. */
export const MapPage = observer(function MapPage() {
  useWindowTitle('Map');
  const { sessionStore } = useStores();
  const organizationId = sessionStore.organizationId;
  const [params] = useSearchParams();
  const webGl = useMemo(() => canUseWebGl(params.get('renderer') === 'fallback'), [params]);
  const { data, loading } = useUnitsQuery({ variables: { organizationId } });
  const units = useMemo(() => data?.units ?? [], [data]);
  const [layers, setLayers] = useState<MapLayerId[]>(MAP_LAYERS.map((l) => l.id));
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = units.find((u) => u.id === selectedId) ?? null;

  const shownUnits = units.filter((u) => layers.includes(u.status.toLowerCase() as MapLayerId));
  const showPoints = layers.includes('points');
  const toggle = (id: MapLayerId) => setLayers((ls) => (ls.includes(id) ? ls.filter((l) => l !== id) : [...ls, id]));

  return (
    <>
      <PageTitle title="Map" totalCount={units.length} filteredCount={shownUnits.length} />
      <Paper
        variant="outlined"
        data-testid="MapLayerPanel-container"
        component="section"
        aria-labelledby="map-layers-heading"
        sx={{ p: 1.5, mb: 2, minWidth: 0 }}
      >
        <Typography id="map-layers-heading" variant="subtitle2" component="h2">
          Layers
        </Typography>
        <FormGroup row sx={{ columnGap: 2 }}>
          {MAP_LAYERS.map((l) => (
            <FormControlLabel
              key={l.id}
              label={l.label}
              control={
                <Checkbox
                  checked={layers.includes(l.id)}
                  onChange={() => toggle(l.id)}
                  slotProps={{ input: { 'data-testid': 'MapLayerPanel-layer-checkbox', 'data-itemid': l.id } as object }}
                />
              }
            />
          ))}
        </FormGroup>
      </Paper>
      {loading && units.length === 0 && <LoadingSpinner name="Map" label="Loading units" />}
      {!loading && units.length === 0 && <EmptyState testId="Map-empty-container" title="This organization has no units to show." />}
      {units.length > 0 && (
        <SplitView panel={selected ? <MarkerPanel unit={selected} onClose={() => setSelectedId(null)} /> : null}>
          <Box
            data-testid="MapPage-container"
            data-renderer={webGl ? 'maplibre' : 'fallback'}
            sx={{
              position: 'relative',
              height: MAP_HEIGHT,
              width: '100%',
              minWidth: 0,
              overflow: 'hidden',
              borderRadius: 1,
              border: 1,
              borderColor: 'divider',
            }}
          >
            {webGl ? (
              <GlMap
                key={organizationId}
                units={units}
                shownUnits={shownUnits}
                showPoints={showPoints}
                selectedId={selectedId}
                onSelect={setSelectedId}
              />
            ) : (
              <FallbackMap units={units} shownUnits={shownUnits} showPoints={showPoints} selectedId={selectedId} onSelect={setSelectedId} />
            )}
          </Box>
        </SplitView>
      )}
    </>
  );
});
