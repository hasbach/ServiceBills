import { Box, ButtonBase, Card, Skeleton, Typography } from '@mui/material';
import { alpha } from '@mui/material/styles';

export default function KpiTile({ label, value, caption, icon, tone = 'primary', onClick, loading }) {
  const clickable = Boolean(onClick);
  return (
    <Card component={clickable ? ButtonBase : 'div'} onClick={onClick}
      sx={theme => ({
        display: 'block', width: '100%', textAlign: 'left', p: 2, height: '100%',
        color: 'text.primary',
        ...(clickable && {
          transition: theme.transitions.create(['transform', 'border-color']),
          '&:hover': { transform: 'translateY(-2px)', borderColor: 'primary.main' },
          '&.Mui-focusVisible': { outline: '2px solid', outlineColor: 'primary.main', outlineOffset: 2 },
        }),
      })}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 1 }}>
        <Typography component="span" variant="caption" color="text.secondary"
          sx={{ fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.04em' }}>{label}</Typography>
        {icon && (
          <Box component="span" sx={theme => ({
            width: 36, height: 36, flexShrink: 0, display: 'grid', placeItems: 'center',
            borderRadius: 1, color: theme.palette[tone].main,
            bgcolor: alpha(theme.palette[tone].main, 0.12),
          })}>{icon}</Box>
        )}
      </Box>
      <Typography component="span" variant="h4" sx={{ display: 'block', mt: 0.5, fontVariantNumeric: 'tabular-nums' }}>
        {loading ? <Skeleton component="span" width="45%" /> : value}
      </Typography>
      {(loading || caption != null) && (
        <Typography component="span" variant="body2" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>
          {loading ? <Skeleton component="span" width="70%" /> : caption}
        </Typography>
      )}
    </Card>
  );
}
