import { useState } from 'react';
import { AppBar, Avatar, Box, Button, IconButton, ListItemIcon, Menu, MenuItem, Toolbar, Typography } from '@mui/material';
import { Check, DarkMode, LightMode, Logout, Menu as MenuIcon, Search, SettingsBrightness } from '@mui/icons-material';
import { useUiPrefs } from '../../context/UiPrefsContext';

const themeOptions = [
  { value: 'light', label: 'Light', Icon: LightMode },
  { value: 'dark', label: 'Dark', Icon: DarkMode },
  { value: 'system', label: 'System', Icon: SettingsBrightness },
];

export default function AppTopBar({ title, icon, onOpenSearch, onMenuClick, isMobile, user, onLogout }) {
  const { themePref, setThemePref } = useUiPrefs();
  const [themeAnchor, setThemeAnchor] = useState(null);
  const [userAnchor, setUserAnchor] = useState(null);
  const { Icon: ThemeIcon } = themeOptions.find(({ value }) => value === themePref);
  return (
    <AppBar position="sticky" color="inherit" sx={{ bgcolor: 'background.paper', border: 0, borderBottom: '1px solid', borderColor: 'divider' }}>
      <Toolbar sx={{ gap: { xs: 0.5, sm: 1 }, minHeight: { xs: 56, sm: 64 } }}>
        {isMobile && <IconButton edge="start" aria-label="Open navigation" onClick={onMenuClick}><MenuIcon /></IconButton>}
        <Box sx={{ display: 'flex', alignItems: 'center', flex: 1, minWidth: 0, gap: 1, color: 'text.primary',
          '& > svg': { color: 'primary.main', fontSize: 20 } }}>
          {icon}
          <Typography component="h1" variant="h6" noWrap sx={{ fontSize: { xs: '1rem', sm: '1.125rem' } }}>
            {title}
          </Typography>
        </Box>
        {isMobile ? (
          <IconButton aria-label="Search" onClick={onOpenSearch}><Search /></IconButton>
        ) : (
          <Button aria-label="Search" onClick={onOpenSearch} startIcon={<Search />} variant="outlined"
            sx={{ color: 'text.secondary', bgcolor: 'background.default', borderColor: 'divider', minWidth: 180,
              justifyContent: 'flex-start' }}>
            Search…
            <Box component="kbd" sx={{ ml: 'auto', px: 0.75, border: '1px solid', borderColor: 'divider', borderRadius: 0.5 }}>
              Ctrl K
            </Box>
          </Button>
        )}
        <IconButton aria-label="Theme" aria-haspopup="menu" aria-expanded={Boolean(themeAnchor)}
          onClick={(event) => setThemeAnchor(event.currentTarget)}>
          <ThemeIcon />
        </IconButton>
        <Menu anchorEl={themeAnchor} open={Boolean(themeAnchor)} onClose={() => setThemeAnchor(null)}>
          {themeOptions.map(({ value, label, Icon }) => (
            <MenuItem key={value} role="menuitemradio" aria-checked={themePref === value} selected={themePref === value}
              onClick={() => { setThemePref(value); setThemeAnchor(null); }}>
              <ListItemIcon><Icon fontSize="small" /></ListItemIcon>
              {label}
              {themePref === value && <Check fontSize="small" sx={{ ml: 2, color: 'primary.main' }} />}
            </MenuItem>
          ))}
        </Menu>
        {user && (
          <>
            <Button aria-label={`Account: ${user.username}, ${user.role}`} aria-haspopup="menu" aria-expanded={Boolean(userAnchor)}
              onClick={(event) => setUserAnchor(event.currentTarget)}
              sx={{ minWidth: 0, gap: 1, px: { xs: 0.5, sm: 1 }, color: 'text.primary' }}>
              <Avatar sx={{ width: 30, height: 30, bgcolor: 'primary.main', color: 'primary.contrastText', fontSize: 14 }}>
                {user.username?.charAt(0).toUpperCase()}
              </Avatar>
              <Box component="span" sx={{ display: { xs: 'none', sm: 'block' }, textAlign: 'left', maxWidth: 140 }}>
                <Typography component="span" variant="body2" noWrap display="block">{user.username}</Typography>
                <Typography component="span" variant="caption" color="text.secondary" noWrap display="block">{user.role}</Typography>
              </Box>
            </Button>
            <Menu anchorEl={userAnchor} open={Boolean(userAnchor)} onClose={() => setUserAnchor(null)}>
              <MenuItem onClick={() => { setUserAnchor(null); onLogout(); }}>
                <ListItemIcon><Logout fontSize="small" /></ListItemIcon>
                Logout
              </MenuItem>
            </Menu>
          </>
        )}
      </Toolbar>
    </AppBar>
  );
}
