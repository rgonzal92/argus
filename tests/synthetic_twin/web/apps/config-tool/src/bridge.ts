import { ModuleBridge } from '@atlas/module-manager';

/** Created at import time so no shell message posted on the frame's `load` is missed. */
export const bridge = new ModuleBridge('config-tool', { tokenStorageKey: 'configTool.token' });
