import { makeAutoObservable, reaction, runInAction } from 'mobx';
import type { ConfigPreset } from '../api';
import { http } from '../http';
import { bridge } from '../bridge';

type Draft = { name: string; description: string };

/** Presets and the one being edited. While the draft differs from the preset, the shell is told (`blockClose`), so
 * an org switch asks first; an org change drops the draft. There is no preset write endpoint: Save keeps the change
 * in this tab only. */
export class PresetStore {
  presets: ConfigPreset[] = [];
  error: string | null = null;
  selectedId: string | null = null;
  draft: Draft | null = null;

  constructor() {
    makeAutoObservable(this);
    reaction(
      () => this.dirty,
      (dirty) => bridge.post(dirty ? { type: 'blockClose', reason: 'Unsaved preset' } : { type: 'blockReleased' }),
    );
    bridge.onOrganizationChange(() => this.cancel());
  }

  get selected(): ConfigPreset | undefined {
    return this.presets.find((p) => p.id === this.selectedId);
  }

  get dirty(): boolean {
    const p = this.selected;
    return !!p && !!this.draft && (this.draft.name !== p.name || this.draft.description !== p.description);
  }

  async load(): Promise<void> {
    try {
      const presets = (await http.get('/api/config-presets')) as ConfigPreset[];
      runInAction(() => {
        this.presets = presets;
        this.error = null;
      });
    } catch (e) {
      runInAction(() => {
        this.error = (e as Error).message;
      });
    }
  }

  select(id: string): void {
    const p = this.presets.find((x) => x.id === id);
    if (!p || this.dirty) return;
    this.selectedId = id;
    this.draft = { name: p.name, description: p.description };
  }

  edit(field: keyof Draft, value: string): void {
    if (this.draft) this.draft[field] = value;
  }

  save(): void {
    const p = this.selected;
    if (!p || !this.draft) return;
    Object.assign(p, this.draft);
    this.draft = { ...this.draft };
  }

  cancel(): void {
    this.selectedId = null;
    this.draft = null;
  }
}

export const presetStore = new PresetStore();
