import { postToShell } from '@atlas/module-messaging';
import { useEffect } from 'react';

/** Sets the document title and tells the shell (`setWindowTitle`). Call once per page. */
export function useWindowTitle(title: string): void {
  useEffect(() => {
    document.title = `${title} | Atlas Ops`;
    postToShell('main', { type: 'setWindowTitle', title });
  }, [title]);
}

/** While `blocking`, the shell guards org switches and tab closes (`blockClose`); `blockReleased` when it ends. */
export function useBlockClose(blocking: boolean, reason = 'You have unsaved changes'): void {
  useEffect(() => {
    if (!blocking) return undefined;
    postToShell('main', { type: 'blockClose', reason });
    return () => postToShell('main', { type: 'blockReleased' });
  }, [blocking, reason]);
}

/** Asks the shell to open a unit in a detached window; opens it here when there is no shell. */
export function detachUnit(deviceId: string, tabId: string): void {
  if (window.parent === window) {
    window.open(`/detached/devices/${encodeURIComponent(deviceId)}/${encodeURIComponent(tabId)}`, '_blank', 'noopener');
    return;
  }
  postToShell('main', { type: 'detach', deviceId, tabId });
}
