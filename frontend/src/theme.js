import { createTheme } from '@mui/material/styles';
import { brand } from './brand/tokens';

const surface = ({ theme }) => ({
  backgroundImage: 'none',
  border: `1px solid ${theme.palette.divider}`,
  borderRadius: brand.radius,
  boxShadow: 'none',
});

export const buildTheme = (mode) => {
  const dark = mode === 'dark';
  return createTheme({
    palette: {
      mode,
      primary: dark
        ? { main: brand.colors.primary.light, dark: '#2DD4BF', light: '#99F6E4', contrastText: '#0B1220' }
        : brand.colors.primary,
      secondary: brand.colors.secondary,
      success: { main: dark ? '#4ADE80' : brand.colors.success },
      error: { main: dark ? '#F87171' : brand.colors.error },
      warning: { main: dark ? '#FBBF24' : brand.colors.warning },
      info: { main: dark ? '#38BDF8' : brand.colors.info },
      background: dark
        ? { default: '#0B1220', paper: '#111A2E' }
        : { default: brand.colors.bg, paper: brand.colors.paper },
      text: dark
        ? { primary: '#E2E8F0', secondary: '#94A3B8' }
        : { primary: brand.colors.textPrimary, secondary: brand.colors.textSecondary },
      ...(dark && { divider: 'rgba(148,163,184,0.16)' }),
    },
    typography: {
      fontFamily: brand.fontFamily,
      fontFamilyMono: '"JetBrains Mono","Cascadia Mono",Consolas,monospace',
      h4: { fontWeight: 700 },
      h5: { fontWeight: 700 },
      h6: { fontWeight: 600 },
      button: { textTransform: 'none', fontWeight: 600 },
    },
    shape: { borderRadius: brand.radius },
    components: {
      MuiButton: {
        defaultProps: { disableElevation: true },
        styleOverrides: { root: { borderRadius: brand.radius } },
      },
      MuiPaper: {
        styleOverrides: {
          root: ({ theme, ownerState }) => ({
            ...surface({ theme }),
            ...(ownerState.square && { borderRadius: 0 }),
          }),
        },
      },
      MuiCard: { styleOverrides: { root: surface } },
      MuiAppBar: { defaultProps: { elevation: 0 } },
      MuiTableCell: {
        styleOverrides: {
          head: ({ theme }) => ({
            textTransform: 'uppercase',
            fontSize: '0.72rem',
            letterSpacing: '0.04em',
            color: theme.palette.text.secondary,
          }),
        },
      },
    },
  });
};

export default buildTheme('light');
