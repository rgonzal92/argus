import { makeAutoObservable, observable, runInAction } from 'mobx';
import { DirtyModuleTracker, MODULES, moduleOrigin } from '@atlas/module-manager';
import {
  postToModule,
  type AtlasMessage,
  type AtlasMessageType,
  type ColorSchemeMode,
  type ModuleId,
  type Persona,
} from '@atlas/module-messaging';

interface MeResponse {
  persona: string;
  roles: string[];
  username: string;
  organizationId: string;
  organizations: { id: string; name: string; timezone: string }[];
}

type ToModule<T extends AtlasMessageType> = T extends AtlasMessageType
  ? Omit<Extract<AtlasMessage, { type: T }>, 'source' | 'moduleId'> & { type: T; moduleId?: ModuleId }
  : never;

const ORG_KEY = 'atlasActiveOrg';
const SCHEMES: readonly ColorSchemeMode[] = ['system', 'light', 'dark'];

async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(path, { credentials: 'same-origin' });
  if (res.status === 401) {
    window.location.reload(); // the server redirects a page load without a session to sign-in
    return new Promise<T>(() => {});
  }
  if (!res.ok) throw new Error(`${path} answered ${res.status}`);
  return (await res.json()) as T;
}

/** Shell state: who is signed in, the active org, the colour scheme, the module frames and their messages. */
export class ShellStore {
  me: MeResponse | null = null;
  activeOrgId: string | null = null;
  colorScheme: ColorSchemeMode = 'system';
  /** True after the shell's graphql-ws connection closed, until it connects again. */
  wsDisconnected = false;
  /** The org the user asked for while a module was blocked; the unsaved-changes dialog is open while set. */
  pendingOrgId: string | null = null;
  /** Mounted module frames, with the path each was created at (its `src`, never changed afterwards). */
  mounted: Partial<Record<ModuleId, string>> = {};
  /** The path each mounted module shows, as far as the shell knows. */
  modulePaths: Partial<Record<ModuleId, string>> = {};
  /** Last `setWindowTitle` of each module. */
  titles: Partial<Record<ModuleId, string>> = {};
  readonly tracker = new DirtyModuleTracker();
  readonly ready: Promise<void>;

  private token: string | null = null;
  private readonly frames = new Map<ModuleId, HTMLIFrameElement>();
  private readonly frameRefs = new Map<ModuleId, (el: HTMLIFrameElement | null) => void>();
  private readonly loaded = new Set<ModuleId>();
  private readonly shared = new Map<string, string>();

  constructor() {
    makeAutoObservable<ShellStore, 'token' | 'frames' | 'frameRefs' | 'loaded' | 'shared'>(this, {
      // `me` stays a plain object: its arrays go into postMessage, which cannot clone MobX proxies.
      me: observable.ref,
      ready: false,
      tracker: false,
      token: false,
      frames: false,
      frameRefs: false,
      loaded: false,
      shared: false,
    });
    this.ready = this.load();
  }

  get persona(): Persona {
    return this.me?.persona === 'admin' ? 'admin' : 'readonly';
  }

  get isAdmin(): boolean {
    return this.me?.persona === 'admin';
  }

  get organizations(): MeResponse['organizations'] {
    return this.me?.organizations ?? [];
  }

  get activeOrg(): MeResponse['organizations'][number] | undefined {
    return this.organizations.find((o) => o.id === this.activeOrgId);
  }

  private async load(): Promise<void> {
    const [me, { token }] = await Promise.all([getJson<MeResponse>('/me'), getJson<{ token: string }>('/api/token')]);
    this.token = token;
    runInAction(() => {
      this.me = me;
      const saved = localStorage.getItem(ORG_KEY);
      this.activeOrgId = me.organizations.some((o) => o.id === saved) ? saved : me.organizationId;
    });
  }

  setWsConnected(connected: boolean): void {
    this.wsDisconnected = !connected;
  }

  // ---- organization switching (guarded by blockClose) ----

  requestOrgSwitch(organizationId: string): void {
    if (organizationId === this.activeOrgId || !this.organizations.some((o) => o.id === organizationId)) return;
    if (this.tracker.isBlocked) this.pendingOrgId = organizationId;
    else this.commitOrg(organizationId);
  }

