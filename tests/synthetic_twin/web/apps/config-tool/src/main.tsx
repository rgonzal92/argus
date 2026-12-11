import { useMemo } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter, useRoutes } from 'react-router-dom';
import { CssBaseline, ThemeProvider, createTheme } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { resolveColorScheme, useShellLinkSync } from '@atlas/module-manager';
import { bridge } from './bridge';
import { routes } from './routes';

function App() {
  useShellLinkSync(bridge);
  return useRoutes(routes);
}

const Root = observer(function Root() {
  const mode = resolveColorScheme(bridge.colorScheme);
  const theme = useMemo(() => createTheme({ palette: { mode } }), [mode]);
  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      <App />
    </ThemeProvider>
  );
});

createRoot(document.getElementById('root')!).render(
  <BrowserRouter>
    <Root />
  </BrowserRouter>,
);
