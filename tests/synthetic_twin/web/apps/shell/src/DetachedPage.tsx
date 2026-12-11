import { useLocation } from 'react-router-dom';
import { moduleOrigin } from '@atlas/module-manager';
import { useAtlasMessages } from '@atlas/module-messaging';
import { shell } from './ShellStore';

/** `/detached/devices/:deviceId/:tabId`: the main module at the same path, full window, no shell chrome. */
export function DetachedPage() {
  const { pathname, search } = useLocation();
  const origin = moduleOrigin('main');
  useAtlasMessages([origin], (msg) => {
    if (msg.source !== 'atlas-module') return;
    if (msg.type === 'setWindowTitle') document.title = msg.title;
    else if (msg.type === 'colorScheme') shell.setColorScheme(msg.mode, 'main');
    else if (msg.type === 'link' && msg.target === '_blank') window.open(msg.href, '_blank', 'noopener');
  });
  return (
    <iframe
      id="module-main"
      data-testid="ModuleFrame-main-iframe"
      title="Main"
      src={origin + pathname + search}
      ref={shell.frameRef('main')}
      onLoad={() => void shell.frameLoaded('main')}
      style={{ position: 'fixed', inset: 0, width: '100%', height: '100%', border: 0 }}
    />
  );
}
