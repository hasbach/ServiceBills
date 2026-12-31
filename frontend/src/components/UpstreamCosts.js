import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
    Alert, Box, Button, Card, Chip, CircularProgress, Collapse, Link, Skeleton, Stack, Typography,
} from '@mui/material';
import {
    ExpandLess as ExpandLessIcon, ExpandMore as ExpandMoreIcon, Link as LinkIcon, Refresh as RefreshIcon,
} from '@mui/icons-material';
import { useAppContext } from '../context/AppContext.js';
import UpstreamPlanLinksDialog from './UpstreamPlanLinksDialog';

const POLL_MS = 5000;

export const ERROR_TEXT = {
    auth_failed: "couldn't sign in. Check the portal address, username and password.",
    unreachable: "didn't open from the ServiceBills server. If it opens on your computer, ask them if they block the server's address.",
    timeout: 'took too long to answer.',
    scrape_failed: "opened, but the page looks different from what ServiceBills knows.",
    empty_list: 'showed an empty list.',
    provider_changed: 'was changed during the read. Read it again.',
};

export const formatCost = (amount, currency = 'USD') => {
    const value = Number(amount) || 0;
    const digits = currency === 'LBP' ? 0 : 2;
    const text = value.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
    return currency === 'USD' ? `$${text}` : `${text} ${currency}`;
};

const users = (n) => `${n} ${n === 1 ? 'user' : 'users'}`;

const shortDay = (iso) => {
    const [y, m, d] = String(iso).split('-').map(Number);
    return new Date(y, m - 1, d).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
};

const readTime = (iso) => new Date(iso).toLocaleString('en-US', {
    month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
});

const usersSource = (p) => {
    if (p.users_from === 'upstream') return `Users from the upstream page, read ${readTime(p.read_at)}.`;
    if (p.users_from === 'status_sync') return 'Your ServiceBills customers, with expiry dates from the daily upstream check.';
    if (!p.can_read) return "Users from ServiceBills. This upstream's page can't be read.";
    return p.read_at
        ? `Users from ServiceBills, because the upstream page was last read ${readTime(p.read_at)}.`
        : "Users from ServiceBills, because the upstream page hasn't been read yet.";
};

const costSource = ({ from_upstream: real, from_servicebills: typed, without_cost: none }) => {
    if (!real && !typed && !none) return '';
    if (!typed && !none) return 'Costs from the upstream page.';
    if (!real && !none) return 'Costs typed in ServiceBills.';
    const parts = [real && `${real} from the upstream page`, typed && `${typed} typed in ServiceBills`,
        none && `${none} with no cost, not in the total`].filter(Boolean);
    return `Costs: ${parts.join(', ')}.`;
};

const sourceChip = ({ users_from: from, all_active: { from_upstream: real, from_servicebills: typed } }) => {
    if (from !== 'upstream') return 'ServiceBills data';
    if (!typed) return 'Upstream page';
    return real ? 'Upstream page, some typed costs' : 'Upstream page, typed costs';
};

const Figure = ({ label, bucket, currency, strong }) => (
    <Box>
        <Typography variant="caption" color="text.secondary" sx={{ fontWeight: 600 }}>{label}</Typography>
        <Typography sx={{ fontWeight: 700, fontSize: strong ? '1.35rem' : '1.1rem', fontVariantNumeric: 'tabular-nums' }}>
            {bucket.users > 0 && bucket.without_cost === bucket.users ? 'No cost' : formatCost(bucket.cost, currency)}
        </Typography>
        <Typography variant="body2" color="text.secondary">
            {users(bucket.users)}
            {bucket.without_cost > 0 && bucket.without_cost < bucket.users && `, ${bucket.without_cost} with no cost`}
        </Typography>
    </Box>
);

const Figures = ({ data, summary, strong }) => (
    <Box sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr 1fr', md: 'repeat(4, 1fr)' }, gap: 2 }}>
        <Figure label={`Today, ${shortDay(summary.today)}`} bucket={data.today} currency={summary.currency} strong={strong} />
        <Figure label={`Tomorrow, ${shortDay(summary.tomorrow)}`} bucket={data.tomorrow} currency={summary.currency} strong={strong} />
        <Figure label="Today + tomorrow" bucket={data.both_days} currency={summary.currency} strong={strong} />
        <Figure label="All active users" bucket={data.all_active} currency={summary.currency} strong={strong} />
    </Box>
);

