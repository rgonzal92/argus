import { Alert, Snackbar, type AlertColor } from '@mui/material';
import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react';

/** How long a toast stays: README "Toasts auto-dismiss after 5 s". */
export const TOAST_MS = 5000;

interface ToastState {
  key: number;
  message: string;
  severity: AlertColor;
}

/** Shows one toast at a time. */
export interface ToastApi {
  show: (message: string, severity?: AlertColor) => void;
}

const ToastContext = createContext<ToastApi>({ show: () => undefined });

/** Provides `useToast()`; renders the snackbar (`Toast-container`, text in `Toast-message-display`). */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toast, setToast] = useState<ToastState | null>(null);
  const show = useCallback((message: string, severity: AlertColor = 'success') => {
    setToast({ key: Date.now(), message, severity });
  }, []);
  const api = useMemo(() => ({ show }), [show]);
  const close = () => setToast(null);
  return (
    <ToastContext.Provider value={api}>
      {children}
      <Snackbar
        key={toast?.key}
        open={toast !== null}
        autoHideDuration={TOAST_MS}
        onClose={(_, why) => why !== 'clickaway' && close()}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'center' }}
        data-testid="Toast-container"
      >
        <Alert severity={toast?.severity ?? 'success'} onClose={close} variant="filled" data-testid="Toast-message-display">
          {toast?.message}
        </Alert>
      </Snackbar>
    </ToastContext.Provider>
  );
}

/** The toast API of the nearest `ToastProvider`. */
export function useToast(): ToastApi {
  return useContext(ToastContext);
}
