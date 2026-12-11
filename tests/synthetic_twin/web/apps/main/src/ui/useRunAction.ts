import { useToast } from '@atlas/components';
import { useCallback } from 'react';

/** Runs a request and toasts the outcome: `success` when it resolves, the error message when it fails. */
export function useRunAction() {
  const toast = useToast();
  return useCallback(
    async <T,>(run: () => Promise<T>, success: string | ((result: T) => string)): Promise<T | null> => {
      try {
        const result = await run();
        toast.show(typeof success === 'function' ? success(result) : success, 'success');
        return result;
      } catch (e) {
        toast.show(e instanceof Error && e.message ? e.message : 'The request failed', 'error');
        return null;
      }
    },
    [toast],
  );
}
