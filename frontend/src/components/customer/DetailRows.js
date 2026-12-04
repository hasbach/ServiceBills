import { Box, Typography } from '@mui/material';
import Mono from '../ui/Mono';
import CopyButton from '../ui/CopyButton';

export default function DetailRows({ rows }) {
    if (!rows.length) return null;
    return (
        <Box component="dl" sx={{ display: 'grid', gridTemplateColumns: 'auto minmax(0, 1fr)', gap: 1, mb: 0 }}>
            {rows.map(([label, value, copyable]) => (
                <Box key={label} sx={{ display: 'contents' }}>
                    <Typography component="dt" variant="body2" color="text.secondary">{label}</Typography>
                    <Typography component="dd" variant="body2" sx={{ m: 0, overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }}>
                        {copyable && value ? <><Mono>{value}</Mono><CopyButton text={value} /></> : (value || '—')}
                    </Typography>
                </Box>
            ))}
        </Box>
    );
}
