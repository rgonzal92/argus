import { makeAutoObservable } from 'mobx';
import type { ModuleId } from '@atlas/module-messaging';

/** Which modules hold unsaved edits (they sent `blockClose` and no `blockReleased` since), and why. Observable. */
export class DirtyModuleTracker {
  private readonly blocks = new Map<ModuleId, string | undefined>();

  constructor() {
    makeAutoObservable(this);
  }

  block(moduleId: ModuleId, reason?: string): void {
    this.blocks.set(moduleId, reason);
  }

  release(moduleId: ModuleId): void {
    this.blocks.delete(moduleId);
  }

  clear(): void {
    this.blocks.clear();
  }

  get isBlocked(): boolean {
    return this.blocks.size > 0;
  }

  get blockedModules(): ModuleId[] {
    return [...this.blocks.keys()];
  }

  /** One entry per blocked module; `reason` is what the module sent, if anything. */
  get reasons(): { moduleId: ModuleId; reason?: string }[] {
    return [...this.blocks.entries()].map(([moduleId, reason]) => ({ moduleId, reason }));
  }
}
