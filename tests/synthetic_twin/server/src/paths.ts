import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

/** The server package root: works for src/*.ts under tsx and for the esbuild bundle dist/index.js. */
export const SERVER_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
export const WEB_ROOT = resolve(SERVER_ROOT, '..', 'web');
export const SCHEMA_PATH = resolve(SERVER_ROOT, 'src', 'schema.graphql');
