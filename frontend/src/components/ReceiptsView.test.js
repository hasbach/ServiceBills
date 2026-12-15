import React from 'react';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { useAppContext } from '../context/AppContext';
import ReceiptsView from './ReceiptsView';

jest.mock('../context/AppContext', () => ({ useAppContext: jest.fn() }));

const apiService = { fetchReceiptLogs: jest.fn(), logReceiptPrint: jest.fn() };
const setSnackbar = jest.fn();

function receipt(id, name = `Customer ${id}`, printCount = 0) {
    return {
        id,
        receipt_number: id,
        customer_name: name,
        billing_date: '2026-11-01',
        print_count: printCount,
        receipt_data: { customer_name: `Printed name ${id}`, payment_date: '2026-11-01' }
    };
}

beforeEach(() => {
    jest.useFakeTimers();
    jest.resetAllMocks();
    useAppContext.mockReturnValue({ apiService, setSnackbar });
    apiService.fetchReceiptLogs.mockResolvedValue({ data: [] });
    jest.spyOn(window, 'scrollTo').mockImplementation(() => {});
    jest.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(52);
});

afterEach(() => {
    jest.restoreAllMocks();
    jest.useRealTimers();
});

test('coalesces rapid typing and ignores a late response for the previous query', async () => {
    let resolveOlder;
    apiService.fetchReceiptLogs.mockImplementationOnce(() => new Promise(resolve => {
        resolveOlder = resolve;
    }));
    apiService.fetchReceiptLogs.mockResolvedValueOnce({ data: [receipt(2, 'Mohamad')] });
    render(<ReceiptsView />);
    expect(apiService.fetchReceiptLogs).toHaveBeenCalledWith('');

    const input = screen.getByLabelText('Search by Customer Name');
    for (let length = 1; length <= 'Mohamad'.length; length++) {
        fireEvent.change(input, { target: { value: 'Mohamad'.slice(0, length) } });
        act(() => jest.advanceTimersByTime(30));
    }
    act(() => jest.advanceTimersByTime(319));
    expect(apiService.fetchReceiptLogs).toHaveBeenCalledTimes(1);
    await act(async () => { jest.advanceTimersByTime(1); });
    expect(apiService.fetchReceiptLogs.mock.calls).toEqual([[''], ['Mohamad']]);
    expect(screen.getByText('Mohamad')).toBeTruthy();

    await act(async () => { resolveOlder({ data: [receipt(1, 'Older result')] }); });
    expect(screen.getByText('Mohamad')).toBeTruthy();
    expect(screen.queryByText('Older result')).toBeNull();
});

test('windows 5,000 rows, selects offscreen matches, and prints their original receipt data', async () => {
    const receipts = Array.from({ length: 5000 }, (_, index) => receipt(index + 1));
    apiService.fetchReceiptLogs.mockResolvedValue({ data: [...receipts, receipt(5001, 'Already printed', 1)] });
    const printWindow = {
        document: { write: jest.fn(), close: jest.fn() },
        focus: jest.fn(), print: jest.fn(), close: jest.fn()
    };
    jest.spyOn(window, 'open').mockReturnValue(printWindow);

    const { container } = render(<ReceiptsView />);
    await act(async () => {});
    expect(screen.getByText('Customer 1')).toBeTruthy();
    expect(container.querySelectorAll('tbody tr[data-index]').length).toBeLessThan(50);
    expect(screen.queryByText('Customer 5000')).toBeNull();

    const selectAll = within(screen.getAllByRole('rowgroup')[0]).getByRole('checkbox');
    fireEvent.click(selectAll);
    expect(screen.getByText('Print Selected (5000)')).toBeTruthy();
    fireEvent.click(screen.getByText('Customer 1'));
    expect(selectAll.getAttribute('data-indeterminate')).toBe('true');
    expect(screen.getByText('Print Selected (4999)')).toBeTruthy();

    const rect = container.querySelector('tbody').getBoundingClientRect();
    jest.spyOn(container.querySelector('tbody'), 'getBoundingClientRect')
        .mockImplementation(() => ({ ...rect, top: rect.top - window.scrollY }));
    const originalScrollY = window.scrollY;
    try {
        window.scrollY = 2000 * 52;
        fireEvent.scroll(window);
        expect(screen.queryByText('Customer 1')).toBeNull();
        const visibleReceipt = screen.getByText('Customer 2001');
        expect(visibleReceipt.closest('tr').getAttribute('aria-checked')).toBe('true');
        expect(container.querySelectorAll('tbody tr[data-index]').length).toBeLessThan(50);

        fireEvent.click(selectAll);
        fireEvent.click(selectAll);
        expect(visibleReceipt.closest('tr').getAttribute('aria-checked')).toBe('false');
        fireEvent.click(visibleReceipt);
        fireEvent.click(screen.getByText('Print Selected (1)'));

        const html = printWindow.document.write.mock.calls.flat().join('');
        expect(html).toContain('Printed name 2001');
        expect(html).not.toContain('Printed name 2002');
        await act(async () => { jest.advanceTimersByTime(500); });
        expect(apiService.logReceiptPrint).toHaveBeenCalledWith({ receipt_ids: [2001] });
        expect(apiService.fetchReceiptLogs).toHaveBeenCalledTimes(2);
    } finally {
        window.scrollY = originalScrollY;
    }
});

