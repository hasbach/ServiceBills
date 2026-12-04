import { useEffect, useRef, useState } from 'react';
import { IconButton, Tooltip } from '@mui/material';
import { ContentCopy } from '@mui/icons-material';

export default function CopyButton({ text }) {
  const [copied, setCopied] = useState(false);
  const [tooltipOpen, setTooltipOpen] = useState(false);
  const timer = useRef();
  useEffect(() => () => clearTimeout(timer.current), []);

  const copy = async (event) => {
    event.stopPropagation();
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(String(text));
      setCopied(true);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };

  return (
    <Tooltip title={copied ? 'Copied' : 'Copy'} open={copied || tooltipOpen}
      onOpen={() => setTooltipOpen(true)} onClose={() => setTooltipOpen(false)}>
      <IconButton size="small" aria-label={copied ? 'Copied' : 'Copy'} onClick={copy}>
        <ContentCopy fontSize="inherit" />
      </IconButton>
    </Tooltip>
  );
}
