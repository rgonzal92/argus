import { useEffect, useRef } from 'react';
import { makeAutoObservable, reaction, runInAction } from 'mobx';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  isAtlasMessage,
  postToShell,
  type AtlasMessage,
  type AtlasMessageType,
  type ColorSchemeMode,
  type ModuleId,
  type Persona,
} from '@atlas/module-messaging';

interface MeResponse {
  persona: string;
  roles: string[];
  organizationId: string;
  organizations: { id: string; name: string; timezone: string }[];
}

/** A message body without `source`/`moduleId` (filled in by `postToShell`); distributes over unions of types. */
type ToShell<T extends AtlasMessageType> = T extends AtlasMessageType
  ? Omit<Extract<AtlasMessage, { type: T }>, 'source' | 'moduleId'> & { type: T }
  : never;

/** A module's side of the shell protocol. Create it at import time (module scope): the shell posts `accessToken`,
 * `organizationChange` and `colorScheme` on the iframe's `load` event, which can fire before any React effect runs.
 * Opened alone (no shell), it falls back to `/me` for the persona and the organization. */
export class ModuleBridge {
  persona: Persona | null = null;
  roles: string[] = [];
  organizationId: string | null = null;
  timezone = 'UTC';
  colorScheme: ColorSchemeMode = 'system';
  visible = true;
  /** A `link` from the shell not yet followed (it can arrive before the router mounts). */
  linkRequest: { href: string } | null = null;
  /** Bumped on every `cacheRevalidation` from the shell. */
  revalidation = { seq: 0, entities: undefined as string[] | undefined };
  private orgFromShell = false;
  private organizations: MeResponse['organizations'] = [];

  constructor(
    readonly moduleId: ModuleId,
    private readonly options: { tokenStorageKey?: string } = {},
  ) {
    makeAutoObservable(this);
    window.addEventListener('message', this.onMessage);
    void this.loadMe();
  }

  get isAdmin(): boolean {
    return this.persona === 'admin';
  }

  post<T extends AtlasMessageType>(msg: ToShell<T>): void {
    postToShell(this.moduleId, msg as never);
  }

  private onMessage = (e: MessageEvent): void => {
    if (e.origin !== window.__ATLAS__.origins.app || !isAtlasMessage(e.data) || e.data.source !== 'atlas-shell') return;
    const msg = e.data;
    switch (msg.type) {
      case 'accessToken':
        if (this.options.tokenStorageKey) sessionStorage.setItem(this.options.tokenStorageKey, msg.token);
        this.persona = msg.persona;
        this.roles = msg.roles;
        break;
      case 'organizationChange':
        this.orgFromShell = true;
        this.organizationId = msg.organizationId;
        this.timezone = msg.timezone;
        break;
      case 'colorScheme':
        this.colorScheme = msg.mode;
        break;
      case 'frameVisibility':
        this.visible = msg.visible;
        break;
      case 'link':
        this.linkRequest = { href: msg.href };
        break;
      case 'sharedSessionStorage':
        if (msg.value === null) sessionStorage.removeItem(msg.key);
        else sessionStorage.setItem(msg.key, msg.value);
        break;
      case 'cacheRevalidation':
        this.revalidation = { seq: this.revalidation.seq + 1, entities: msg.entities };
        break;
      default:
        break;
    }
  };

  private async loadMe(): Promise<void> {
    const res = await fetch('/me', { credentials: 'same-origin' });
    if (res.status === 401) {
      window.location.reload();
      return;
    }
    if (!res.ok) return;
    const me = (await res.json()) as MeResponse;
    runInAction(() => {
      this.organizations = me.organizations ?? [];
      if (!this.persona) {
        this.persona = me.persona === 'admin' ? 'admin' : 'readonly';
        this.roles = me.roles ?? [];
      }
      if (!this.orgFromShell) {
        this.organizationId = me.organizationId;
        this.timezone = this.organizations.find((o) => o.id === me.organizationId)?.timezone ?? 'UTC';
      }
    });
  }

  /** Hands over the pending shell `link` once. */
  takeLinkRequest(): string | null {
    const href = this.linkRequest?.href ?? null;
    this.linkRequest = null;
    return href;
  }

  /** Runs `effect` whenever the active organization changes (not for the first value). */
  onOrganizationChange(effect: (organizationId: string) => void): () => void {
    return reaction(
      () => this.organizationId,
      (id) => id && effect(id),
    );
  }
}

/** `'light'` or `'dark'` for a scheme mode; `system` follows the browser. */
export function resolveColorScheme(mode: ColorSchemeMode): 'light' | 'dark' {
  if (mode !== 'system') return mode;
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function currentPath(loc: { pathname: string; search: string; hash: string }): string {
  return `${loc.pathname}${loc.search}${loc.hash}`;
}

/** Keeps the module's URL and the shell's in step: follows every `link` the shell sends (replacing, so history gets
 * no second entry), and posts `link` on every location change so the shell URL follows the module. */
export function useShellLinkSync(bridge: ModuleBridge): void {
  const location = useLocation();
  const navigate = useNavigate();
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;
  const path = currentPath(location);

  useEffect(
    () =>
      reaction(
        () => bridge.linkRequest,
        () => {
          const raw = bridge.takeLinkRequest();
          if (raw === null) return;
          const href = currentPath(new URL(raw, window.location.origin));
          if (href !== currentPath(window.location)) navigateRef.current(href, { replace: true });
        },
        { fireImmediately: true },
      ),
    [bridge],
  );

  useEffect(() => {
    bridge.post({ type: 'link', href: path, target: '_self' });
  }, [bridge, path]);
}
