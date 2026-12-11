import { useTheme } from '@mui/material';
import { useEffect, useRef } from 'react';
import { MapMarker } from './MapMarker';
import { boundsOf, STATUS_COLORS, type MapViewProps } from './mapLayers';

/** Where a point sits in the box, in percent (north up). */
function place(lng: number, lat: number, [[w, s], [e, n]]: [[number, number], [number, number]]) {
  const x = e > w ? (lng - w) / (e - w) : 0.5;
  const y = n > s ? (n - lat) / (n - s) : 0.5;
  return { left: 5 + x * 90, top: 5 + y * 90 };
}

/**
 * Without WebGL: a 2D canvas (`MapCanvas-fallback-canvas`) with a grid and the coverage points, and the same
 * markers positioned absolutely on top.
 */
export function FallbackMap(props: MapViewProps) {
  const dark = useTheme().palette.mode === 'dark';
  const ref = useRef<HTMLCanvasElement>(null);
  const bounds = boundsOf(props.units);

  useEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return undefined;
    const draw = () => {
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      canvas.width = w;
      canvas.height = h;
      ctx.fillStyle = dark ? '#1f2a36' : '#e6edf3';
      ctx.fillRect(0, 0, w, h);
      ctx.strokeStyle = dark ? '#2f3d4c' : '#d0dae4';
      for (let x = 0; x < w; x += 40) ctx.strokeRect(x, 0, 0.5, h);
      for (let y = 0; y < h; y += 40) ctx.strokeRect(0, y, w, 0.5);
      if (!props.showPoints) return;
      for (const u of props.units) {
        const p = place(u.lng, u.lat, bounds);
        ctx.globalAlpha = 0.18;
        ctx.fillStyle = STATUS_COLORS[u.status] ?? '#757575';
        ctx.beginPath();
        ctx.arc((p.left / 100) * w, (p.top / 100) * h, 26, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = 1;
      }
    };
    draw();
    const observer = new ResizeObserver(draw);
    observer.observe(canvas);
    return () => observer.disconnect();
  }, [props.units, props.showPoints, dark]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <>
      <canvas
        ref={ref}
        data-testid="MapCanvas-fallback-canvas"
        role="img"
        aria-label="Map of the organization's units"
        style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', display: 'block' }}
      />
      {props.shownUnits.map((u) => {
        const p = place(u.lng, u.lat, bounds);
        return (
          <MapMarker
            key={u.id}
            unit={u}
            selected={u.id === props.selectedId}
            onSelect={props.onSelect}
            style={{ position: 'absolute', left: `${p.left}%`, top: `${p.top}%`, transform: 'translate(-50%, -50%)' }}
          />
        );
      })}
    </>
  );
}
