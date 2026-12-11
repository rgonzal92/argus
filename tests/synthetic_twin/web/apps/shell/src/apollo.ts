import { ApolloClient, HttpLink, InMemoryCache, split } from '@apollo/client';
import { GraphQLWsLink } from '@apollo/client/link/subscriptions';
import { getMainDefinition } from '@apollo/client/utilities';
import { createClient } from 'graphql-ws';
import { shell } from './ShellStore';

const wsUrl = `${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/graphql`;

/** The shell's own graphql-ws connection. It subscribes to nothing; it is held open (`lazy: false`) so
 * `ConnectionAlert-banner-alert` can say when live updates are cut off. */
export const wsClient = createClient({
  url: wsUrl,
  lazy: false,
  retryAttempts: Infinity,
  shouldRetry: () => true,
  onNonLazyError: () => shell.setWsConnected(false),
  on: {
    connected: () => shell.setWsConnected(true),
    closed: () => shell.setWsConnected(false),
  },
});

const httpLink = new HttpLink({ uri: '/graphql', credentials: 'same-origin' });

export const apolloClient = new ApolloClient({
  link: split(
    ({ query }) => {
      const def = getMainDefinition(query);
      return def.kind === 'OperationDefinition' && def.operation === 'subscription';
    },
    new GraphQLWsLink(wsClient),
    httpLink,
  ),
  cache: new InMemoryCache(),
});
