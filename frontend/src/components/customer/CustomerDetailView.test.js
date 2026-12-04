import { fireEvent, render, screen } from '@testing-library/react';
import { apiService, useAppContext } from '../../context/AppContext';
import { NavigationContext } from '../../context/NavigationContext';
import CustomerDetailView from './CustomerDetailView';

jest.mock('../../context/AppContext', () => ({
    useAppContext: jest.fn(),
    apiService: {
        fetchCustomer: jest.fn(),
        fetchPayments: jest.fn(),
        getCustomerBalanceLog: jest.fn(),
    },
}));

const customer = { id: 42, name: 'Rami Khoury', is_subscription_active: true, balance: 0 };
const navigate = jest.fn();

beforeEach(() => {
    jest.clearAllMocks();
    useAppContext.mockReturnValue({ user: { role: 'admin' }, hasModule: () => false });
    apiService.fetchCustomer.mockResolvedValue({ data: customer });
    apiService.fetchPayments.mockResolvedValue({ data: { payments: [] } });
    apiService.getCustomerBalanceLog.mockResolvedValue({ data: [] });
});

function renderCustomer() {
    render(
        <NavigationContext.Provider value={{ navigate }}>
            <CustomerDetailView customerId={42} setSnackbar={jest.fn()} />
        </NavigationContext.Provider>
    );
}

test('shows the customer name and status after loading', async () => {
    renderCustomer();
    expect(screen.getByRole('status', { name: 'Loading customer' })).toBeTruthy();
    expect(await screen.findByRole('heading', { name: 'Rami Khoury' })).toBeTruthy();
    expect(screen.getByText('Active')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Renew' })).toBeTruthy();
    expect(apiService.fetchCustomer).toHaveBeenCalledWith(42);
    await screen.findByText('No balance changes logged yet.', { exact: false });
});

test('shows the not-found state and returns to Subscriptions on a 404', async () => {
    apiService.fetchCustomer.mockRejectedValue({ response: { status: 404 } });
    renderCustomer();
    expect(await screen.findByRole('heading', { name: 'Customer not found' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Back to Subscriptions' }));
    expect(navigate).toHaveBeenCalledWith('subscriptions');
});

test('hides Renew and balances from a collector-only user', async () => {
    useAppContext.mockReturnValue({ user: { role: 'collector' }, hasModule: () => false });
    renderCustomer();
    await screen.findByRole('heading', { name: 'Rami Khoury' });
    expect(screen.queryByRole('button', { name: 'Renew' })).toBeNull();
    await screen.findByRole('heading', { name: 'Bills' });
    // Balances are desk-only (admin/finance/cashier), as in the Subscriptions list.
    expect(screen.queryByRole('heading', { name: 'Balance log' })).toBeNull();
    expect(screen.queryByText('Balance')).toBeNull();
    expect(apiService.getCustomerBalanceLog).not.toHaveBeenCalled();
});
