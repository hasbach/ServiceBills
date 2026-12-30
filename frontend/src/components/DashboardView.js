// In src/components/DashboardView.js

import React, { useEffect, useState, useCallback, useMemo, useRef } from 'react';
import {
    Alert,
    Box,
    Button,
    Card,
    CardContent,
    Grid,
    LinearProgress,
    Skeleton,
    Stack,
    TextField,
    ToggleButton,
    ToggleButtonGroup,
    Typography,
} from '@mui/material';
import {
    AccountBalanceOutlined as AccountBalanceOutlinedIcon,
    AccountBalanceWalletOutlined as AccountBalanceWalletOutlinedIcon,
    BadgeOutlined as BadgeOutlinedIcon,
    CheckCircleOutline as CheckCircleOutlineIcon,
    CloudQueue as CloudQueueIcon,
    LocalShippingOutlined as LocalShippingOutlinedIcon,
    PaymentsOutlined as PaymentsOutlinedIcon,
    PeopleOutline as PeopleOutlineIcon,
    PersonOffOutlined as PersonOffOutlinedIcon,
    ReceiptLongOutlined as ReceiptLongOutlinedIcon,
    StorefrontOutlined as StorefrontOutlinedIcon,
    TrendingDown as TrendingDownIcon,
    TrendingUp as TrendingUpIcon,
} from '@mui/icons-material';
import { useAppContext } from '../context/AppContext.js';
import KpiTile from './ui/KpiTile';
import UpstreamCosts from './UpstreamCosts';

const toISODate = (date) => {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    return `${year}-${month}-${day}`;
};

const formatDisplayDate = (iso) => {
    if (!iso || typeof iso !== 'string') return '';
    const parts = iso.split('-').map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) return iso;
    const [year, month, day] = parts;
    return new Date(year, month - 1, day).toLocaleDateString('en-US', {
        month: 'short',
        day: 'numeric',
        year: 'numeric',
    });
};

