import { Badge, Box, Drawer, IconButton, List, ListItemButton, ListItemIcon, ListItemText, Tooltip, Typography, alpha } from '@mui/material';
import { ChevronLeft, ChevronRight, Close } from '@mui/icons-material';
import { useUiPrefs } from '../../context/UiPrefsContext';
import { groupBySection } from './navSections';

export function AppNavList({ items, currentView, onNavigate, inboxAttention = 0, collapsed = false }) {
  return (
    <Box component="nav" aria-label="Main navigation" sx={{ overflowY: 'auto', flex: 1, py: 1 }}>
      {groupBySection(items).map(({ section, items: sectionItems }) => (
        <Box key={section.key} sx={{ mb: 1.25 }}>
          {!collapsed && (
            <Typography component="div" variant="caption" color="text.secondary" sx={{
              px: 2, py: 0.5, fontWeight: 700, textTransform: 'uppercase', letterSpacing: '.08em',
            }}>{section.label}</Typography>
          )}
          <List disablePadding sx={{ px: 1 }} aria-label={section.label}>
            {sectionItems.map((item) => {
              const selected = item.key === currentView;
              const count = item.key === 'messaging' ? inboxAttention : 0;
              return (
                <Tooltip key={item.key} title={collapsed ? item.label : ''} placement="right">
                  <ListItemButton component="li" tabIndex={0} role="button"
                    selected={selected} aria-current={selected ? 'page' : undefined}
                    aria-label={count ? `${item.label}, ${count} need attention` : item.label}
                    onClick={() => onNavigate(item.key)}
                    sx={(theme) => ({
                      minHeight: 40, gap: 1, px: collapsed ? 0 : 1.25,
                      justifyContent: collapsed ? 'center' : 'flex-start',
                      borderRadius: 1, borderLeft: '3px solid transparent',
                      borderRight: '3px solid transparent', color: 'text.secondary',
                      '&.Mui-selected, &.Mui-selected:hover': {
                        borderLeftColor: 'primary.main', color: 'primary.main',
                        bgcolor: alpha(theme.palette.primary.main, 0.12),
                      },
                    })}>
                    <ListItemIcon sx={{ minWidth: 0, color: 'inherit' }}>
                      {collapsed ? <Badge color="error" badgeContent={count}>{item.icon}</Badge> : item.icon}
                    </ListItemIcon>
                    {!collapsed && (
                      <>
                        <ListItemText primary={item.label} primaryTypographyProps={{
                          noWrap: true, fontSize: '0.875rem', fontWeight: selected ? 700 : 500,
                        }} />
                        {count > 0 && <Badge color="error" badgeContent={count} sx={{ mx: 1 }} />}
                      </>
                    )}
                  </ListItemButton>
                </Tooltip>
              );
            })}
          </List>
        </Box>
      ))}
    </Box>
  );
}

export function SidebarBrand({ logoSrc, brandName, collapsed = false, onClose }) {
  return (
    <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: collapsed ? 'center' : 'flex-start',
      gap: 1.25, minWidth: 0, minHeight: 64, px: collapsed ? 0 : 2 }}>
      {logoSrc && <Box component="img" src={logoSrc} alt={collapsed ? brandName : ''}
        sx={{ width: 32, height: 32, borderRadius: 1, objectFit: 'contain', flexShrink: 0 }} />}
      {!collapsed && <Typography noWrap fontWeight={750} title={brandName} sx={{ flex: 1 }}>{brandName}</Typography>}
      {onClose && <IconButton edge="end" aria-label="Close navigation" onClick={onClose}><Close /></IconButton>}
    </Box>
  );
}

export default function AppSidebar({ logoSrc, brandName, ...navProps }) {
  const { sidebarCollapsed, setSidebarCollapsed } = useUiPrefs();
  const width = sidebarCollapsed ? 72 : 248;
  const toggleLabel = sidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar';
  return (
    <Drawer variant="permanent" sx={(theme) => ({
      width, flexShrink: 0, transition: theme.transitions.create('width'),
      '& .MuiDrawer-paper': {
        width, overflowX: 'hidden', border: 0, borderRight: '1px solid',
        borderColor: 'divider', transition: theme.transitions.create('width'),
      },
      '@media (prefers-reduced-motion: reduce)': {
        transition: 'none', '& .MuiDrawer-paper': { transition: 'none' },
      },
    })}>
      <SidebarBrand logoSrc={logoSrc} brandName={brandName} collapsed={sidebarCollapsed} />
      <AppNavList {...navProps} collapsed={sidebarCollapsed} />
      <Box sx={{ borderTop: '1px solid', borderColor: 'divider', p: 1, textAlign: sidebarCollapsed ? 'center' : 'right' }}>
        <Tooltip title={toggleLabel} placement="right">
          <IconButton aria-label={toggleLabel} onClick={() => setSidebarCollapsed(!sidebarCollapsed)}>
            {sidebarCollapsed ? <ChevronRight /> : <ChevronLeft />}
          </IconButton>
        </Tooltip>
      </Box>
    </Drawer>
  );
}
