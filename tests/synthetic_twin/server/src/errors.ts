import { GraphQLError } from 'graphql';

export const forbidden = (): GraphQLError => new GraphQLError('forbidden', { extensions: { code: 'FORBIDDEN' } });
export const badInput = (message: string): GraphQLError =>
  new GraphQLError(message, { extensions: { code: 'BAD_USER_INPUT' } });
export const notFound = (what: string): GraphQLError =>
  new GraphQLError(`${what} not found`, { extensions: { code: 'NOT_FOUND' } });
