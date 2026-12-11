import { useMemo } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { ApolloClient, ApolloProvider, HttpLink, InMemoryCache } from '@apollo/client';
import { CssBaseline, ThemeProvider, createTheme } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { resolveColorScheme } from '@atlas/module-manager';
import { bridge } from './bridge';
import { App } from './App';

const apolloClient = new ApolloClient({
  link: new HttpLink({ uri: '/graphql', credentials: 'same-origin' }),
  cache: new InMemoryCache(),
});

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
  <ApolloProvider client={apolloClient}>
    <BrowserRouter>
      <Root />
    </BrowserRouter>
  </ApolloProvider>,
);