  stay(): void {
    this.pendingOrgId = null;
  }

  /** Switches anyway. Every module is told the new org and drops its edits, so the blocks go too. */
  discard(): void {
    const id = this.pendingOrgId;
    this.pendingOrgId = null;
    if (!id) return;
    this.tracker.clear();
    this.commitOrg(id);
  }

  private commitOrg(organizationId: string): void {
    this.activeOrgId = organizationId;
    localStorage.setItem(ORG_KEY, organizationId);
    this.broadcast({ type: 'organizationChange', organizationId, timezone: this.activeOrg?.timezone ?? 'UTC' });
  }

  // ---- colour scheme, shared session storage ----

  setColorScheme(mode: string, from?: ModuleId): void {
    if (!SCHEMES.includes(mode as ColorSchemeMode) || mode === this.colorScheme) return;
    this.colorScheme = mode as ColorSchemeMode;
    this.broadcast({ type: 'colorScheme', mode: this.colorScheme }, from);
  }

  shareSessionValue(key: string, value: string | null, from: ModuleId): void {
    if (value === null) {
      sessionStorage.removeItem(key);
      this.shared.delete(key);
    } else {
      sessionStorage.setItem(key, value);
      this.shared.set(key, value);
    }
    this.broadcast({ type: 'sharedSessionStorage', key, value }, from);
  }

  // ---- frames ----

  mount(moduleId: ModuleId, path: string): void {
    if (this.mounted[moduleId]) return;
    this.mounted[moduleId] = path;
    this.modulePaths[moduleId] = path;
  }

  setModulePath(moduleId: ModuleId, path: string): void {
    this.modulePaths[moduleId] = path;
  }

  setTitle(moduleId: ModuleId, title: string): void {
    this.titles[moduleId] = title;
  }

  /** A stable ref callback per module, so React never detaches and re-attaches the frame. */
  frameRef(moduleId: ModuleId): (el: HTMLIFrameElement | null) => void {
    let ref = this.frameRefs.get(moduleId);
    if (!ref) {
      ref = (el) => {
        if (el) this.frames.set(moduleId, el);
        else {
          this.frames.delete(moduleId);
          this.loaded.delete(moduleId);
        }
      };
      this.frameRefs.set(moduleId, ref);
    }
    return ref;
  }

  /** On every `load` of a module frame: hand it the token, the org, the scheme, its visibility, shared session
   * values, and the path the shell moved on to while it was loading. */
  async frameLoaded(moduleId: ModuleId): Promise<void> {
    await this.ready;
    const frame = this.frames.get(moduleId);
    if (!frame || !this.me || !this.token) return;
    this.loaded.add(moduleId);
    this.post(moduleId, { type: 'accessToken', token: this.token, persona: this.persona, roles: this.me.roles });
    if (this.activeOrgId) {
      this.post(moduleId, {
        type: 'organizationChange',
        organizationId: this.activeOrgId,
        timezone: this.activeOrg?.timezone ?? 'UTC',
      });
    }
    this.post(moduleId, { type: 'colorScheme', mode: this.colorScheme });
    this.post(moduleId, { type: 'frameVisibility', moduleId, visible: !frame.hidden });
    for (const [key, value] of this.shared) this.post(moduleId, { type: 'sharedSessionStorage', key, value });
    const path = this.modulePaths[moduleId];
    if (path && path !== this.mounted[moduleId]) this.post(moduleId, { type: 'link', href: path, target: '_self' });
  }

  /** Only to frames that finished loading: before that the frame is still on another origin. */
  post<T extends AtlasMessageType>(moduleId: ModuleId, msg: ToModule<T>): void {
    if (!this.loaded.has(moduleId)) return;
    postToModule(this.frames.get(moduleId) ?? null, moduleOrigin(moduleId), msg as never);
  }

  broadcast<T extends AtlasMessageType>(msg: ToModule<T>, except?: ModuleId): void {
    for (const m of MODULES) if (m.id !== except) this.post(m.id, msg);
  }

  /** Tells each loaded frame whether it is the one on screen. */
  showOnly(active: ModuleId | null): void {
    for (const m of MODULES) this.post(m.id, { type: 'frameVisibility', moduleId: m.id, visible: m.id === active });
  }
}

export const shell = new ShellStore();
