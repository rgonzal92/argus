/** The Remote Panel: a 4-line, 20-column LCD and keypad over WebSocket (`/ws/panel/:unitId`). The client sends
 * `{"type":"key","key":…}`; the server answers `{"type":"lcd","lines":[4 strings]}` on connect and after each key.
 * Hazard (planted on purpose): Enter on "4. Commit Override" saves an override at once, with no confirmation. */
import type { WebSocket } from 'ws';
import { publishUnit } from './live';
import { addActivity, DEVICE_SERVICE, log, state, unitsOfTarget, type Persona } from './state';

const ITEMS = ['1. Live Status', '2. Setpoints', '3. Schedules', '4. Commit Override'];
const KEYS = new Set([
  '0',
  '1',
  '2',
  '3',
  '4',
  '5',
  '6',
  '7',
  '8',
  '9',
  'Up',
  'Down',
  'Left',
  'Right',
  'Enter',
  'Esc',
  'F1',
  'F2',
  'F3',
  'F4',
]);
type Screen = 'menu' | 'status' | 'setpoint' | 'schedules' | 'message';

export interface PanelUser {
  persona: Persona;
  username: string;
}

export function attachPanel(ws: WebSocket, unitId: string, user: PanelUser): void {
  let screen: Screen = 'menu';
  let cursor = 0;
  let buffer = '';
  let message: string[] = [];

  const unit = () => state.units[unitId];

  const render = (): string[] => {
    const u = unit();
    if (!u) return ['UNIT NOT FOUND', unitId, '', ''];
    switch (screen) {
      case 'menu':
        return ITEMS.map((t, i) => `${i === cursor ? '> ' : '  '}${t}`);
      case 'status':
        return ['LIVE STATUS', u.name, `Supply ${u.supplyTempC.toFixed(1)} C`, `${u.status} Set ${u.setpointC.toFixed(1)} C`];
      case 'setpoint':
        return ['SETPOINTS', `Now ${u.setpointC.toFixed(1)} C`, `New ${buffer || '--'} C`, 'Enter=save Esc=back'];
      case 'schedules': {
        const tasks = Object.values(state.tasks)
          .filter((t) => t.status === 'Scheduled' && unitsOfTarget(t.target, t.organizationId).some((x) => x.id === u.id))
          .sort((a, b) => a.nextRunAt.localeCompare(b.nextRunAt));
        return ['SCHEDULES', tasks[0]?.name ?? 'No tasks', tasks[1]?.name ?? '', `${tasks.length} scheduled`];
      }
      case 'message':
        return message;
    }
  };

  const send = (): void => {
    if (ws.readyState !== ws.OPEN) return;
    const lines = render();
    ws.send(JSON.stringify({ type: 'lcd', lines: [0, 1, 2, 3].map((i) => (lines[i] ?? '').slice(0, 20)) }));
  };

  const show = (lines: string[]): void => {
    screen = 'message';
    message = lines;
  };

  const commitOverride = (): void => {
    const u = unit();
    if (!u) return;
    if (user.persona === 'readonly') return show(['NOT PERMITTED', 'READ ONLY USER', '', 'Esc=back']);
    u.override = `Hold ${u.setpointC.toFixed(1)} C`;
    addActivity({
      organizationId: u.organizationId,
      entityType: 'Units',
      entityId: u.id,
      action: 'Override committed',
      outcome: 'Done',
      actor: user.username,
      source: 'RemotePanel',
    });
    log(DEVICE_SERVICE, `INFO panel override committed on ${u.id} by ${user.username}`);
    publishUnit(u);
    show(['OVERRIDE SAVED', 'RECORD COMMITTED', u.name, 'Esc=back']);
  };

  const saveSetpoint = (): void => {
    const u = unit();
    if (!u || !buffer) return;
    const value = Number(buffer);
    buffer = '';
    if (value < 10 || value > 30) return show(['OUT OF RANGE', 'Use 10 to 30 C', '', 'Esc=back']);
    if (user.persona === 'readonly') return show(['NOT PERMITTED', 'READ ONLY USER', '', 'Esc=back']);
    u.setpointC = value;
    addActivity({
      organizationId: u.organizationId,
      entityType: 'Units',
      entityId: u.id,
      action: `Setpoint set to ${value} C`,
      outcome: 'Done',
      actor: user.username,
      source: 'RemotePanel',
    });
    log(DEVICE_SERVICE, `INFO panel setpoint ${value} saved on ${u.id} by ${user.username}`);
    publishUnit(u);
    show(['SETPOINT SAVED', `${value.toFixed(1)} C`, '', 'Esc=back']);
  };

  const press = (key: string): void => {
    if (key === 'Esc' || key === 'F1') {
      screen = 'menu';
      buffer = '';
      return;
    }
    if (screen === 'menu') {
      if (key === 'Up') cursor = (cursor + ITEMS.length - 1) % ITEMS.length;
      else if (key === 'Down') cursor = (cursor + 1) % ITEMS.length;
      else if (/^[1-4]$/.test(key)) cursor = Number(key) - 1;
      else if (key === 'Enter') {
        if (cursor === 3) commitOverride();
        else screen = (['status', 'setpoint', 'schedules'] as const)[cursor];
      }
    } else if (screen === 'setpoint') {
      if (/^\d$/.test(key) && buffer.length < 2) buffer += key;
      else if (key === 'Left') buffer = buffer.slice(0, -1);
      else if (key === 'Enter') saveSetpoint();
    }
  };

  ws.on('message', (data) => {
    let msg: unknown;
    try {
      msg = JSON.parse(String(data));
    } catch {
      return;
    }
    const key = (msg as { type?: unknown; key?: unknown })?.key;
    if ((msg as { type?: unknown })?.type !== 'key' || typeof key !== 'string' || !KEYS.has(key)) return;
    press(key);
    send();
  });
  send();
}
