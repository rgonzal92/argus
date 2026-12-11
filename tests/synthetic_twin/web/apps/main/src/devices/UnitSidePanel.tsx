import { SidePanel, StatusChip, Widget, formatDuration } from '@atlas/components';
import DeviceThermostatIcon from '@mui/icons-material/DeviceThermostat';
import { Button, Menu, MenuItem } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { Link as RouterLink } from 'react-router-dom';
import { wsConnection } from '../apollo';
import type { Unit } from '../graphql/types';
import { WIDGET_KINDS, type WidgetKind } from '../stores/FleetStore';
import { useStores } from '../stores/useStores';
import { formatInOrg } from '../time';
import { UnitFacts } from './UnitFacts';

const TITLES: Record<WidgetKind, string> = {
  status: 'Live status',
  telemetry: 'Telemetry',
  facts: 'Unit facts',
  capabilities: 'Capabilities',
};

function WidgetBody({ kind, unit }: { kind: WidgetKind; unit: Unit }) {
  if (kind === 'status') {
    return (
      <UnitFacts
        items={[
          { key: 'status', label: 'Status', value: <StatusChip status={unit.status} itemId={unit.id} testId="SidePanel-status-chip" /> },
          { key: 'lastSeen', label: 'Last seen', value: formatInOrg(unit.lastSeenAt) },
          { key: 'uptime', label: 'Uptime', value: formatDuration(unit.uptimeSeconds) },
        ]}
      />
    );
  }
  if (kind === 'telemetry') {
    return (
      <UnitFacts
        items={[
          { key: 'supply', label: 'Supply', value: `${unit.supplyTempC.toFixed(1)} °C` },
          { key: 'setpoint', label: 'Setpoint', value: `${unit.setpointC.toFixed(1)} °C` },
          { key: 'mode', label: 'Mode', value: unit.mode },
        ]}
      />
    );
  }
  if (kind === 'facts') {
    return (
      <UnitFacts
        items={[
          { key: 'model', label: 'Model', value: unit.model },
          { key: 'firmware', label: 'Firmware', value: unit.firmware },
          { key: 'zone', label: 'Zone', value: unit.zone },
        ]}
      />
    );
  }
  const yesNo = (b: boolean) => (b ? 'Yes' : 'No');
  return (
    <UnitFacts
      items={[
        { key: 'heating', label: 'Heating', value: yesNo(unit.hasHeating) },
        { key: 'cooling', label: 'Cooling', value: yesNo(unit.hasCooling) },
        { key: 'humidity', label: 'Humidity', value: yesNo(unit.hasHumidity) },
      ]}
    />
  );
}

/** The units list's side panel for one unit: widgets the user can add and remove, with live stream status. */
export const UnitSidePanel = observer(function UnitSidePanel({ unit }: { unit: Unit }) {
  const { fleetStore } = useStores();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const missing = WIDGET_KINDS.filter((k) => !fleetStore.widgets.includes(k));
  const live = wsConnection.connected ? 'live' : 'offline';
  return (
    <SidePanel
      title={unit.name}
      icon={<DeviceThermostatIcon fontSize="small" />}
      onClose={fleetStore.closePanel}
      onAddWidget={missing.length ? setAnchor : undefined}
    >
      <Button
        component={RouterLink}
        to={`/devices/units/${unit.id}/overview`}
        size="small"
        variant="outlined"
        data-testid="SidePanel-openUnit-link"
        sx={{ alignSelf: 'flex-start' }}
      >
        Open unit page
      </Button>
      {fleetStore.widgets.map((kind) => (
        <Widget
          key={kind}
          id={kind}
          title={TITLES[kind]}
          streamStatus={kind === 'status' || kind === 'telemetry' ? live : undefined}
          onRemove={() => fleetStore.removeWidget(kind)}
        >
          <WidgetBody kind={kind} unit={unit} />
        </Widget>
      ))}
      <Menu anchorEl={anchor} open={anchor !== null} onClose={() => setAnchor(null)}>
        {missing.map((k) => (
          <MenuItem
            key={k}
            data-testid="SidePanel-widget-menuItem"
            data-itemid={k}
            onClick={() => {
              fleetStore.addWidget(k);
              setAnchor(null);
            }}
          >
            {TITLES[k]}
          </MenuItem>
        ))}
      </Menu>
    </SidePanel>
  );
});
