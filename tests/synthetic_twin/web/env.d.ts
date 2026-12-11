/** Served per instance as /runtime-config.js, before the app bundle: where the other origins are, and the build. */
interface AtlasRuntime {
  build: 'a' | 'b';
  role: 'app' | 'main' | 'config_tool' | 'analytics';
  origins: { app: string; main: string; config_tool: string; analytics: string; login: string };
}
interface Window {
  __ATLAS__: AtlasRuntime;
}
