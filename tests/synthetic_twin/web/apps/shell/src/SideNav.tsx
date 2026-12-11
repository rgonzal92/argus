import { Fragment, useEffect, useState } from 'react';
import { observer } from 'mobx-react-lite';
import { Link as RouterLink, useLocation } from 'react-router-dom';
import { Box, IconButton, List, ListItemButton, ListItemText, ListSubheader } from '@mui/material';
import ChevronLeft from '@mui/icons-material/ChevronLeft';
import MenuIcon from '@mui/icons-material/Menu';
import { sideNavFor, type NavItem } from '@atlas/module-manager';
import type { ModuleId } from '@atlas/module-messaging';
import { shell } from './ShellStore';

const NARROW = '(max-width: 767px)';
const RAIL = 48;
const WIDE = 232;

function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => window.matchMedia(NARROW).matches);
  useEffect(() => {
    const mq = window.matchMedia(NARROW);
    const onChange = () => setNarrow(mq.matches);
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);
  return narrow;
}

/** The active module's links. Collapses to a rail below 768 px; opened there, it floats over the content. */
export const SideNav = observer(function SideNav({ moduleId }: { moduleId: ModuleId }) {
  const narrow = useNarrow();
  const [collapsed, setCollapsed] = useState(narrow);
  const { pathname } = useLocation();
  useEffect(() => setCollapsed(narrow), [narrow]);

  const link = (item: NavItem, nested: boolean) => (
    <ListItemButton
      key={item.route}
      component={RouterLink}
      to={item.route!}
      data-testid="SideNav-nav-link"
      data-itemid={item.route}
      selected={pathname === item.route || pathname.startsWith(`${item.route}/`)}
      aria-current={pathname === item.route ? 'page' : undefined}
      onClick={() => narrow && setCollapsed(true)}
      sx={{ pl: nested ? 3 : 2 }}
    >
      <ListItemText primary={item.label} />
    </ListItemButton>
  );

  const floating = narrow && !collapsed;
  return (
    <Box sx={{ width: collapsed || narrow ? RAIL : WIDE, flexShrink: 0, position: 'relative' }}>
      <Box
        component="nav"
        aria-label="Section"
        data-testid="SideNav-container"
        sx={{
          height: '100%',
          overflowY: 'auto',
          overflowX: 'hidden',
          bgcolor: 'background.paper',
          borderRight: 1,
          borderColor: 'divider',
          ...(floating && { position: 'absolute', top: 0, left: 0, zIndex: 3, width: `min(${WIDE + 28}px, 85vw)`, boxShadow: 8 }),
        }}
      >
        <IconButton
          aria-label={collapsed ? 'Expand navigation' : 'Collapse navigation'}
          aria-expanded={!collapsed}
          aria-controls="SideNav-links"
          data-testid="SideNav-toggle-button"
          onClick={() => setCollapsed(!collapsed)}
          sx={{ m: 0.5 }}
        >
          {collapsed ? <MenuIcon /> : <ChevronLeft />}
        </IconButton>
        {!collapsed && (
          <List id="SideNav-links" dense disablePadding>
            {sideNavFor(moduleId, { isAdmin: shell.isAdmin }).map((item) =>
              item.children ? (
                <Fragment key={item.label}>
                  <ListSubheader disableSticky sx={{ lineHeight: '32px', bgcolor: 'transparent' }}>
                    {item.label}
                  </ListSubheader>
                  {item.children.map((child) => link(child, true))}
                </Fragment>
              ) : (
                link(item, false)
              ),
            )}
          </List>
        )}
      </Box>
    </Box>
  );
});