test('ignores superseded errors and responses after unmount', async () => {
    let rejectOlder;
    let resolveNewer;
    apiService.fetchReceiptLogs
        .mockImplementationOnce(() => new Promise((resolve, reject) => { rejectOlder = reject; }))
        .mockImplementationOnce(() => new Promise(resolve => { resolveNewer = resolve; }));
    const consoleError = jest.spyOn(console, 'error').mockImplementation(() => {});
    const { unmount } = render(<ReceiptsView />);
    fireEvent.change(screen.getByLabelText('Search by Customer Name'), { target: { value: 'New query' } });
    await act(async () => { jest.advanceTimersByTime(350); });
    await act(async () => { rejectOlder(new Error('Stale failure')); });
    expect(setSnackbar).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();
    unmount();
    await act(async () => { resolveNewer({ data: [receipt(1)] }); });
    expect(consoleError).not.toHaveBeenCalled();
});

test('preserves inclusive date filters, print status, ordering, and selection reset', async () => {
    apiService.fetchReceiptLogs.mockResolvedValue({ data: [
        { ...receipt(1, 'Earlier'), billing_date: '2026-10-31' },
        receipt(2, 'Start boundary'),
        { ...receipt(3, 'End boundary'), billing_date: '2026-11-30' },
        { ...receipt(4, 'Later'), billing_date: '2026-12-01' },
        receipt(5, 'Printed receipt', 1)
    ] });
    const { container } = render(<ReceiptsView />);
    await act(async () => {});
    expect(screen.queryByText('Printed receipt')).toBeNull();
    fireEvent.click(screen.getByText('Start boundary'));
    expect(screen.getByText('Print Selected (1)')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('Start Date'), { target: { value: '2026-11-01' } });
    fireEvent.change(screen.getByLabelText('End Date'), { target: { value: '2026-11-30' } });
    expect(screen.getByText('Print Selected (0)')).toBeDisabled();
    expect(screen.queryByText('Earlier')).toBeNull();
    expect(screen.queryByText('Later')).toBeNull();
    expect(Array.from(container.querySelectorAll('tbody tr[data-index]')).map(row => row.cells[2].textContent))
        .toEqual(['End boundary', 'Start boundary']);
    fireEvent.click(screen.getByText('Show Printed'));
    expect(screen.getByText('Printed receipt')).toBeTruthy();
    fireEvent.click(screen.getByText('Show Unprinted'));
    expect(screen.queryByText('Start boundary')).toBeNull();
    expect(screen.getByText('Printed receipt')).toBeTruthy();
    fireEvent.click(screen.getByText('Clear'));
    expect(container.querySelectorAll('tbody tr[data-index]')).toHaveLength(5);
    expect(apiService.fetchReceiptLogs).toHaveBeenCalledTimes(1);
});
