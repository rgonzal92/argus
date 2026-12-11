import react from '@vitejs/plugin-react';
import { fileURLToPath } from 'node:url';
import type { UserConfig } from 'vite';

const web = fileURLToPath(new URL('.', import.meta.url));

/** The Vite config every app shares: React, the @atlas/* aliases (as in web/tsconfig.json), output in web/dist/<app>. */
export function atlasApp(app: string): UserConfig {
  return {
    root: `${web}apps/${app}`,
    plugins: [react()],
    resolve: {
      alias: [
        { find: '@atlas/components', replacement: `${web}libs/components/src/index.ts` },
        { find: '@atlas/module-messaging', replacement: `${web}libs/module-messaging/src/index.ts` },
        { find: '@atlas/module-manager', replacement: `${web}libs/module-manager/src/index.ts` },
        { find: /^@atlas\/(main|shell|config-tool|analytics)\/(.*)$/, replacement: `${web}apps/$1/src/$2` },
      ],
    },
    build: { outDir: `${web}dist/${app}`, emptyOutDir: true, chunkSizeWarningLimit: 4000 },
  };
}
