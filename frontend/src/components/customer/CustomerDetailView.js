import { useEffect, useState } from 'react';
import {
    Alert, Box, Button, Card, CardContent, Chip, Grid, Skeleton, Stack,
    Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography,
} from '@mui/material';
import { ArrowBack, Block, CheckCircleOutline, EditOutlined, PaymentsOutlined, Refresh, WhatsApp } from '@mui/icons-material';
import { apiService, useAppContext } from '../../context/AppContext';
import { useNavigation } from '../../context/NavigationContext';
import { customerStatus } from '../../utils/customerStatus';
import BalanceLogTable from '../BalanceLogTable';
import ReceivePaymentDialog from '../ReceivePaymentDialog';
import DaysLeftBadge from '../ui/DaysLeftBadge';
import KpiTile from '../ui/KpiTile';
import Mono from '../ui/Mono';
import PlanTag from '../ui/PlanTag';
import StatusDot from '../ui/StatusDot';
import CustomerNetworkCard from './CustomerNetworkCard';
import DetailRows from './DetailRows';

const money = (amount, currency) => {
    const value = Number(amount).toFixed(2);
    return currency && currency !== 'USD' ? `${value} ${currency}` : `$${value}`;
};
const dateLabel = (date) => date?.slice(0, 10) || '—';
const isOpenBill = (bill) => !bill.paid && !bill.pre_payment && !bill.is_refund;

function billStatus(bill) {
    if (bill.is_refund) return ['Refund', 'error'];
    if (bill.is_gratis) return ['Gratis', 'info'];
    if (bill.paid) return ['Paid', 'success'];
    if (bill.collected) return ['Collected', 'info'];
    return ['Unpaid', 'warning'];
}

