import { Box } from '@mui/material';

const statuses = {
  active: ['success.main', 'Active'],
  expired: ['error.main', 'Expired'],
  cancelled: ['text.disabled', 'Cancelled'],
  online: ['success.main', 'Online'],
  offline: ['error.main', 'Offline'],
  unknown: ['text.disabled', 'Unknown'],
};

export default function StatusDot({ status, label }) {
  const [color, defaultLabel] = statuses[status] || statuses.unknown;
  return (
    <Box component="span" sx={{ display: 'inline-flex', alignItems: 'center', gap: 0.75, whiteSpace: 'nowrap' }}>
      <Box component="span" aria-hidden="true" sx={{ width: 8, height: 8, borderRadius: '50%', bgcolor: color }} />
      {label ?? defaultLabel}
    </Box>
  );
}
