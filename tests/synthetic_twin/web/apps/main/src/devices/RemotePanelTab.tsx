import { PermissionButton } from '@atlas/components';
import { Alert, Box, Paper, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useEffect, useRef, useState } from 'react';
import { useCapabilities } from '../auth/useCapabilities';
import type { Unit } from '../graphql/types';

/** The keypad, row by row: function keys, digits, arrows, Enter and Esc. */
const KEY_ROWS = [
  ['F1', 'F2', 'F3', 'F4'],
  ['1', '2', '3', 'Up'],
  ['4', '5', '6', 'Down'],
  ['7', '8', '9', 'Left'],
  ['Esc', '0', 'Enter', 'Right'],
];
const KEY_LABELS: Record<string, string> = { Up: '▲', Down: '▼', Left: '◀', Right: '▶' };
const BLANK = ['', '', '', ''];

/** The remote panel tab: a 4-line LCD and keypad over the `/ws/panel/:unitId` WebSocket. */
export const RemotePanelTab = observer(function RemotePanelTab({ unit }: { unit: Unit }) {
  const capabilities = useCapabilities();
  const [lines, setLines] = useState<string[]>(BLANK);
  const [connected, setConnected] = useState(false);
  const socket = useRef<WebSocket | null>(null);

  useEffect(() => {
    let stopped = false;
    let attempt = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const scheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
    const connect = () => {
      const ws = new WebSocket(`${scheme}://${window.location.host}/ws/panel/${encodeURIComponent(unit.id)}`);
      socket.current = ws;
      ws.onopen = () => {
        attempt = 0;
        setConnected(true);
      };
      ws.onmessage = (e: MessageEvent<string>) => {
        try {
          const msg = JSON.parse(e.data) as { type?: string; lines?: unknown };
          const got = Array.isArray(msg.lines) ? (msg.lines as unknown[]) : null;
          if (msg.type === 'lcd' && got) setLines([0, 1, 2, 3].map((i) => String(got[i] ?? '')));
        } catch {
          // not a panel message
        }
      };
      ws.onclose = () => {
        setConnected(false);
        if (!stopped) timer = setTimeout(connect, Math.min(10000, 1000 * 2 ** attempt++));
      };
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      socket.current?.close();
      socket.current = null;
    };
  }, [unit.id]);

  const press = (key: string) => {
    if (socket.current?.readyState === WebSocket.OPEN) socket.current.send(JSON.stringify({ type: 'key', key }));
  };
  const permission = { allowed: capabilities.canUsePanel, reason: 'Your role is read-only: the panel keypad is disabled.' };

  return (
    <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 3, alignItems: 'flex-start' }}>
      <Box sx={{ minWidth: 0 }}>
        <Paper
          variant="outlined"
          aria-live="polite"
          aria-label="Panel display"
          role="status"
          data-testid="RemotePanel-lcd-display"
          data-connected={connected}
          sx={{
            fontFamily: 'ui-monospace, Menlo, Consolas, monospace',
            fontSize: 16,
            lineHeight: 1.5,
            p: 1.5,
            width: '22ch',
            maxWidth: '100%',
            bgcolor: '#1f3b1f',
            color: '#c8f7c5',
            whiteSpace: 'pre',
            overflowX: 'auto',
          }}
        >
          {lines.map((l, i) => (
            <div key={i}>{l || ' '}</div>
          ))}
        </Paper>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }} data-testid="RemotePanel-connection-display">
          {connected ? 'Connected to the unit panel' : 'Connecting to the unit panel'}
        </Typography>
      </Box>
      <Box role="group" aria-label="Panel keypad" sx={{ display: 'grid', gridTemplateColumns: 'repeat(4, 56px)', gap: 1 }}>
        {KEY_ROWS.flat().map((k) => (
          <PermissionButton
            key={k}
            variant="outlined"
            permission={permission}
            disabled={!connected}
            disabledReason="Not connected yet"
            aria-label={`Key ${k}`}
            data-testid="RemotePanel-key-button"
            data-itemid={k}
            onClick={() => press(k)}
            sx={{ minWidth: 0, width: 56, height: 44 }}
          >
            {KEY_LABELS[k] ?? k}
          </PermissionButton>
        ))}
      </Box>
      {!capabilities.canUsePanel && (
        <Alert severity="info" sx={{ flexBasis: '100%' }}>
          You can watch the display; your role cannot press keys.
        </Alert>
      )}
    </Box>
  );
});
