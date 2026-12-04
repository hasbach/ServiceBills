import { Chip, alpha } from '@mui/material';

export default function PlanTag({ name, price }) {
  return (
    <Chip size="small" variant="outlined" label={price == null ? name : `${name} · ${price}`}
      sx={(theme) => ({
        color: 'primary.main',
        borderColor: alpha(theme.palette.primary.main, 0.4),
        bgcolor: alpha(theme.palette.primary.main, 0.06),
      })}
    />
  );
}
