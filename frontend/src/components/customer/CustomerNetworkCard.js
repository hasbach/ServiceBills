import { useEffect, useRef, useState } from 'react';
import { Button, Card, CardContent, Typography } from '@mui/material';
import { Sync } from '@mui/icons-material';
import { apiService } from '../../context/AppContext';
import { mergeNetworkStatus } from '../mergeNetworkStatus';
import DetailRows from './DetailRows';

export default function CustomerNetworkCard({ customer, upstream, onSync, notify }) {
    const [checking, setChecking] = useState(false);
    const [status, setStatus] = useState(null);
    const mounted = useRef(false);

    useEffect(() => {
        mounted.current = true;
        return () => { mounted.current = false; };
    }, []);

    const checkStatus = async () => {
        setChecking(true);
        setStatus(null);
        try {
            if (upstream) {
                const { data } = await apiService.syncCustomerUpstreamStatus(customer.id);
                if (mounted.current) onSync(data);
                return;
            }

            const { data } = await apiService.fetchCustomerNetworkStatus(customer.id);
            if (!data.ok) throw new Error(data.message || 'Network status check failed.');
            for (let attempt = 0; attempt < 15 && mounted.current; attempt++) {
                const [secret, session] = await Promise.all([
                    apiService.fetchNetworkJob(data.jobs.secret),
                    apiService.fetchNetworkJob(data.jobs.session),
                ]);
                const result = mergeNetworkStatus(secret.data, session.data);
                if (!result.pending) {
                    if (mounted.current) setStatus(result);
                    return;
                }
                if (attempt < 14) await new Promise(resolve => setTimeout(resolve, 1000));
            }
            throw new Error('Network status check timed out.');
        } catch (error) {
            if (mounted.current) {
                notify(error.response?.data?.error || error.response?.data?.message || error.message, 'error');
            }
        } finally {
            if (mounted.current) setChecking(false);
        }
    };

    let rows = [];
    if (upstream) {
        rows = [
            ['Status', customer.upstream_last_status],
            ['Actual expiry', customer.upstream_actual_expiry],
            ['Last synced', customer.upstream_last_synced_at],
        ];
    } else if (status) {
        const session = status.active_session == null
            ? 'Unknown'
            : status.active_session ? 'Currently connected' : 'Not connected';
        rows = [
            ['PPPoE secret', status.secret_error || status.secret_status || 'Unknown'],
            ['Session', status.session_error || session],
        ];
    }

    return (
        <Card>
            <CardContent>
                <Typography variant="h6" component="h2">Network</Typography>
                <Button sx={{ mt: 1 }} size="small" variant="outlined" startIcon={<Sync />}
                    disabled={checking} onClick={checkStatus}>
                    {checking ? 'Checking…' : upstream ? 'Sync status' : 'Check status'}
                </Button>
                <DetailRows rows={rows} />
            </CardContent>
        </Card>
    );
}
