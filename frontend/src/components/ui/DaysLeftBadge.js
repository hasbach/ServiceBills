import { Chip, alpha } from '@mui/material';
import { daysLeft, urgency } from '../../utils/customerStatus';

export default function DaysLeftBadge({ expiryDate }) {
  const days = daysLeft(expiryDate);
  const level = urgency(days);
  if (level === 'none') return null;
  return (
    <Chip size="small" label={level === 'expired' ? 'Expired' : `${days}d`}
      sx={({ palette }) => {
        const colors = {
          expired: palette.error.main,
          critical: palette.mode === 'dark' ? '#FB923C' : '#C2410C',
          warning: palette.mode === 'dark' ? palette.warning.main : palette.warning.dark,
          ok: palette.text.secondary,
        };
        const color = colors[level];
        return { color, bgcolor: alpha(color, 0.12), fontVariantNumeric: 'tabular-nums' };
      }}
    />
  );
}
