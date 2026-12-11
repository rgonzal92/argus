import { isAtlasMessage, type AtlasMessage, type ColorSchemeMode, type Persona } from '@atlas/module-messaging';
import { makeAutoObservable, runInAction } from 'mobx';

/** An organization the signed-in user can switch to. */
export interface OrgSummary {
  id: string;
  name: string;
  timezone: string;
}

/** The JSON `GET /me` answers. */
interface MeResponse {
  persona: Persona;
  roles: string[];
  username: string;
  organizationId: string;
  organizations: OrgSummary[];
}

let revalidate: (entities?: string[]) => void = () => undefined;

/** Called on the shell's `cacheRevalidation` message; apollo.ts sets it to refetch the active queries. */
export function setCacheRevalidator(fn: (entities?: string[]) => void): void {
  revalidate = fn;
}

/**
 * Who is signed in and in which org, from `GET /me` and the shell's messages (accessToken, organizationChange,
 * colorScheme, link, frameVisibility, sharedSessionStorage, cacheRevalidation). A value the shell sent before
 * `/me` answered wins over `/me`'s.
 */
export class SessionStore {
  status: 'loading' | 'ready' | 'failed' = 'loading';
  persona: Persona = 'readonly';
  roles: string[] = [];
  username = '';
  token: string | null = null;
  organizationId = '';
  timezone = 'UTC';
  organizations: OrgSummary[] = [];
  colorScheme: ColorSchemeMode = 'system';
  frameVisible = true;
  /** A path the shell asked this module to show; ShellBridge navigates to it. */
  pendingHref: string | null = null;
  private orgFromShell = false;
  private personaFromShell = false;

  constructor() {
    makeAutoObservable(this, {}, { autoBind: true });
  }

  /** The active org's display name. */
  get organizationName(): string {
    return this.organizations.find((o) => o.id === this.organizationId)?.name ?? '';
  }

  /** Loads the session from `GET /me` (cookie session). A redirect (session gone) marks it failed. */
  async bootstrap(): Promise<void> {
    try {
      const res = await fetch('/me', { method: 'GET', redirect: 'manual', headers: { accept: 'application/json' } });
      if (!res.ok) throw new Error(`GET /me answered ${res.status}`);
      const me = (await res.json()) as MeResponse;
      runInAction(() => this.applyMe(me));
    } catch {
      runInAction(() => {
        this.status = 'failed';
      });
    }
  }

  private applyMe(me: MeResponse): void {
    this.organizations = me.organizations ?? [];
    this.username = me.username;
    if (!this.personaFromShell) {
      this.persona = me.persona;
      this.roles = me.roles ?? [];
    }
    if (!this.orgFromShell) {
      this.organizationId = me.organizationId;
      this.timezone = this.organizations.find((o) => o.id === me.organizationId)?.timezone ?? 'UTC';
    }
    this.status = 'ready';
  }

  /** Applies one message from the shell. */
  receive(msg: AtlasMessage): void {
    switch (msg.type) {
      case 'accessToken':
        this.token = msg.token;
        this.persona = msg.persona;
        this.roles = msg.roles;
        this.personaFromShell = true;
        break;
      case 'organizationChange':
        this.setOrganization(msg.organizationId, msg.timezone);
        this.orgFromShell = true;
        break;
      case 'colorScheme':
        this.colorScheme = msg.mode;
        break;
      case 'link':
        this.pendingHref = toPath(msg.href);
        break;
      case 'frameVisibility':
        this.frameVisible = msg.visible;
        break;
      case 'sharedSessionStorage':
        if (msg.value === null) sessionStorage.removeItem(msg.key);
        else sessionStorage.setItem(msg.key, msg.value);
        break;
      case 'cacheRevalidation':
        revalidate(msg.entities);
        break;
      default:
        break;
    }
  }

  /** Switches the active org (and its time zone). */
  setOrganization(organizationId: string, timezone?: string): void {
    this.organizationId = organizationId;
    this.timezone = timezone ?? this.organizations.find((o) => o.id === organizationId)?.timezone ?? this.timezone;
  }

  /** Sets the appearance; the theme follows. */
  setColorScheme(mode: ColorSchemeMode): void {
    this.colorScheme = mode;
  }

  /** Returns and clears the path the shell asked for. */
  takePendingHref(): string | null {
    const href = this.pendingHref;
    this.pendingHref = null;
    return href;
  }
}

function toPath(href: string): string {
  try {
    const u = new URL(href, window.location.origin);
    return u.pathname + u.search + u.hash;
  } catch {
    return href;
  }
}

/** The one session store. */
export const sessionStore = new SessionStore();

// Module scope on purpose: the shell posts on the iframe's `load` event, before any React effect runs.
window.addEventListener('message', (e: MessageEvent) => {
  if (e.origin !== window.__ATLAS__.origins.app || !isAtlasMessage(e.data) || e.data.source !== 'atlas-shell') return;
  sessionStore.receive(e.data);
});