function BillsCard({ bills, loading, error }) {
    return (
        <Card>
            <CardContent>
                <Typography variant="h6" component="h2">Bills</Typography>
                {loading && <Skeleton height={48} />}
                {error && <Alert severity="error">Could not load bills.</Alert>}
                {!loading && !error && (bills.length ? (
                    <TableContainer>
                        <Table size="small" aria-label="Bills">
                            <TableHead>
                                <TableRow>
                                    <TableCell>Billing date</TableCell>
                                    <TableCell align="right">Amount</TableCell>
                                    <TableCell>Status</TableCell>
                                    <TableCell>Paid date</TableCell>
                                </TableRow>
                            </TableHead>
                            <TableBody>
                                {bills.map(bill => {
                                    const [label, color] = billStatus(bill);
                                    return (
                                        <TableRow key={bill.id}>
                                            <TableCell>{dateLabel(bill.date)}</TableCell>
                                            <TableCell align="right" sx={{ fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap' }}>
                                                {money(bill.amount, bill.currency)}
                                            </TableCell>
                                            <TableCell><Chip size="small" label={label} color={color} /></TableCell>
                                            <TableCell>{dateLabel(bill.paid_at)}</TableCell>
                                        </TableRow>
                                    );
                                })}
                            </TableBody>
                        </Table>
                    </TableContainer>
                ) : <Typography variant="body2" color="text.secondary">No bills for this customer yet.</Typography>)}
            </CardContent>
        </Card>
    );
}

function CustomerDetails({ customerId, setSnackbar, refetchCustomers }) {
    const { user, hasModule } = useAppContext();
    const { navigate } = useNavigation();
    const userRoles = user?.role ? user.role.split(',').map(r => r.trim().toLowerCase()) : [];
    const canManageSubscriptions = userRoles.includes('admin') || userRoles.includes('finance');
    const isCashierOnly = !canManageSubscriptions && userRoles.includes('cashier');
    const canServeAtDesk = canManageSubscriptions || isCashierOnly;

    const [customer, setCustomer] = useState(null);
    const [customerError, setCustomerError] = useState(null);
    const [bills, setBills] = useState([]);
    const [billsLoading, setBillsLoading] = useState(true);
    const [billsError, setBillsError] = useState(false);
    const [version, setVersion] = useState(0);
    const [busy, setBusy] = useState(false);
    const [receiveOpen, setReceiveOpen] = useState(false);

    useEffect(() => {
        let current = true;
        apiService.fetchCustomer(customerId)
            .then(({ data }) => {
                if (current) {
                    setCustomerError(null);
                    setCustomer(data);
                }
            })
            .catch(error => {
                if (current) setCustomerError(error.response?.status === 404 ? 'missing' : 'failed');
            });
        apiService.fetchPayments(customerId)
            .then(response => {
                if (current) setBills(response.data?.payments || response.payments || []);
            })
            .catch(() => { if (current) setBillsError(true); })
            .finally(() => { if (current) setBillsLoading(false); });
        return () => { current = false; };
    }, [customerId, version]);

    const notify = (message, severity = 'success') => setSnackbar?.({ open: true, message, severity });
    const refresh = () => {
        setBillsLoading(true);
        setBillsError(false);
        setVersion(value => value + 1);
        refetchCustomers?.();
    };
    const runAction = async (action, successMessage, confirmation) => {
        if (confirmation && !window.confirm(confirmation)) return;
        setBusy(true);
        try {
            const { data } = await action(customerId);
            notify(data?.message || successMessage);
            if (confirmation) refresh();
        } catch (error) {
            notify(error.response?.data?.message || error.response?.data?.error || 'Action failed. Please try again.', 'error');
        } finally {
            setBusy(false);
        }
    };
    const back = () => navigate('subscriptions');

    if (customerError) {
        return (
            <Stack spacing={2} alignItems="flex-start">
                <Typography variant="h5" component="h1">
                    {customerError === 'missing' ? 'Customer not found' : 'Could not load customer'}
                </Typography>
                <Typography color="text.secondary">
                    {customerError === 'missing'
                        ? 'This customer may have been removed or may no longer be available to you.'
                        : 'Please try again or return to the subscriptions list.'}
                </Typography>
                <Button startIcon={<ArrowBack />} onClick={back}>Back to Subscriptions</Button>
                {customerError === 'failed' && <Button onClick={refresh}>Try again</Button>}
            </Stack>
        );
    }

    if (!customer) {
        return (
            <Stack spacing={2} role="status" aria-label="Loading customer">
                <Skeleton width={240} height={48} />
                <Box>
                    <Grid container spacing={2}>
                        {['Expires in', 'Plan', 'Balance', 'Last payment'].map(label => (
                            <Grid item xs={6} md={3} key={label}><KpiTile label={label} loading /></Grid>
                        ))}
                    </Grid>
                </Box>
                <Skeleton variant="rounded" height={160} />
            </Stack>
        );
    }

    const plan = customer.subscription_plan;
    const expiry = customer.subscription_expiry_date;
    const balance = Number(customer.balance || 0);
    const lastPaid = bills.reduce((latest, bill) => {
        if (!bill.paid || bill.is_gratis || bill.is_refund) return latest;
        return !latest || (bill.paid_at || bill.date) > (latest.paid_at || latest.date) ? bill : latest;
    }, null);
    const owed = bills.filter(isOpenBill).reduce((sum, bill) => sum + Number(bill.amount), 0);
    const upstream = hasModule('upstream_sync') && customer.upstream_provider_id;
    const network = hasModule('network') && customer.network_device_id;
    const active = customer.is_subscription_active;

    const profileRows = [
        ['Phone', customer.phone],
        ['Address', customer.address],
        ...(customer.reseller_name || customer.reseller_id
            ? [['Reseller', customer.reseller_name || `#${customer.reseller_id}`]] : []),
        ['Upstream provider', customer.upstream_provider_name || customer.upstream_provider_id],
        ['Upstream username', customer.upstream_username, true],
        ['PPPoE username', customer.pppoe_username, true],
        ['ONU MAC', customer.onu_mac_address, true],
        ['CPE MAC', customer.cpe_mac_address, true],
        ['Start date', customer.subscription_start_date],
        ['Notes', customer.notes],
    ];

    return (
        <Stack spacing={2}>
            <Box>
                <Button startIcon={<ArrowBack />} onClick={back}>Subscriptions</Button>
                <Stack direction="row" flexWrap="wrap" useFlexGap spacing={2} alignItems="center" sx={{ mt: 1 }}>
                    <Typography variant="h5" component="h1" fontWeight={700}>{customer.name}</Typography>
                    <StatusDot status={customerStatus(customer)} />
                    {customer.phone && <Mono>{customer.phone}</Mono>}
                </Stack>
            </Box>

            {canServeAtDesk && (
                <Stack direction="row" flexWrap="wrap" useFlexGap spacing={1}>
                    <Button variant="outlined" startIcon={<Refresh />} disabled={busy || receiveOpen}
                        onClick={() => runAction(apiService.renewSubscription, 'Subscription renewed.', `Renew the subscription for ${customer.name}?`)}>
                        Renew
                    </Button>
                    {canManageSubscriptions && (
                        <Button variant="outlined" startIcon={<PaymentsOutlined />} disabled={busy || billsLoading || billsError}
                            onClick={() => setReceiveOpen(true)}>Receive payment</Button>
                    )}
                    {hasModule('whatsapp') && (
                        <Button variant="outlined" startIcon={<WhatsApp />} disabled={busy || receiveOpen}
                            onClick={() => runAction(id => apiService.sendWhatsappReminder(id, 'payment_reminder'), 'WhatsApp reminder sent.')}>
                            WhatsApp reminder
                        </Button>
                    )}
                    <Button variant="outlined" startIcon={active ? <Block /> : <CheckCircleOutline />}
                        color={active ? 'error' : 'primary'} disabled={busy || receiveOpen}
                        onClick={() => active
                            ? runAction(apiService.cancelSubscription, 'Subscription cancelled.', `Cancel the subscription for ${customer.name}?`)
                            : runAction(apiService.activateSubscription, 'Subscription activated.', `Activate the subscription for ${customer.name}?`)}>
                        {active ? 'Cancel subscription' : 'Activate subscription'}
                    </Button>
                    <Button variant="outlined" startIcon={<EditOutlined />} onClick={back}>Edit in list</Button>
                </Stack>
            )}

            <Box>
                <Grid container spacing={2}>
                    <Grid item xs={6} md={3}>
                        <KpiTile label="Expires in" value={expiry ? <DaysLeftBadge expiryDate={expiry} /> : '—'} caption={expiry} />
                    </Grid>
                    <Grid item xs={6} md={3}>
                        <KpiTile label="Plan" value={plan ? <PlanTag name={plan.name} /> : '—'}
                            caption={plan?.price != null ? `${money(plan.price, plan.currency)} / ${plan.billing_cycle || 'cycle'}` : null} />
                    </Grid>
                    {/* Balances are desk-only, same as the Subscriptions list. */}
                    {canServeAtDesk && (
                        <Grid item xs={6} md={3}>
                            <KpiTile label="Balance" tone={balance < 0 ? 'error' : 'success'}
                                value={balance ? (
                                    <Box component="span" sx={{ color: balance < 0 ? 'error.main' : 'success.main' }}>
                                        {money(Math.abs(balance))} {balance < 0 ? 'owed' : 'credit'}
                                    </Box>
                                ) : 'Settled'} />
                        </Grid>
                    )}
                    <Grid item xs={6} md={3}>
                        <KpiTile label="Last payment" loading={billsLoading}
                            value={lastPaid && !billsError ? money(lastPaid.amount, lastPaid.currency) : '—'}
                            caption={lastPaid && !billsError ? dateLabel(lastPaid.paid_at) : null} />
                    </Grid>
                </Grid>
            </Box>

            <Box>
                <Grid container spacing={2}>
                    <Grid item xs={12} md={8}>
                        <Stack spacing={2}>
                            <BillsCard bills={bills} loading={billsLoading} error={billsError} />
                            {canServeAtDesk && (
                                <Card>
                                    <CardContent>
                                        <Typography variant="h6" component="h2">Balance log</Typography>
                                        <BalanceLogTable key={version} increaseIsGood load={() => apiService.getCustomerBalanceLog(customerId)} />
                                    </CardContent>
                                </Card>
                            )}
                        </Stack>
                    </Grid>
                    <Grid item xs={12} md={4}>
                        <Stack spacing={2}>
                            <Card>
                                <CardContent>
                                    <Typography variant="h6" component="h2">Profile</Typography>
                                    <DetailRows rows={profileRows} />
                                </CardContent>
                            </Card>
                            {(upstream || network) ? (
                                <CustomerNetworkCard customer={customer} upstream={Boolean(upstream)} notify={notify}
                                    onSync={({ upstream_last_status, upstream_actual_expiry, upstream_last_synced_at }) => {
                                        setCustomer(previous => ({
                                            ...previous, upstream_last_status, upstream_actual_expiry, upstream_last_synced_at,
                                        }));
                                        notify('Upstream status synced.');
                                    }} />
                            ) : null}
                        </Stack>
                    </Grid>
                </Grid>
            </Box>

            {canManageSubscriptions && (
                <ReceivePaymentDialog open={receiveOpen} onClose={() => setReceiveOpen(false)}
                    customer={customer} owed={owed} onDone={(data) => {
                        setReceiveOpen(false);
                        notify(data?.message || 'Payment received.');
                        refresh();
                    }} />
            )}
        </Stack>
    );
}

export default function CustomerDetailView(props) {
    return <CustomerDetails key={props.customerId} {...props} />;
}
