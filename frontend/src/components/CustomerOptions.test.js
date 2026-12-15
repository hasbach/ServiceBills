import React from 'react';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import PaymentsView from './PaymentsView';
import ServiceManagementView from './ServiceManagementView';

let mockApiService;
const mockContext = {
    user: { role: 'admin' },
    setSnackbar: jest.fn(),
    hasModule: () => false,
};

jest.mock('../context/AppContext.js', () => ({
    useAppContext: () => ({ ...mockContext, apiService: mockApiService }),
}));

beforeEach(() => {
    jest.spyOn(window, 'scrollTo').mockImplementation(() => {});
});

afterEach(() => {
    jest.restoreAllMocks();
});

test('Payments loads customer options once and can find a customer beyond the old cap', async () => {
    const options = Array.from({ length: 999 }, (_, index) => ({
        id: index + 1, name: `Customer ${index + 1}`, phone: '',
    }));
    options.push({ id: 1000, name: 'Zoe Beyond Cap', phone: '70123456' });
    mockApiService = {
        fetchCustomerOptions: jest.fn().mockResolvedValue(options),
        fetchCustomers: jest.fn(),
        fetchPayments: jest.fn().mockResolvedValue({ data: { payments: [] } }),
        fetchPaymentCollectors: jest.fn().mockResolvedValue({ data: [] }),
        fetchWhatsAppDeeplinkSettings: jest.fn().mockResolvedValue({ data: {} }),
    };

    await act(async () => { render(<PaymentsView />); });
    fireEvent.click(screen.getByRole('button', { name: 'Add New Payment' }));
    const picker = within(screen.getByRole('dialog')).getByRole('combobox', { name: 'Customer' });
    fireEvent.change(picker, { target: { value: 'Zoe Beyond' } });
    expect(screen.getByRole('option', { name: 'Zoe Beyond Cap' })).toBeInTheDocument();
    expect(mockApiService.fetchCustomerOptions).toHaveBeenCalledTimes(1);
    expect(mockApiService.fetchCustomers).not.toHaveBeenCalled();
});

test('Service Management reloads tickets without refetching customer options after a status change', async () => {
    const ticket = { id: 7, title: 'Connection issue', status: 'open', priority: 'normal' };
    mockApiService = {
        fetchCustomerOptions: jest.fn().mockResolvedValue([]),
        fetchCustomers: jest.fn(),
        fetchServiceStatuses: jest.fn().mockResolvedValue({ data: [] }),
        fetchServiceOutages: jest.fn().mockResolvedValue({ data: [] }),
        fetchSupportTickets: jest.fn()
            .mockResolvedValueOnce({ data: [ticket] })
            .mockResolvedValue({ data: [{ ...ticket, status: 'in_progress' }] }),
        updateSupportTicket: jest.fn().mockResolvedValue({}),
    };

    await act(async () => { render(<ServiceManagementView />); });
    await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Mark In Progress' }));
    });

    expect(mockApiService.updateSupportTicket).toHaveBeenCalledWith(7, { status: 'in_progress' });
    expect(mockApiService.fetchSupportTickets).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('button', { name: 'Mark In Progress' })).not.toBeInTheDocument();
    expect(mockApiService.fetchCustomerOptions).toHaveBeenCalledTimes(1);
    expect(mockApiService.fetchCustomers).not.toHaveBeenCalled();
});