const People = ({ people, currency }) => (
    <Box sx={{ mt: 1.5, borderTop: '1px solid', borderColor: 'divider' }}>
        {people.map((x, i) => (
            <Box key={`${x.username}-${i}`} sx={{ display: 'flex', justifyContent: 'space-between', gap: 2, py: 1, borderBottom: '1px solid', borderColor: 'divider' }}>
                <Box sx={{ minWidth: 0 }}>
                    <Typography variant="body2" sx={{ fontWeight: 600 }} dir="auto">{x.name || x.username || 'No username'}</Typography>
                    <Typography variant="caption" color="text.secondary" component="div">
                        {x.when === 'today' ? 'Today' : 'Tomorrow'}{x.plan && <> · <bdi>{x.plan}</bdi></>}
                        {x.customer_id === null && ' · not in ServiceBills'}
                    </Typography>
                </Box>
                <Box sx={{ textAlign: 'right', flexShrink: 0 }}>
                    <Typography variant="body2" sx={{ fontWeight: 600, fontVariantNumeric: 'tabular-nums' }}>
                        {x.cost === null ? 'No cost' : formatCost(x.cost, currency)}
                    </Typography>
                    {x.cost !== null && (
                        <Typography variant="caption" color="text.secondary">
                            {x.cost_from === 'upstream' ? 'upstream price' : 'typed cost'}
                        </Typography>
                    )}
                </Box>
            </Box>
        ))}
    </Box>
);

// Active on the upstream, but on no ServiceBills customer of that upstream.
const Unlinked = ({ list }) => {
    const [open, setOpen] = useState(false);
    if (!list?.length) return null;
    return (
        <>
            <Typography variant="body2" color="warning.main" sx={{ mt: 0.5 }}>
                {users(list.length)} on the upstream {list.length === 1 ? "isn't" : "aren't"} linked to a ServiceBills customer.{' '}
                <Link component="button" type="button" variant="body2" onClick={() => setOpen(!open)} aria-expanded={open}
                    sx={{ verticalAlign: 'baseline' }}>
                    {open ? 'Hide' : 'Show who'}
                </Link>
            </Typography>
            <Collapse in={open} unmountOnExit>
                {list.map((x) => (
                    <Box key={x.username} data-testid="unlinked-user" sx={{ display: 'flex', justifyContent: 'space-between', gap: 2, py: 0.75, borderBottom: '1px solid', borderColor: 'divider' }}>
                        <Box sx={{ minWidth: 0, overflowWrap: 'anywhere' }}>
                            <Typography variant="body2" sx={{ fontWeight: 600 }} dir="auto">{x.username}</Typography>
                            {x.plan && <Typography variant="caption" color="text.secondary" component="div" dir="auto">{x.plan}</Typography>}
                        </Box>
                        <Typography variant="body2" color="text.secondary" sx={{ flexShrink: 0 }}>{shortDay(x.expires)}</Typography>
                    </Box>
                ))}
                <Typography variant="caption" color="text.secondary" component="div" sx={{ mt: 0.5 }}>
                    The date is when it expires there. To link one, put its username and this upstream on the customer in ServiceBills.
                </Typography>
            </Collapse>
        </>
    );
};

const ProviderCard = ({ provider: p, summary, onLink }) => {
    const [open, setOpen] = useState(false);
    const notes = [
        p.error && `The last read failed: ${p.name} ${ERROR_TEXT[p.error] || 'could not be read.'}`,
        p.users_from === 'upstream' && !p.complete && "The page's list couldn't be read to its end, so the rest comes from your ServiceBills customers.",
        p.not_on_upstream > 0 && `${p.not_on_upstream} active ServiceBills ${p.not_on_upstream === 1 ? "customer isn't" : "customers aren't"} on the upstream page.`,
        p.no_expiry > 0 && `${users(p.no_expiry)} with no expiry date ${p.no_expiry === 1 ? 'is' : 'are'} left out.`,
    ].filter(Boolean);
    return (
        <Card variant="outlined" sx={{ p: 2.5 }} data-testid={`upstream-${p.id}`}>
            <Stack direction="row" justifyContent="space-between" alignItems="center" flexWrap="wrap" gap={1} sx={{ mb: 1.5 }}>
                <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
                    <Typography sx={{ fontWeight: 700 }} dir="auto">{p.name}</Typography>
                    <Chip size="small" variant="outlined"
                        color={sourceChip(p) === 'Upstream page' ? 'success' : 'default'} label={sourceChip(p)} />
                    {p.reading && <Chip size="small" icon={<CircularProgress size={12} />} label="Reading" />}
                </Stack>
                <Button size="small" startIcon={<LinkIcon />} onClick={() => onLink(p)}>Link plans</Button>
            </Stack>
            <Figures data={p} summary={summary} />
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
                {usersSource(p)} {costSource(p.all_active)}
            </Typography>
            {p.all_active.from_upstream > 0 && p.cost_column && !p.cost_column_confirmed && (
                <Typography variant="body2" color="warning.main" sx={{ mt: 0.5 }}>
                    Costs are read from the page's "{p.cost_column}" column. Check it once in Link plans.
                </Typography>
            )}
            {notes.map((n) => <Typography key={n} variant="body2" color="warning.main" sx={{ mt: 0.5 }}>{n}</Typography>)}
            <Unlinked list={p.unlinked} />
            {p.people.length > 0 && (
                <>
                    <Button size="small" sx={{ mt: 1, ml: -0.5 }} onClick={() => setOpen(!open)} aria-expanded={open}
                        endIcon={open ? <ExpandLessIcon /> : <ExpandMoreIcon />}>
                        {open ? 'Hide users' : `Show ${users(p.people.length)}`}
                    </Button>
                    <Collapse in={open} unmountOnExit><People people={p.people} currency={summary.currency} /></Collapse>
                </>
            )}
        </Card>
    );
};

