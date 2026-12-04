import { useEffect, useId, useRef, useState } from 'react';
import { Box, Dialog, ListItemButton, ListItemIcon, TextField, Typography } from '@mui/material';
import { apiService } from '../../context/AppContext';
import { customerStatus } from '../../utils/customerStatus';
import StatusDot from '../ui/StatusDot';

export default function CommandPalette({ open, onClose, canSearchCustomers, navItems, onSelectCustomer, onSelectPage }) {
  const [query, setQuery] = useState('');
  const [customerResults, setCustomerResults] = useState(null);
  const [selectedIndex, setSelectedIndex] = useState(0);
  const listId = useId();
  const activeResult = useRef(null);
  const search = query.trim();
  const searchingCustomers = open && canSearchCustomers && search.length >= 2;
  const customers = searchingCustomers && customerResults?.query === search ? customerResults.items : [];
  const pages = navItems.filter(({ label }) => label.toLowerCase().includes(search.toLowerCase()));
  const count = customers.length + pages.length;
  const activeIndex = Math.min(selectedIndex, count - 1);

  useEffect(() => {
    if (!searchingCustomers) return undefined;
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const response = await apiService.fetchCustomers(1, 8, search, 'name', '', 'all');
        if (!cancelled) setCustomerResults({ query: search, items: response.customers || [] });
      } catch {
        if (!cancelled) setCustomerResults({ query: search, items: [] });
      }
    }, 250);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [searchingCustomers, search]);

  useEffect(() => {
    activeResult.current?.scrollIntoView?.({ block: 'nearest' });
  }, [activeIndex, customers.length]);

  const close = () => {
    setQuery('');
    setCustomerResults(null);
    setSelectedIndex(0);
    onClose();
  };

  const selectResult = (index) => {
    if (index < 0 || index >= count) return;
    if (index < customers.length) onSelectCustomer(customers[index].id);
    else onSelectPage(pages[index - customers.length].key);
    close();
  };

  const onKeyDown = (event) => {
    if (event.nativeEvent.isComposing) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (count) setSelectedIndex((activeIndex + (event.key === 'ArrowDown' ? 1 : count - 1)) % count);
    } else if (event.key === 'Enter') {
      event.preventDefault();
      selectResult(activeIndex);
    }
  };

  const resultProps = (index) => ({
    id: `${listId}-${index}`,
    role: 'option',
    tabIndex: -1,
    selected: index === activeIndex,
    'aria-selected': index === activeIndex,
    ref: index === activeIndex ? activeResult : null,
    onMouseDown: (event) => event.preventDefault(),
    onClick: () => selectResult(index),
  });

  return (
    <Dialog open={open} onClose={close} fullWidth maxWidth="sm" aria-label="Search"
      sx={{ '& .MuiDialog-container': { alignItems: 'flex-start' }, '& .MuiDialog-paper': { mt: { xs: 2, sm: 8 } } }}>
      <Box sx={{ p: 2 }}>
        <TextField autoFocus fullWidth size="small" label="Search" value={query}
          onChange={(event) => {
            setQuery(event.target.value);
            if (event.target.value.trim() !== search) setCustomerResults(null);
            setSelectedIndex(0);
          }}
          onKeyDown={onKeyDown}
          inputProps={{
            role: 'combobox', 'aria-autocomplete': 'list', 'aria-expanded': Boolean(count),
            'aria-controls': listId, 'aria-activedescendant': activeIndex < 0 ? undefined : `${listId}-${activeIndex}`,
          }} />
      </Box>
      <Box id={listId} role="listbox" aria-label="Search results" sx={{ px: 1, pb: 1, overflowY: 'auto' }}>
        {customers.length > 0 && (
          <Box role="group" aria-label="Customers">
            <Typography variant="caption" color="text.secondary" sx={{ px: 2 }}>Customers</Typography>
            {customers.map((customer, index) => (
              <ListItemButton key={customer.id} {...resultProps(index)} sx={{ gap: 1 }}>
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography variant="body2" noWrap fontWeight={600}>{customer.name}</Typography>
                  <Typography variant="caption" color="text.secondary">
                    {[customer.phone, customer.subscription_plan?.name].filter(Boolean).join(' · ')}
                  </Typography>
                </Box>
                <Typography component="span" variant="caption"><StatusDot status={customerStatus(customer)} /></Typography>
              </ListItemButton>
            ))}
          </Box>
        )}
        {pages.length > 0 && (
          <Box role="group" aria-label="Pages">
            <Typography variant="caption" color="text.secondary" sx={{ px: 2 }}>Pages</Typography>
            {pages.map((page, index) => (
              <ListItemButton key={page.key} {...resultProps(customers.length + index)}>
                <ListItemIcon sx={{ minWidth: 36 }}>{page.icon}</ListItemIcon>
                <Typography variant="body2">{page.label}</Typography>
              </ListItemButton>
            ))}
          </Box>
        )}
      </Box>
      {!count && (
        <Typography role="status" variant="body2" color="text.secondary" sx={{ px: 2, pb: 2 }}>
          {searchingCustomers && customerResults?.query !== search ? 'Searching…' : 'No results'}
        </Typography>
      )}
    </Dialog>
  );
}
