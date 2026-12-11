import { ApolloProvider } from '@apollo/client';
import { AtlasLocalizationProvider, EmptyState, LoadingSpinner, ToastProvider } from '@atlas/components';
import { Box, Button, CssBaseline, ThemeProvider, useMediaQuery } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useMemo } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { client } from './apollo';
import { App } from './App';
import { ShellBridge } from './bridge/ShellBridge';
import { sessionStore } from './stores/SessionStore';
import { createAtlasTheme } from './theme';

void sessionStore.bootstrap();

/** Theme, date pickers, toasts, Apollo and the router around the app, once `/me` has answered. */
const Root = observer(function Root() {
  const prefersDark = useMediaQuery('(prefers-color-scheme: dark)', { noSsr: true });
  const scheme = sessionStore.colorScheme;
  const mode = scheme === 'system' ? (prefersDark ? 'dark' : 'light') : scheme;
  const theme = useMemo(() => createAtlasTheme(mode), [mode]);
  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      <AtlasLocalizationProvider>
        <ToastProvider>
          <ApolloProvider client={client}>
            <BrowserRouter>
              <ShellBridge />
              <Box component="main" sx={{ p: { xs: 1.5, sm: 2 }, minWidth: 0 }}>
                {sessionStore.status === 'ready' && <App />}
                {sessionStore.status === 'loading' && <LoadingSpinner name="App" label="Loading your session" />}
                {sessionStore.status === 'failed' && (
                  <EmptyState
                    testId="SessionEnded-container"
                    title="Your session has ended"
                    description="Sign in again to continue."
                    action={
                      <Button variant="contained" onClick={() => window.location.reload()}>
                        Sign in again
                      </Button>
                    }
                  />
                )}
              </Box>
            </BrowserRouter>
          </ApolloProvider>
        </ToastProvider>
      </AtlasLocalizationProvider>
    </ThemeProvider>
  );
});

createRoot(document.getElementById('root') as HTMLElement).render(<Root />);