// Dashboard section: who expires today and tomorrow on each upstream, and what
// renewing them costs there. The server decides where each figure comes from.
const UpstreamCosts = ({ heading }) => {
    const { apiService, setSnackbar } = useAppContext();
    const [summary, setSummary] = useState(null);
    const [error, setError] = useState('');
    const [starting, setStarting] = useState(false);
    const [linking, setLinking] = useState(null);
    const alive = useRef(true);

    const load = useCallback(async () => {
        try {
            const { data } = await apiService.fetchUpstreamCosts();
            if (!alive.current) return;
            setSummary(data);
            setError('');
        } catch (err) {
            if (alive.current) setError(err?.response?.data?.error || "The upstream summary couldn't be loaded.");
        }
    }, [apiService]);

    useEffect(() => {
        alive.current = true;
        load();
        return () => { alive.current = false; };
    }, [load]);

    const reading = Boolean(summary?.providers.some((p) => p.reading));
    useEffect(() => {
        if (!reading) return undefined;
        const timer = setInterval(load, POLL_MS);
        return () => clearInterval(timer);
    }, [reading, load]);

    const readPages = async (body) => {
        setStarting(true);
        try {
            const { data } = await apiService.refreshUpstreamCosts(body);
            if (!data.started.length) {
                setSnackbar({ open: true, message: 'The upstream pages were read a moment ago.', severity: 'info' });
            }
            await load();
        } catch (err) {
            setSnackbar({ open: true, message: err?.response?.data?.error || "Couldn't start reading the upstream pages.", severity: 'error' });
        } finally {
            if (alive.current) setStarting(false);
        }
    };

    if (summary && summary.providers.length === 0) return null;
    return (
        <Box sx={{ mt: 4 }}>
            <Stack direction="row" justifyContent="space-between" alignItems="flex-start" flexWrap="wrap" gap={1} sx={{ mb: 1.5 }}>
                {heading}
                {summary?.providers.some((p) => p.can_read) && (
                    <Button size="small" variant="outlined" startIcon={reading ? <CircularProgress size={14} /> : <RefreshIcon />}
                        disabled={reading || starting} onClick={() => readPages({})}>
                        {reading ? 'Reading upstream pages' : 'Read upstream pages now'}
                    </Button>
                )}
            </Stack>
            {error && (
                <Alert severity="error" sx={{ mb: 2 }} action={<Button color="inherit" size="small" onClick={load}>Retry</Button>}>{error}</Alert>
            )}
            {!summary && !error && <Skeleton variant="rounded" height={120} />}
            {summary && (
                <Stack spacing={2}>
                    {summary.missing_rates.length > 0 && (
                        <Alert severity="warning">
                            Some costs are in {summary.missing_rates.join(', ')} and there's no exchange rate, so they aren't in the totals.
                        </Alert>
                    )}
                    {summary.providers.length > 1 && (
                        <Card variant="outlined" sx={{ p: 2.5, borderColor: 'primary.main' }} data-testid="upstream-total">
                            <Typography sx={{ fontWeight: 700, mb: 1.5 }}>All upstreams</Typography>
                            <Figures data={summary.totals} summary={summary} strong />
                        </Card>
                    )}
                    {summary.providers.map((p) => (
                        <ProviderCard key={p.id} provider={p} summary={summary} onLink={setLinking} />
                    ))}
                </Stack>
            )}
            {linking && (
                <UpstreamPlanLinksDialog providerId={linking.id} providerName={linking.name}
                    onClose={() => setLinking(null)}
                    onSaved={(readAgain) => {
                        setLinking(null);
                        if (readAgain) readPages({ provider_id: linking.id, force: true });
                        else load();
                    }} />
            )}
        </Box>
    );
};

export default UpstreamCosts;
