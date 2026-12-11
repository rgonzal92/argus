import { observer } from 'mobx-react-lite';
import { MODULES, moduleOrigin } from '@atlas/module-manager';
import type { ModuleId } from '@atlas/module-messaging';
import { shell } from './ShellStore';

const frameStyle = { position: 'absolute', inset: 0, width: '100%', height: '100%', border: 0 } as const;

/** One iframe per visited module, in a fixed order. Created on first visit at the shell's path; afterwards only the
 * `hidden` attribute changes (never unmounted, never a new `src`), so each module keeps its state. */
export const PersistentFrames = observer(function PersistentFrames({ active }: { active: ModuleId | null }) {
  return (
    <>
      {MODULES.filter((m) => shell.mounted[m.id]).map((m) => (
        <iframe
          key={m.id}
          id={`module-${m.id}`}
          data-testid={`ModuleFrame-${m.testIdStem}-iframe`}
          title={m.label}
          src={moduleOrigin(m.id) + shell.mounted[m.id]}
          hidden={m.id !== active}
          ref={shell.frameRef(m.id)}
          onLoad={() => void shell.frameLoaded(m.id)}
          style={frameStyle}
        />
      ))}
    </>
  );
});