const formatMoney = (value) => {
    const num = Number(value ?? 0);
    if (!Number.isFinite(num)) return '$0.00';
    const formatted = Math.abs(num).toLocaleString('en-US', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    return num < 0 ? `-$${formatted}` : `$${formatted}`;
};

const formatCount = (value) => {
    const num = Number(value ?? 0);
    if (!Number.isFinite(num)) return '0';
    return num.toLocaleString('en-US');
};

const getPresetRange = (key) => {
    const today = new Date();
    const y = today.getFullYear();
    const m = today.getMonth();

    switch (key) {
        case 'all':
            return [null, null]; // no filter = all-time (the pre-redesign default)
        case 'this_year':
            return [toISODate(new Date(y, 0, 1)), toISODate(today)];
        case 'this_month':
            return [toISODate(new Date(y, m, 1)), toISODate(today)];
        default:
            return [toISODate(new Date(y, m, 1)), toISODate(today)];
    }
};

const PERIOD_OPTIONS = [
    { key: 'all', label: 'All time' },
    { key: 'this_year', label: 'This year' },
    { key: 'this_month', label: 'This month' },
    { key: 'custom', label: 'Custom' },
];

const TabularValue = ({ children }) => (
    <Box component="span" sx={{ fontVariantNumeric: 'tabular-nums' }}>
        {children}
    </Box>
);

const SectionHeading = ({ children, sx }) => (
    <Typography
        variant="overline"
        component="h2"
        sx={{
            display: 'block',
            color: 'text.secondary',
            fontWeight: 700,
            letterSpacing: '0.08em',
            lineHeight: 1.4,
            mb: 1.5,
            ...sx,
        }}
    >
        {children}
    </Typography>
);

const DashboardView = ({ onShowCustomers }) => {
    const { apiService, setSnackbar, hasModule } = useAppContext();
    const [metrics, setMetrics] = useState(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState(null);
    const [activePreset, setActivePreset] = useState('this_month');
    const [customStart, setCustomStart] = useState(() => getPresetRange('this_month')[0]);
    const [customEnd, setCustomEnd] = useState(() => getPresetRange('this_month')[1]);
    const requestIdRef = useRef(0);

    const [startDate, endDate] = useMemo(() => {
        if (activePreset === 'custom') {
            return [customStart || null, customEnd || null];
        }
        return getPresetRange(activePreset);
    }, [activePreset, customStart, customEnd]);

    const rangeSubtitle = useMemo(() => {
        if (startDate && endDate) {
            return `${formatDisplayDate(startDate)} – ${formatDisplayDate(endDate)}`;
        }
        if (startDate) {
            return `From ${formatDisplayDate(startDate)}`;
        }
        if (endDate) {
            return `Through ${formatDisplayDate(endDate)}`;
        }
        return 'All time';
    }, [startDate, endDate]);

    const fetchMetrics = useCallback(async () => {
        const requestId = ++requestIdRef.current;
        setLoading(true);
        setError(null);
        try {
            const response = await apiService.fetchDashboardMetrics(startDate, endDate);
            if (requestId !== requestIdRef.current) return;
            setMetrics(response.data);
        } catch (err) {
            if (requestId !== requestIdRef.current) return;
            console.error(err);
            const message = err?.response?.data?.message
                || err?.response?.data?.error
                || 'Failed to load dashboard metrics.';
            setError(message);
            if (setSnackbar) {
                setSnackbar({
                    open: true,
                    message,
                    severity: 'error',
                });
            }
        } finally {
            if (requestId === requestIdRef.current) {
                setLoading(false);
            }
        }
    }, [apiService, setSnackbar, startDate, endDate]);

    useEffect(() => {
        fetchMetrics();
    }, [fetchMetrics]);

    const handlePresetChange = (_event, nextPreset) => {
        if (!nextPreset) return;
        if (nextPreset === 'custom' && activePreset !== 'custom') {
            const fallback = getPresetRange('this_month');
            setCustomStart(startDate || fallback[0]);
            setCustomEnd(endDate || fallback[1]);
        }
        setActivePreset(nextPreset);
    };

    const hasCustomerNav = typeof onShowCustomers === 'function';
    const totalCustomers = Number(metrics?.totalCustomers ?? 0);
    const activeCustomers = Number(metrics?.activeCustomers ?? 0);
    const inactiveCustomers = Math.max(0, totalCustomers - activeCustomers);
    const totalRevenue = Number(metrics?.totalRevenue ?? 0);
    const totalExpenses = Number(metrics?.totalExpenses ?? 0);
    const netAmount = totalRevenue - totalExpenses;
    const hasUpstreamExpenses = metrics?.upstreamExpenses !== undefined && metrics?.upstreamExpenses !== null;

    const sortedPlans = useMemo(() => {
        const list = Array.isArray(metrics?.subscriptionsBreakdown)
            ? metrics.subscriptionsBreakdown
            : [];
        return [...list].sort((a, b) => (Number(b.count) || 0) - (Number(a.count) || 0));
    }, [metrics]);

    const totalPlanSubscriptions = useMemo(
        () => sortedPlans.reduce((sum, plan) => sum + (Number(plan.count) || 0), 0),
        [sortedPlans]
    );

    return (
        <Box>
            {/* Page header with period selector */}
            <Stack
                direction={{ xs: 'column', md: 'row' }}
                justifyContent="space-between"
                alignItems={{ xs: 'flex-start', md: 'flex-start' }}
                spacing={2}
                sx={{ mb: 3 }}
            >
                <Box>
                    <Typography variant="h4" component="h1" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
                        Dashboard
                    </Typography>
                    <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
                        {rangeSubtitle}
                    </Typography>
                </Box>

                <Stack
                    spacing={1.25}
                    alignItems={{ xs: 'flex-start', md: 'flex-end' }}
                    sx={{ width: { xs: '100%', md: 'auto' } }}
                >
                    <ToggleButtonGroup
                        value={activePreset}
                        exclusive
                        onChange={handlePresetChange}
                        size="small"
                        aria-label="Dashboard period"
                        sx={{
                            flexWrap: 'wrap',
                            gap: 0.75,
                            '& .MuiToggleButtonGroup-grouped': {
                                border: '1px solid',
                                borderColor: 'divider',
                                borderRadius: '999px !important',
                                px: 1.5,
                                py: 0.5,
                                textTransform: 'none',
                                fontWeight: 600,
                                fontSize: '0.8125rem',
                                color: 'text.secondary',
                                bgcolor: 'background.paper',
                                '&:not(:first-of-type)': {
                                    borderLeft: '1px solid',
                                    borderLeftColor: 'divider',
                                    marginLeft: 0,
                                },
                                '&:hover': {
                                    bgcolor: 'action.hover',
                                    color: 'text.primary',
                                },
                                '&.Mui-selected': {
                                    bgcolor: 'primary.main',
                                    color: 'primary.contrastText',
                                    borderColor: 'primary.main',
                                    '&:hover': {
                                        bgcolor: 'primary.dark',
                                    },
                                },
                            },
                        }}
                    >
                        {PERIOD_OPTIONS.map((option) => (
                            <ToggleButton key={option.key} value={option.key}>
                                {option.label}
                            </ToggleButton>
                        ))}
                    </ToggleButtonGroup>

                    {activePreset === 'custom' && (
                        <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.25} sx={{ width: { xs: '100%', sm: 'auto' } }}>
                            <TextField
                                type="date"
                                label="Start"
                                size="small"
                                value={customStart}
                                onChange={(e) => setCustomStart(e.target.value)}
                                InputLabelProps={{ shrink: true }}
                                inputProps={{ max: customEnd || undefined }}
                            />
                            <TextField
                                type="date"
                                label="End"
                                size="small"
                                value={customEnd}
                                onChange={(e) => setCustomEnd(e.target.value)}
                                InputLabelProps={{ shrink: true }}
                                inputProps={{ min: customStart || undefined }}
                            />
                        </Stack>
                    )}
                </Stack>
            </Stack>

            {error && (
                <Alert
                    severity="error"
                    sx={{ mb: 3 }}
                    action={(
                        <Button color="inherit" size="small" onClick={fetchMetrics}>
                            Retry
                        </Button>
                    )}
                >
                    {error}
                </Alert>
            )}

            {/* Customers snapshot */}
            <SectionHeading>Customers</SectionHeading>
            <Grid container spacing={2}>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Total customers"
                        value={<TabularValue>{metrics ? formatCount(totalCustomers) : '—'}</TabularValue>}
                        caption="every customer, any state"
                        icon={<PeopleOutlineIcon fontSize="small" />}
                        tone="primary"
                        onClick={hasCustomerNav ? () => onShowCustomers('all') : undefined}
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Active"
                        value={<TabularValue>{metrics ? formatCount(activeCustomers) : '—'}</TabularValue>}
                        caption={`${formatCount(activeCustomers)} of ${formatCount(totalCustomers)} with an active subscription`}
                        icon={<CheckCircleOutlineIcon fontSize="small" />}
                        tone="success"
                        onClick={hasCustomerNav ? () => onShowCustomers('active') : undefined}
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Inactive"
                        value={<TabularValue>{metrics ? formatCount(inactiveCustomers) : '—'}</TabularValue>}
                        caption="cancelled or not active"
                        icon={<PersonOffOutlinedIcon fontSize="small" />}
                        tone="warning"
                        onClick={hasCustomerNav ? () => onShowCustomers('canceled') : undefined}
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Outstanding balance"
                        value={<TabularValue>{metrics ? formatMoney(Math.abs(Number(metrics.outstandingBalance) || 0)) : '—'}</TabularValue>}
                        caption="owed by customers"
                        icon={<AccountBalanceWalletOutlinedIcon fontSize="small" />}
                        tone="error"
                        loading={loading}
                    />
                </Grid>
            </Grid>

            {hasModule?.('upstream_sync') && (
                <UpstreamCosts heading={<SectionHeading sx={{ mb: 0 }}>Upstream renewals</SectionHeading>} />
            )}

            {/* Period money summary */}
            <SectionHeading sx={{ mt: 4 }}>Revenue &amp; Expenses — Selected Period</SectionHeading>
            <Grid container spacing={2}>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Total revenue"
                        value={<TabularValue>{metrics ? formatMoney(metrics.totalRevenue) : '—'}</TabularValue>}
                        caption="customer + reseller revenue"
                        icon={<TrendingUpIcon fontSize="small" />}
                        tone="success"
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Customer revenue"
                        value={<TabularValue>{metrics ? formatMoney(metrics.customerRevenue) : '—'}</TabularValue>}
                        caption="direct customer payments"
                        icon={<PaymentsOutlinedIcon fontSize="small" />}
                        tone="info"
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Reseller revenue"
                        value={<TabularValue>{metrics ? formatMoney(metrics.resellerRevenue) : '—'}</TabularValue>}
                        caption="reseller collections"
                        icon={<StorefrontOutlinedIcon fontSize="small" />}
                        tone="primary"
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Total expenses"
                        value={<TabularValue>{metrics ? formatMoney(metrics.totalExpenses) : '—'}</TabularValue>}
                        caption="all recorded outflows"
                        icon={<TrendingDownIcon fontSize="small" />}
                        tone="error"
                        loading={loading}
                    />
                </Grid>
            </Grid>

            {/* Second money row: expense breakdown & net */}
            <SectionHeading sx={{ mt: 4 }}>Expense Breakdown &amp; Net</SectionHeading>
            <Grid container spacing={2}>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Manual expenses"
                        value={<TabularValue>{metrics ? formatMoney(metrics.manualExpenses) : '—'}</TabularValue>}
                        caption="operating & general costs"
                        icon={<ReceiptLongOutlinedIcon fontSize="small" />}
                        tone="warning"
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Supplier payments"
                        value={<TabularValue>{metrics ? formatMoney(metrics.supplierExpenses) : '—'}</TabularValue>}
                        caption="paid to suppliers"
                        icon={<LocalShippingOutlinedIcon fontSize="small" />}
                        tone="info"
                        loading={loading}
                    />
                </Grid>
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Payroll"
                        value={<TabularValue>{metrics ? formatMoney(metrics.payrollExpenses) : '—'}</TabularValue>}
                        caption="staff salaries & payouts"
                        icon={<BadgeOutlinedIcon fontSize="small" />}
                        tone="primary"
                        loading={loading}
                    />
                </Grid>
                {hasUpstreamExpenses && (
                    <Grid item xs={12} sm={6} md={3}>
                        <KpiTile
                            label="Upstream expenses"
                            value={<TabularValue>{formatMoney(metrics.upstreamExpenses)}</TabularValue>}
                            caption="upstream top-ups"
                            icon={<CloudQueueIcon fontSize="small" />}
                            tone="info"
                            loading={loading}
                        />
                    </Grid>
                )}
                <Grid item xs={12} sm={6} md={3}>
                    <KpiTile
                        label="Net"
                        value={<TabularValue>{metrics ? formatMoney(netAmount) : '—'}</TabularValue>}
                        caption="revenue minus expenses"
                        icon={<AccountBalanceOutlinedIcon fontSize="small" />}
                        tone={netAmount >= 0 ? 'success' : 'error'}
                        loading={loading}
                    />
                </Grid>
            </Grid>

            {/* Plan breakdown */}
            <SectionHeading sx={{ mt: 4 }}>Active Subscriptions by Plan</SectionHeading>
            <Card
                variant="outlined"
                sx={{
                    borderRadius: 2,
                    borderColor: 'divider',
                    bgcolor: 'background.paper',
                }}
            >
                <CardContent sx={{ p: 2.5, '&:last-child': { pb: 2.5 } }}>
                    {loading ? (
                        <Stack spacing={2}>
                            {[0, 1, 2, 3].map((idx) => (
                                <Box key={idx}>
                                    <Stack direction="row" justifyContent="space-between" sx={{ mb: 0.75 }}>
                                        <Skeleton variant="text" width="35%" height={20} />
                                        <Skeleton variant="text" width={56} height={20} />
                                    </Stack>
                                    <Skeleton variant="rectangular" width="100%" height={6} sx={{ borderRadius: 999 }} />
                                </Box>
                            ))}
                        </Stack>
                    ) : sortedPlans.length === 0 ? (
                        <Typography variant="body2" color="text.secondary">
                            No active subscriptions to break down by plan.
                        </Typography>
                    ) : (
                        <Stack spacing={2}>
                            {sortedPlans.map((plan) => {
                                const count = Number(plan.count) || 0;
                                const share = totalPlanSubscriptions > 0
                                    ? (count / totalPlanSubscriptions) * 100
                                    : 0;
                                return (
                                    <Box key={plan.plan_name}>
                                        <Stack
                                            direction="row"
                                            justifyContent="space-between"
                                            alignItems="baseline"
                                            spacing={2}
                                            sx={{ mb: 0.75 }}
                                        >
                                            <Typography
                                                variant="body2"
                                                sx={{ fontWeight: 600, color: 'text.primary' }}
                                                noWrap
                                            >
                                                {plan.plan_name}
                                            </Typography>
                                            <Typography
                                                variant="body2"
                                                color="text.secondary"
                                                sx={{ fontVariantNumeric: 'tabular-nums', flexShrink: 0 }}
                                            >
                                                <Box component="span" sx={{ fontWeight: 600, color: 'text.primary' }}>
                                                    {formatCount(count)}
                                                </Box>
                                                {` (${Math.round(share)}%)`}
                                            </Typography>
                                        </Stack>
                                        <LinearProgress
                                            variant="determinate"
                                            value={Math.min(100, Math.max(0, share))}
                                            sx={{
                                                height: 6,
                                                borderRadius: 999,
                                                bgcolor: 'action.hover',
                                                '& .MuiLinearProgress-bar': {
                                                    borderRadius: 999,
                                                },
                                            }}
                                        />
                                    </Box>
                                );
                            })}
                        </Stack>
                    )}
                </CardContent>
            </Card>
        </Box>
    );
};

export default DashboardView;
