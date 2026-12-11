import { useLayoutEffect, useRef, useState, type MouseEvent } from 'react';
import { observer } from 'mobx-react-lite';
import { Link as RouterLink, useNavigate } from 'react-router-dom';
import { Box, Button, IconButton, InputBase, Menu, MenuItem, NativeSelect } from '@mui/material';
import AccountCircle from '@mui/icons-material/AccountCircle';
import MoreHoriz from '@mui/icons-material/MoreHoriz';
import { MODULES, type ModuleDefinition } from '@atlas/module-manager';
import type { ModuleId } from '@atlas/module-messaging';
import { useOrganizationsQuery } from './graphql/hooks';
import { shell } from './ShellStore';

const OVERFLOW_BUTTON_WIDTH = 40;

function moduleTarget(m: ModuleDefinition): string {
  return shell.modulePaths[m.id] ?? m.homePath;
}

/** How many leading items fit in `available` px; all of them if the whole row fits. */
function fittingCount(widths: number[], available: number): number {
  const total = widths.reduce((a, b) => a + b, 0);
  if (total <= available) return widths.length;
  let used = 0;
  let n = 0;
  while (n < widths.length && used + widths[n] <= available - OVERFLOW_BUTTON_WIDTH) used += widths[n++];
  return n;
}

const OrgSwitcher = observer(function OrgSwitcher() {
  const { data } = useOrganizationsQuery();
  const orgs = data?.organizations ?? shell.organizations.map((o) => ({ ...o, shortZone: '' }));
  if (!shell.activeOrgId || orgs.length === 0) return null;
  return (
    <NativeSelect
      value={shell.activeOrgId}
      onChange={(e) => shell.requestOrgSwitch(e.target.value)}
      input={<InputBase />}
      inputProps={{ 'aria-label': 'Organization', 'data-testid': 'TopNav-orgSwitcher-select' } as object}
      sx={{ color: 'inherit', flexShrink: 1, minWidth: 0, maxWidth: { xs: 150, sm: 260 }, '& svg': { color: 'inherit' } }}
    >
      {orgs.map((o) => (
        <option key={o.id} value={o.id}>
          {o.shortZone ? `${o.name} (${o.shortZone})` : o.name}
        </option>
      ))}
    </NativeSelect>
  );
});

function ProfileMenu() {
  const navigate = useNavigate();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const go = (path: string) => {
    setAnchor(null);
    navigate(path);
  };
  return (
    <>
      <IconButton
        color="inherit"
        aria-label="Account menu"
        aria-haspopup="menu"
        aria-expanded={anchor ? 'true' : undefined}
        data-testid="TopNav-profile-button"
        onClick={(e: MouseEvent<HTMLElement>) => setAnchor(e.currentTarget)}
      >
        <AccountCircle />
      </IconButton>
      <Menu anchorEl={anchor} open={!!anchor} onClose={() => setAnchor(null)}>
        <MenuItem data-testid="TopNav-profile-menuItem" onClick={() => go('/profile')}>
          Profile
        </MenuItem>
        <MenuItem data-testid="TopNav-logout-menuItem" onClick={() => go('/logout')}>
          Sign out
        </MenuItem>
      </Menu>
    </>
  );
}

/** The top bar: brand, module items (the ones that don't fit move to a portal menu), org switcher, profile menu. */
export const TopNav = observer(function TopNav({ active }: { active: ModuleId | null }) {
  const navRef = useRef<HTMLElement>(null);
  const itemRefs = useRef<(HTMLElement | null)[]>([]);
  const widths = useRef<number[]>([]);
  const [visibleCount, setVisibleCount] = useState(MODULES.length);
  const [overflowAnchor, setOverflowAnchor] = useState<HTMLElement | null>(null);

  useLayoutEffect(() => {
    // Every item is rendered on the first pass, so each width is known before anything moves to the menu.
    itemRefs.current.forEach((el, i) => {
      if (el && !widths.current[i]) widths.current[i] = el.offsetWidth + 4;
    });
    const nav = navRef.current;
    if (!nav) return undefined;
    const fit = () => setVisibleCount(fittingCount(widths.current, nav.clientWidth));
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(nav);
    return () => observer.disconnect();
  }, []);

  const hidden = MODULES.slice(visibleCount);
  return (
    <Box
      component="header"
      data-testid="TopNav-container"
      sx={{
        display: 'flex',
        alignItems: 'center',
        gap: 1,
        px: 1.5,
        minHeight: 52,
        flexShrink: 0,
        bgcolor: 'primary.main',
        color: 'primary.contrastText',
      }}
    >
      <Box component="span" sx={{ fontWeight: 700, whiteSpace: 'nowrap', mr: 1 }}>
        Atlas Ops
      </Box>
      <Box
        component="nav"
        aria-label="Modules"
        ref={navRef}
        sx={{ flex: '1 1 0px', minWidth: 0, display: 'flex', gap: 0.5, overflow: 'hidden' }}
      >
        {MODULES.slice(0, visibleCount).map((m, i) => (
          <Button
            key={m.id}
            ref={(el: HTMLElement | null) => {
              itemRefs.current[i] = el;
            }}
            component={RouterLink}
            to={moduleTarget(m)}
            color="inherit"
            aria-current={m.id === active ? 'page' : undefined}
            data-testid={`TopNav-${m.testIdStem}-menuItem`}
            sx={{ flexShrink: 0, whiteSpace: 'nowrap', textTransform: 'none', fontWeight: m.id === active ? 700 : 400 }}
          >
            {m.label}
          </Button>
        ))}
      </Box>
      {hidden.length > 0 && (
        <IconButton
          color="inherit"
          aria-label="More modules"
          aria-haspopup="menu"
          aria-expanded={overflowAnchor ? 'true' : undefined}
          data-testid="TopNav-overflow-button"
          onClick={(e: MouseEvent<HTMLElement>) => setOverflowAnchor(e.currentTarget)}
        >
          <MoreHoriz />
        </IconButton>
      )}
      <Menu
        anchorEl={overflowAnchor}
        open={!!overflowAnchor && hidden.length > 0}
        onClose={() => setOverflowAnchor(null)}
        slotProps={{ list: { 'data-testid': 'TopNav-overflow-menu' } as object }}
      >
        {hidden.map((m) => (
          <MenuItem
            key={m.id}
            component={RouterLink}
            to={moduleTarget(m)}
            selected={m.id === active}
            data-testid={`TopNav-${m.testIdStem}-menuItem`}
            onClick={() => setOverflowAnchor(null)}
          >
            {m.label}
          </MenuItem>
        ))}
      </Menu>
      <OrgSwitcher />
      <ProfileMenu />
    </Box>
  );
});
