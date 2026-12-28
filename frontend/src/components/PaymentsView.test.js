import React from 'react';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import PaymentsView from './PaymentsView';

jest.setTimeout(30000);

const mockApi = {
    fetchPayments: jest.fn(), fetchCustomers: jest.fn(), fetchPaymentCollectors: jest.fn(),
    fetchWhatsAppDeeplinkSettings: jest.fn(), getCreditReview: jest.fn(),
    markPaymentAsPaid: jest.fn(), receiveCustomerPayment: jest.fn(),
};
const mockSnackbar = jest.fn();
jest.mock('../context/AppContext.js', () => ({
    useAppContext: () => ({ apiService: mockApi, user: { role: 'admin' },
        setSnackbar: mockSnackbar, hasModule: () => false, modules: [] }),
}));
jest.mock('./CreditReviewDialog', () => () => null);
jest.mock('./useWindowRows', () => ({
    __esModule: true,
    default: (count, _estimateSize, itemKey) => ({ anchorRef: { current: null }, virtualizer: { measureElement: () => {} },
        items: Array.from({ length: count }, (_, index) => ({ index, key: itemKey(index) })), padTop: 0, padBottom: 0 }),
    chunkRows: rows => rows.map(row => [row]),
}));
const first = { id: 1, customer_id: 10, customer_name: 'Alice Route', amount: 20,
    date: '2026-12-01', paid: false, collected: true, collected_amount: 20 };
const second = { ...first, id: 2, customer_id: 11, customer_name: 'Bob Route' };
const totals = { currency: 'USD', unpaid: { count: 2, amount: 40 } };
beforeEach(() => {
    jest.clearAllMocks();
    mockApi.fetchCustomers.mockResolvedValue({ customers: [] });
    mockApi.fetchPaymentCollectors.mockResolvedValue({ data: [] });
    mockApi.fetchWhatsAppDeeplinkSettings.mockResolvedValue({ data: {} });
    mockApi.getCreditReview.mockResolvedValue({ data: { count: 0 } });
    mockApi.fetchPayments.mockResolvedValue({ data: { payments: [first, second], total: 2, totals } });
});
async function openPayment() {
    render(<PaymentsView />);
    await screen.findByText('Alice Route');
    fireEvent.click(screen.getAllByRole('button', { name: 'Confirm Receipt' })[0]);
}
test('paid row disappears on unpaid filter while other rows stay mounted and only totals refresh', async () => {
    await openPayment();
    const bob = screen.getByText('Bob Route');
    let finishTotals;
    mockApi.fetchPayments.mockImplementation(() => new Promise(resolve => { finishTotals = resolve; }));
    mockApi.markPaymentAsPaid.mockResolvedValue({ data: { message: 'Paid', payment: { ...first, paid: true } } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Payment' }));
    await waitFor(() => expect(mockApi.fetchPayments).toHaveBeenLastCalledWith(
        '', 'unpaid', '', '', '', '', '', 'billed_date', 'true', '', '', true));
    expect(screen.getByText('Bob Route')).toBe(bob);
    await waitFor(() => expect(screen.queryByText('Alice Route')).not.toBeInTheDocument());
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument();
    await act(async () => finishTotals({ data: { totals: { ...totals, unpaid: { count: 1, amount: 20 } } } }));
    expect(screen.getByText('Bob Route')).toBe(bob);
});
test('a receipt during an overpayment refresh requests fresh rows and ignores the late list', async () => {
    await openPayment();
    let finishOverpayment;
    const firstDialog = screen.getByRole('dialog');
    mockApi.fetchPayments.mockImplementationOnce(() => new Promise(resolve => { finishOverpayment = resolve; }));
    fireEvent.change(screen.getByLabelText('Amount Received'), { target: { value: '30' } });
    mockApi.receiveCustomerPayment.mockResolvedValue({ data: { message: 'Received' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Payment' }));
    await waitFor(() => expect(mockApi.receiveCustomerPayment).toHaveBeenCalled());
    await waitFor(() => expect(mockApi.fetchPayments).toHaveBeenCalledTimes(2));
    expect(mockApi.fetchPayments.mock.calls[1][11]).toBe(false);
    expect(screen.getByText('Bob Route')).toBeInTheDocument();

    // MUI hides the list from role queries until the dialog finishes exiting.
    await waitFor(() => expect(firstDialog).not.toBeInTheDocument(), { timeout: 5000 });
    const buttons = await screen.findAllByRole('button', { name: 'Confirm Receipt' });
    fireEvent.click(buttons[1]);
    mockApi.markPaymentAsPaid.mockResolvedValue({ data: { message: 'Paid', payment: { ...second, paid: true } } });
    const third = { ...first, id: 3, customer_id: 12, customer_name: 'Carol Route' };
    mockApi.fetchPayments.mockResolvedValueOnce({ data: { payments: [third], total: 1, totals } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Payment' }));
    await waitFor(() => expect(mockApi.fetchPayments).toHaveBeenCalledTimes(3));
    expect(mockApi.fetchPayments.mock.calls[2][11]).toBe(false);
    await screen.findByText('Carol Route');

    await act(async () => finishOverpayment({ data: { payments: [second, third], total: 2, totals } }));
    expect(screen.queryByText('Alice Route')).not.toBeInTheDocument();
    expect(screen.queryByText('Bob Route')).not.toBeInTheDocument();
    expect(screen.getByText('Carol Route')).toBeInTheDocument();
});
test('the hand-sent WhatsApp text after a payment has the customer details filled in', async () => {
    const open = jest.spyOn(window, 'open').mockImplementation(() => null);
    mockApi.fetchWhatsAppDeeplinkSettings.mockResolvedValue({ data: { settings: { enabled: true, mode: 'deeplink',
        deeplink_msg_payment: 'Hi {customer_name}, ${amount} for {plan} ({plan_price}). Call DeltaNet.' } } });
    mockApi.fetchPayments.mockResolvedValue({ data: { payments: [{ ...first, customer_phone: '+961 70 123456',
        message_fields: { customer_name: 'Alice Route', plan: 'Gold', plan_price: '$20.00' } }, second], total: 2, totals } });
    await openPayment();
    mockApi.markPaymentAsPaid.mockResolvedValue({ data: { message: 'Paid', payment: { ...first, paid: true } } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Payment' }));
    await waitFor(() => expect(open).toHaveBeenCalled());
    const url = new URL(open.mock.calls[0][0]);
    expect(url.pathname).toBe('/96170123456');
    expect(url.searchParams.get('text')).toBe('Hi Alice Route, $20.00 for Gold ($20.00). Call DeltaNet.');
    open.mockRestore();
});
