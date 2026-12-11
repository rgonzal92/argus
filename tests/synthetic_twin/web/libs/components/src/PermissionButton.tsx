import { Button, Tooltip, type ButtonProps } from '@mui/material';

/** Whether an action is allowed, and if not, why (shown as the disabled button's tooltip). */
export interface Permission {
  allowed: boolean;
  reason: string;
}

export interface PermissionButtonProps extends ButtonProps {
  /** When `allowed` is false the button gets the real `disabled` attribute and a tooltip with `reason`. */
  permission: Permission;
  /** A second reason to disable (e.g. nothing selected), shown as the tooltip when the permission allows. */
  disabledReason?: string;
}

/** A Button that stays visible without the right: real `disabled` plus a tooltip (in a span, so it still shows). */
export function PermissionButton({ permission, disabledReason, disabled, ...rest }: PermissionButtonProps) {
  const reason = !permission.allowed ? permission.reason : disabled ? disabledReason : undefined;
  const button = <Button {...rest} disabled={!permission.allowed || disabled} />;
  if (!reason) return button;
  return (
    <Tooltip title={reason}>
      <span style={{ display: 'inline-flex' }} data-testid="PermissionButton-reason-tooltip">
        {button}
      </span>
    </Tooltip>
  );
}
