import { createTheme, type Theme } from '@mui/material';

/** The MUI theme for a resolved light or dark mode. */
export function createAtlasTheme(mode: 'light' | 'dark'): Theme {
  return createTheme({
    palette: { mode, primary: { main: mode === 'dark' ? '#7cb5ff' : '#1d5fbf' }, secondary: { main: '#00897b' } },
    shape: { borderRadius: 6 },
    typography: { fontFamily: 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif' },
  });
}
