import 'maplibre-gl/dist/maplibre-gl.css';
import { useTheme } from '@mui/material';
import { useMemo } from 'react';
import MapGL, { Marker, NavigationControl } from 'react-map-gl/maplibre';
import type { StyleSpecification } from 'maplibre-gl';
import { MapMarker } from './MapMarker';
import { boundsOf, STATUS_COLORS, type MapViewProps } from './mapLayers';

/** A local style: a plain background and the units as a GeoJSON circle layer. No tiles, glyphs or sprites to fetch. */
function localStyle(props: MapViewProps, dark: boolean): StyleSpecification {
  return {
    version: 8,
    sources: {
      units: {
        type: 'geojson',
        data: {
          type: 'FeatureCollection',
          features: props.units.map((u) => ({
            type: 'Feature',
            id: u.id,
            properties: { id: u.id, color: STATUS_COLORS[u.status] ?? '#757575' },
            geometry: { type: 'Point', coordinates: [u.lng, u.lat] },
          })),
        },
      },
    },
    layers: [
      { id: 'background', type: 'background', paint: { 'background-color': dark ? '#1f2a36' : '#e6edf3' } },
      {
        id: 'unit-points',
        type: 'circle',
        source: 'units',
        layout: { visibility: props.showPoints ? 'visible' : 'none' },
        paint: { 'circle-radius': 26, 'circle-color': ['get', 'color'], 'circle-opacity': 0.18 },
      },
    ],
  };
}

/** The MapLibre map (WebGL), with HTML markers over it. */
export function GlMap(props: MapViewProps) {
  const dark = useTheme().palette.mode === 'dark';
  const style = useMemo(() => localStyle(props, dark), [props.units, props.showPoints, dark]); // eslint-disable-line react-hooks/exhaustive-deps
  const bounds = useMemo(() => boundsOf(props.units), [props.units]);
  return (
    <MapGL
      initialViewState={{ bounds, fitBoundsOptions: { padding: 40 } }}
      mapStyle={style}
      attributionControl={false}
      style={{ width: '100%', height: '100%' }}
    >
      <NavigationControl showCompass={false} position="top-right" />
      {props.shownUnits.map((u) => (
        <Marker key={u.id} longitude={u.lng} latitude={u.lat} anchor="center">
          <MapMarker unit={u} selected={u.id === props.selectedId} onSelect={props.onSelect} />
        </Marker>
      ))}
    </MapGL>
  );
}
