import AddIcon from '@mui/icons-material/Add';
import CloseIcon from '@mui/icons-material/Close';
import CloseFullscreenIcon from '@mui/icons-material/CloseFullscreen';
import OpenInFullIcon from '@mui/icons-material/OpenInFull';
import { Avatar, Box, IconButton, Paper, Tooltip, Typography, useMediaQuery, useTheme } from '@mui/material';
import { useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from 'react';

export interface SplitViewProps {
  /** The main content (left). */
  children: ReactNode;
  /** The side panel (right), usually a `SidePanel`; null hides it. */
  panel: ReactNode;
}

/** A row with the main content and an optional side panel; the main side shrinks, the page never widens. */
export function SplitView({ children, panel }: SplitViewProps) {
  return (
    <Box sx={{ display: 'flex', position: 'relative', minWidth: 0, width: '100%' }}>
      <Box sx={{ flex: 1, minWidth: 0 }}>{children}</Box>
      {panel}
    </Box>
  );
}

export interface SidePanelProps {
  title: string;
  /** Shown in a circle before the title (`SidePanel-icon-display`). */
  icon: ReactNode;
  onClose: () => void;
  /** Shows `SidePanel-addWidget-button` when given; the button is the menu anchor. */
  onAddWidget?: (anchor: HTMLElement) => void;
  children: ReactNode;
  defaultWidth?: number;
  minWidth?: number;
  maxWidth?: number;
}

/**
 * A resizable side panel for a `SplitView` (`SidePanel-container`): drag or arrow-key the
 * `SidePanel-resize-handle`, expand to the full width (`SidePanel-expand-button`), close (`SidePanel-close-button`).
 * Below the `md` breakpoint it always covers the main content instead of squeezing it.
 */
export function SidePanel(props: SidePanelProps) {
  const { title, icon, onClose, onAddWidget, children, defaultWidth = 380, minWidth = 280, maxWidth = 900 } = props;
  const theme = useTheme();
  const narrow = useMediaQuery(theme.breakpoints.down('md'));
  const [width, setWidth] = useState(defaultWidth);
  const [expanded, setExpanded] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const clamp = (w: number) => Math.round(Math.min(maxWidth, Math.max(minWidth, w)));
  const overlay = narrow || expanded;

  const startDrag = (e: PointerEvent<HTMLDivElement>) => {
    const right = ref.current?.getBoundingClientRect().right ?? window.innerWidth;
    e.currentTarget.setPointerCapture(e.pointerId);
    const move = (ev: globalThis.PointerEvent) => setWidth(clamp(right - ev.clientX));
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  };
  const keyResize = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'ArrowLeft') setWidth((w) => clamp(w + 24));
    else if (e.key === 'ArrowRight') setWidth((w) => clamp(w - 24));
    else return;
    e.preventDefault();
  };

  return (
    <Paper
      ref={ref}
      variant="outlined"
      component="aside"
      aria-label={title}
      data-testid="SidePanel-container"
      data-expanded={overlay}
      sx={
        overlay
          ? { position: 'absolute', inset: 0, zIndex: 2, display: 'flex', minWidth: 0 }
          : { position: 'relative', width, flexShrink: 0, display: 'flex', ml: 1, minWidth: 0 }
      }
    >
      {!overlay && (
        <Box
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize side panel"
          aria-valuenow={width}
          aria-valuemin={minWidth}
          aria-valuemax={maxWidth}
          tabIndex={0}
          onPointerDown={startDrag}
          onKeyDown={keyResize}
          data-testid="SidePanel-resize-handle"
          sx={{ width: 6, cursor: 'col-resize', flexShrink: 0, bgcolor: 'divider', '&:hover,&:focus-visible': { bgcolor: 'primary.main' } }}
        />
      )}
      <Box sx={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', overflow: 'auto', maxHeight: '100%' }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, p: 1.5, borderBottom: 1, borderColor: 'divider' }}>
          <Avatar sx={{ width: 32, height: 32, bgcolor: 'primary.main' }} data-testid="SidePanel-icon-display">
            {icon}
          </Avatar>
          <Typography variant="subtitle1" component="h2" data-testid="SidePanel-title-display" noWrap sx={{ flex: 1, minWidth: 0 }}>
            {title}
          </Typography>
          {onAddWidget && (
            <Tooltip title="Add widget">
              <IconButton aria-label="Add widget" onClick={(e) => onAddWidget(e.currentTarget)} data-testid="SidePanel-addWidget-button">
                <AddIcon />
              </IconButton>
            </Tooltip>
          )}
          {!narrow && (
            <Tooltip title={expanded ? 'Restore panel width' : 'Expand panel'}>
              <IconButton
                aria-label={expanded ? 'Restore panel width' : 'Expand panel'}
                aria-pressed={expanded}
                onClick={() => setExpanded((x) => !x)}
                data-testid="SidePanel-expand-button"
              >
                {expanded ? <CloseFullscreenIcon /> : <OpenInFullIcon />}
              </IconButton>
            </Tooltip>
          )}
          <Tooltip title="Close panel">
            <IconButton aria-label="Close panel" onClick={onClose} data-testid="SidePanel-close-button">
              <CloseIcon />
            </IconButton>
          </Tooltip>
        </Box>
        <Box sx={{ p: 1.5, display: 'flex', flexDirection: 'column', gap: 1.5 }}>{children}</Box>
      </Box>
    </Paper>
  );
}

export interface WidgetProps {
  /** The widget kind or id (`data-itemid`). */
  id: string;
  title: string;
  /** Live stream state, shown by `Widget-streamStatus-indicator` (`data-state`). Omit for static widgets. */
  streamStatus?: 'live' | 'offline';
  /** Shows `Widget-remove-button` when given. */
  onRemove?: () => void;
  children: ReactNode;
}

/** One block in a side panel (`Widget-container`, `data-itemid`) with title, stream status and remove button. */
export function Widget({ id, title, streamStatus, onRemove, children }: WidgetProps) {
  const live = streamStatus === 'live';
  return (
    <Paper variant="outlined" data-testid="Widget-container" data-itemid={id} sx={{ minWidth: 0 }}>
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, px: 1.5, py: 0.5, borderBottom: 1, borderColor: 'divider' }}>
        <Typography variant="subtitle2" component="h3" data-testid="Widget-title-display" sx={{ flex: 1, minWidth: 0 }} noWrap>
          {title}
        </Typography>
        {streamStatus && (
          <Box
            role="status"
            aria-label={live ? 'Stream live' : 'Stream offline'}
            data-testid="Widget-streamStatus-indicator"
            data-state={streamStatus}
            sx={{ display: 'flex', alignItems: 'center', gap: 0.5, fontSize: 12, color: 'text.secondary' }}
          >
            <Box component="span" sx={{ width: 8, height: 8, borderRadius: '50%', bgcolor: live ? 'success.main' : 'text.disabled' }} />
            {live ? 'Live' : 'Offline'}
          </Box>
        )}
        {onRemove && (
          <Tooltip title={`Remove ${title}`}>
            <IconButton size="small" aria-label={`Remove ${title} widget`} onClick={onRemove} data-testid="Widget-remove-button">
              <CloseIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        )}
      </Box>
      <Box data-testid="Widget-content-container" sx={{ p: 1.5 }}>
        {children}
      </Box>
    </Paper>
  );
}
