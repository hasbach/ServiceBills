import { Box } from '@mui/material';

export default function Mono({ children }) {
  return (
    <Box component="span" sx={{ fontFamily: '"JetBrains Mono","Cascadia Mono",Consolas,monospace', fontSize: '0.85em' }}>
      {children}
    </Box>
  );
}
