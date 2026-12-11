import { ApolloClient, ApolloLink, HttpLink, InMemoryCache, split } from '@apollo/client';
import { GraphQLWsLink } from '@apollo/client/link/subscriptions';
import { getMainDefinition } from '@apollo/client/utilities';
import { createClient } from 'graphql-ws';
import { makeAutoObservable } from 'mobx';
import { sessionStore, setCacheRevalidator } from './stores/SessionStore';

/** Whether the graphql-ws socket is open (widgets show it as their stream status). */
class WsConnection {
  connected = false;
  constructor() {
    makeAutoObservable(this);
  }
  set(connected: boolean): void {
    this.connected = connected;
  }
}
export const wsConnection = new WsConnection();

/** A W3C traceparent with a fresh random trace id; the server appends it to its log line as trace_id. */
export function newTraceparent(): string {
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `00-${hex.slice(0, 32)}-${hex.slice(32, 48)}-01`;
}

function authorization(): Record<string, string> {
  return sessionStore.token ? { authorization: `Bearer ${sessionStore.token}` } : {};
}

const wsScheme = window.location.protocol === 'https:' ? 'wss' : 'ws';

/** The graphql-ws client for subscriptions, on this origin's `/graphql` (cookie session, or `{token}` when known). */
export const wsClient = createClient({
  url: `${wsScheme}://${window.location.host}/graphql`,
  lazy: true,
  retryAttempts: Number.MAX_SAFE_INTEGER,
  shouldRetry: () => true,
  connectionParams: () => (sessionStore.token ? { token: sessionStore.token } : {}),
  on: {
    connected: () => wsConnection.set(true),
    closed: () => wsConnection.set(false),
  },
});

const headersLink = new ApolloLink((operation, forward) => {
  operation.setContext(({ headers = {} }: { headers?: Record<string, string> }) => ({
    headers: { ...headers, traceparent: newTraceparent(), ...authorization() },
  }));
  return forward(operation);
});

// HttpLink always sends operationName in the JSON body.
const httpLink = new HttpLink({ uri: '/graphql', credentials: 'same-origin' });

const link = split(
  ({ query }) => {
    const def = getMainDefinition(query);
    return def.kind === 'OperationDefinition' && def.operation === 'subscription';
  },
  new GraphQLWsLink(wsClient),
  headersLink.concat(httpLink),
);

/** The main module's Apollo client: subscriptions over graphql-ws, everything else over HTTP. */
export const client = new ApolloClient({
  link,
  cache: new InMemoryCache({
    typePolicies: {
      Unit: { fields: { settings: { merge: true } } },
      ScheduledTask: { fields: { recurrence: { merge: true } } },
    },
  }),
  defaultOptions: { watchQuery: { fetchPolicy: 'cache-and-network' } },
});

setCacheRevalidator(() => {
  void client.refetchQueries({ include: 'active' });
});
