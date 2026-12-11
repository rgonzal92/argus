import { Box, Button, TextField } from '@mui/material';
import { useEffect, useState } from 'react';
import { ConfirmDialog } from './Dialogs';
import { PermissionButton, type Permission } from './PermissionButton';
import { testIds } from './testids';

/** A saved column and filter preset. */
export interface SharedViewItem {
  id: string;
  name: string;
}

export interface SharedViewsButtonGroupProps {
  views: SharedViewItem[];
  activeId: string | null;
  onSelect: (id: string | null) => void;
  onCreate: (name: string) => void;
  onRename: (id: string, name: string) => void;
  onDelete: (id: string) => void;
  /** Who may create, rename and delete views. */
  permission: Permission;
}

type Editing = { mode: 'create' } | { mode: 'rename'; id: string } | null;

/**
 * Saved views: one toggle button per view (`SharedViewsButtonGroup-view-button`, `data-itemid`), plus create,
 * rename and delete (`-create-button`, `-rename-button`, `-delete-button`). Names are asked in
 * `SharedViewNameDialog-container`, deletes confirmed in `DeleteSharedViewDialog-container`.
 */
export function SharedViewsButtonGroup(props: SharedViewsButtonGroupProps) {
  const { views, activeId, onSelect, permission } = props;
  const [editing, setEditing] = useState<Editing>(null);
  const [deleting, setDeleting] = useState(false);
  const [name, setName] = useState('');
  const active = views.find((v) => v.id === activeId);
  useEffect(() => {
    if (editing) setName(editing.mode === 'rename' ? (active?.name ?? '') : '');
  }, [editing]); // only when the dialog opens: later renames of the view must not reset typing

  const save = () => {
    const trimmed = name.trim();
    if (!trimmed || !editing) return;
    if (editing.mode === 'create') props.onCreate(trimmed);
    else props.onRename(editing.id, trimmed);
    setEditing(null);
  };
  const noView = 'Choose a saved view first';
  return (
    <Box
      data-testid="SharedViewsButtonGroup-container"
      role="group"
      aria-label="Saved views"
      sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, alignItems: 'center' }}
    >
      {views.map((v) => (
        <Button
          key={v.id}
          size="small"
          variant={v.id === activeId ? 'contained' : 'outlined'}
          aria-pressed={v.id === activeId}
          data-testid="SharedViewsButtonGroup-view-button"
          data-itemid={v.id}
          onClick={() => onSelect(v.id === activeId ? null : v.id)}
        >
          {v.name}
        </Button>
      ))}
      <PermissionButton
        size="small"
        permission={permission}
        onClick={() => setEditing({ mode: 'create' })}
        data-testid="SharedViewsButtonGroup-create-button"
      >
        Save view
      </PermissionButton>
      <PermissionButton
        size="small"
        permission={permission}
        disabled={!active}
        disabledReason={noView}
        onClick={() => active && setEditing({ mode: 'rename', id: active.id })}
        data-testid="SharedViewsButtonGroup-rename-button"
      >
        Rename
      </PermissionButton>
      <PermissionButton
        size="small"
        color="error"
        permission={permission}
        disabled={!active}
        disabledReason={noView}
        onClick={() => setDeleting(true)}
        data-testid="SharedViewsButtonGroup-delete-button"
      >
        Delete
      </PermissionButton>
      <ConfirmDialog
        name="SharedViewName"
        open={editing !== null}
        title={editing?.mode === 'rename' ? 'Rename view' : 'Save current view'}
        confirmLabel="Save"
        confirmDisabled={!name.trim()}
        onConfirm={save}
        onCancel={() => setEditing(null)}
      >
        <TextField
          label="View name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && save()}
          fullWidth
          margin="dense"
          autoFocus
          slotProps={{ htmlInput: { ...testIds('SharedViewNameDialog-name-input'), maxLength: 40 } }}
        />
      </ConfirmDialog>
      <ConfirmDialog
        name="DeleteSharedView"
        open={deleting}
        title="Delete view"
        confirmLabel="Delete"
        danger
        onConfirm={() => {
          if (active) props.onDelete(active.id);
          setDeleting(false);
        }}
        onCancel={() => setDeleting(false)}
      >
        Delete the saved view &quot;{active?.name}&quot; for everyone?
      </ConfirmDialog>
    </Box>
  );
}
