import { useMemo } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { ApolloProvider } from '@apollo/client';
import { CssBaseline, GlobalStyles, ThemeProvider, createTheme } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { resolveColorScheme } from '@atlas/module-manager';
import { apolloClient } from './apollo';
import { App } from './App';
import { shell } from './ShellStore';

const Root = observer(function Root() {
  const mode = resolveColorScheme(shell.colorScheme);
  const theme = useMemo(() => createTheme({ palette: { mode } }), [mode]);
  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      <GlobalStyles styles={{ 'html, body, #root': { height: '100%', overflow: 'hidden' } }} />
      <App />
    </ThemeProvider>
  );
});

createRoot(document.getElementById('root')!).render(
  <ApolloProvider client={apolloClient}>
    <BrowserRouter>
      <Root />
    </BrowserRouter>
  </ApolloProvider>,
);
