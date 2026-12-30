import React, { useEffect, useState } from 'react';
import {
    Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, MenuItem, Skeleton, Stack, TextField,
    Typography, useMediaQuery, useTheme,
} from '@mui/material';
import { useAppContext } from '../context/AppContext.js';

const money = (amount, currency) => `${Number(amount).toLocaleString('en-US')} ${currency || ''}`.trim();

// Links each ServiceBills plan to the plan it is sold on at one upstream, and
// lets the owner say which column of the upstream's page is the cost.
const UpstreamPlanLinksDialog = ({ providerId, providerName, onClose, onSaved }) => {
    const { apiService } = useAppContext();
    const theme = useTheme();
    const fullScreen = useMediaQuery(theme.breakpoints.down('sm'));
    const [view, setView] = useState(null);
    const [links, setLinks] = useState({});
    const [columns, setColumns] = useState({ plan_column: '', cost_column: '' });
    const [error, setError] = useState('');
    const [saving, setSaving] = useState(false);

    useEffect(() => {
        let alive = true;
        apiService.fetchUpstreamPlanLinks(providerId).then(({ data }) => {
            if (!alive) return;
            setView(data);
            setLinks(Object.fromEntries(data.plans.map((p) => [p.plan_id, p.link || ''])));
            setColumns({ plan_column: data.plan_column || '', cost_column: data.cost_column || '' });
        }).catch((err) => alive && setError(err?.response?.data?.error || "The plans couldn't be loaded."));
        return () => { alive = false; };
    }, [apiService, providerId]);

    const suggested = view ? view.plans.filter((p) => !links[p.plan_id] && p.suggestion) : [];
    const useSuggestions = () => setLinks((old) => ({
        ...old, ...Object.fromEntries(suggested.map((p) => [p.plan_id, p.suggestion.name])),
    }));

    const save = async () => {
        setSaving(true);
        setError('');
        try {
            const { data } = await apiService.saveUpstreamPlanLinks(providerId, {
                links: view.plans.map((p) => ({ plan_id: p.plan_id, upstream_plan_name: links[p.plan_id] || null })),
                ...(view.headers.length > 0 && {
                    plan_column: columns.plan_column || null, cost_column: columns.cost_column || null,
                }),
            });
            onSaved(data.read_again);
        } catch (err) {
            setError(err?.response?.data?.error || "The links couldn't be saved.");
            setSaving(false);
        }
    };

    const columnPicker = (key, label, used) => (
        <TextField select fullWidth size="small" label={label} value={columns[key]} SelectProps={{ displayEmpty: true }}
            InputLabelProps={{ shrink: true }} inputProps={{ 'aria-label': label }}
            onChange={(e) => setColumns({ ...columns, [key]: e.target.value })}>
            <MenuItem value="">{used ? `Automatic: ${used}` : 'Automatic: not found on the page'}</MenuItem>
            {view.headers.map((h) => <MenuItem key={h} value={h}>{h}</MenuItem>)}
        </TextField>
    );

    return (
        <Dialog open onClose={onClose} fullWidth maxWidth="sm" fullScreen={fullScreen}>
            <DialogTitle>Link plans: <bdi>{providerName}</bdi></DialogTitle>
            <DialogContent dividers>
                {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
                {!view && !error && <Skeleton variant="rounded" height={160} />}
                {view && (
                    <Stack spacing={2.5}>
                        <Typography variant="body2" color="text.secondary">
                            Choose the upstream plan each of your plans is sold on. ServiceBills then uses the upstream's
                            price where it can read one, and the cost you typed where it can't.
                        </Typography>
                        {view.upstream_plans.length === 0 && (
                            <Alert severity="info">
                                No plans have been read from this upstream yet, so the costs you typed in ServiceBills are used.
                            </Alert>
                        )}
                        {suggested.length > 0 && (
                            <Alert severity="info" action={<Button color="inherit" size="small" onClick={useSuggestions}>Use them</Button>}>
                                {suggested.length === 1 ? '1 plan has a suggestion' : `${suggested.length} plans have a suggestion`}, from the
                                plan your customers are on at the upstream.
                            </Alert>
                        )}
                        {view.plans.map((p) => (
                            <Box key={p.plan_id}>
                                <Typography sx={{ fontWeight: 600 }}><bdi>{p.name.trim()}</bdi> · {money(p.price, p.currency)}</Typography>
                                <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                                    {p.customers === 1 ? '1 customer' : `${p.customers} customers`} here ·{' '}
                                    {p.typed_cost ? `typed cost ${money(p.typed_cost, p.currency)}` : 'no typed cost'}
                                </Typography>
                                <TextField select fullWidth size="small" label="Upstream plan" value={links[p.plan_id] || ''}
                                    InputLabelProps={{ shrink: true }} SelectProps={{ displayEmpty: true }}
                                    inputProps={{ 'aria-label': `Upstream plan for ${p.name.trim()} ${money(p.price, p.currency)}` }}
                                    onChange={(e) => setLinks({ ...links, [p.plan_id]: e.target.value })}>
                                    <MenuItem value="">Not linked, use the typed cost</MenuItem>
                                    {links[p.plan_id] && !view.upstream_plans.some((u) => u.name === links[p.plan_id]) && (
                                        <MenuItem value={links[p.plan_id]}>{links[p.plan_id]} (not on the page any more)</MenuItem>
                                    )}
                                    {view.upstream_plans.map((u) => (
                                        <MenuItem key={u.name} value={u.name}>
                                            <bdi>{u.name}</bdi>&nbsp;· {u.cost ? money(u.cost, u.currency) : 'no price on the page'} · {u.users} on it
                                        </MenuItem>
                                    ))}
                                </TextField>
                                {p.suggestion && links[p.plan_id] !== p.suggestion.name && (
                                    <Typography variant="caption" color="text.secondary">
                                        {p.suggestion.matched} of {p.suggestion.of} customers found there are on "{p.suggestion.name}".
                                    </Typography>
                                )}
                                {p.link && !p.link_found && links[p.plan_id] === p.link && (
                                    <Typography variant="caption" color="warning.main" component="div">
                                        This upstream plan wasn't on the last read, so the typed cost is used.
                                    </Typography>
                                )}
                                {p.link && p.on_other_plan > 0 && links[p.plan_id] === p.link && (
                                    <Typography variant="caption" color="warning.main" component="div">
                                        {p.on_other_plan === 1 ? '1 customer is' : `${p.on_other_plan} customers are`} on another plan at the upstream.
                                    </Typography>
                                )}
                            </Box>
                        ))}
                        {view.headers.length > 0 && (
                            <Box>
                                <Typography sx={{ fontWeight: 600 }}>Columns on the upstream's page</Typography>
                                <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
                                    The cost must be what you pay the upstream, not what the customer pays. Compare one user with
                                    the price in the upstream's Renew window, then close that window without renewing.
                                </Typography>
                                <Stack spacing={2}>
                                    {columnPicker('cost_column', 'Cost column', view.cost_column_used)}
                                    {columnPicker('plan_column', 'Plan column', view.plan_column_used)}
                                </Stack>
                            </Box>
                        )}
                    </Stack>
                )}
            </DialogContent>
            <DialogActions>
                <Button onClick={onClose}>Cancel</Button>
                <Button variant="contained" onClick={save} disabled={!view || saving}>Save</Button>
            </DialogActions>
        </Dialog>
    );
};

export default UpstreamPlanLinksDialog;
