import { useEffect, useRef } from 'react';

/** The typed window.postMessage protocol between the shell and its module iframes (12 kinds). Every message carries
 * `source`, so messages from anything else on the page (extensions, devtools) are ignored. */
export type ModuleId = 'main' | 'config-tool' | 'analytics';
export type ColorSchemeMode = 'system' | 'light' | 'dark';
export type Persona = 'admin' | 'readonly';

type FromShell = { source: 'atlas-shell' };
type FromModule = { source: 'atlas-module'; moduleId: ModuleId };
type FromEither = { source: 'atlas-shell' | 'atlas-module'; moduleId?: ModuleId };

export type AtlasMessage =
  | (FromShell & { type: 'accessToken'; token: string; persona: Persona; roles: string[] })
  | (FromShell & { type: 'frameVisibility'; moduleId: ModuleId; visible: boolean })
  | (FromModule & { type: 'organizationSwitch'; organizationId: string })
  | (FromShell & { type: 'organizationChange'; organizationId: string; timezone: string })
  | (FromEither & { type: 'link'; href: string; target: '_self' | '_blank' })
  | (FromModule & { type: 'detach'; deviceId: string; tabId: string })
  | (FromModule & { type: 'setWindowTitle'; title: string })
  | (FromModule & { type: 'blockClose'; reason?: string })
  | (FromModule & { type: 'blockReleased' })
  | (FromEither & { type: 'colorScheme'; mode: ColorSchemeMode })
  | (FromEither & { type: 'sharedSessionStorage'; key: string; value: string | null })
  | (FromEither & { type: 'cacheRevalidation'; entities?: string[] });

export type AtlasMessageType = AtlasMessage['type'];
export const MESSAGE_TYPES: readonly AtlasMessageType[] = [
  'accessToken',
  'frameVisibility',
  'organizationSwitch',
  'organizationChange',
  'link',
  'detach',
  'setWindowTitle',
  'blockClose',
  'blockReleased',
  'colorScheme',
  'sharedSessionStorage',
  'cacheRevalidation',
];

export function isAtlasMessage(data: unknown): data is AtlasMessage {
  if (typeof data !== 'object' || data === null) return false;
  const d = data as { source?: unknown; type?: unknown };
  return (d.source === 'atlas-shell' || d.source === 'atlas-module') && MESSAGE_TYPES.includes(d.type as AtlasMessageType);
}

type Payload<T extends AtlasMessageType> = Omit<Extract<AtlasMessage, { type: T }>, 'source' | 'moduleId'>;

/** From a module iframe to the shell (the parent window, on the shell's origin). */
export function postToShell<T extends AtlasMessageType>(moduleId: ModuleId, msg: Payload<T> & { type: T }): void {
  if (window.parent === window) return; // detached or opened alone: no shell to tell
  window.parent.postMessage({ ...msg, source: 'atlas-module', moduleId }, window.__ATLAS__.origins.app);
}

/** From the shell to one module iframe, on that module's origin. */
export function postToModule<T extends AtlasMessageType>(
  frame: HTMLIFrameElement | null,
  origin: string,
  msg: Payload<T> & { type: T } & { moduleId?: ModuleId },
): void {
  frame?.contentWindow?.postMessage({ ...msg, source: 'atlas-shell' }, origin);
}

/** Calls `handler` for every protocol message from one of `origins`; anything else is ignored. */
export function useAtlasMessages(origins: string[], handler: (msg: AtlasMessage, event: MessageEvent) => void): void {
  const ref = useRef(handler);
  ref.current = handler;
  const key = origins.join(' ');
  useEffect(() => {
    const allowed = new Set(key.split(' '));
    const listener = (e: MessageEvent) => {
      if (allowed.has(e.origin) && isAtlasMessage(e.data)) ref.current(e.data, e);
    };
    window.addEventListener('message', listener);
    return () => window.removeEventListener('message', listener);
  }, [key]);
}
