import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import ReportsView from './ReportsView';
import { apiService } from '../context/AppContext.js';

// ReportsView creates a client on import. Keep Axios's ESM entry out of CRA Jest.
jest.mock('axios', () => ({
    create: jest.fn(() => ({
        interceptors: {
            request: { use: jest.fn() },
            response: { use: jest.fn() },
        },
        get: jest.fn(),
        post: jest.fn(),
    })),
}));

jest.mock('../context/AppContext.js', () => ({
    apiService: Object.fromEntries([
        'fetchMonthlyRevenue', 'fetchTotalSales', 'fetchUnpaidPayments',
        'fetchCustomerNumbers', 'fetchExpensesTotal', 'fetchActiveSubscriptionsByPlan',
    ].map(name => [name, jest.fn()])),
}));

// Capture chart inputs without depending on JSDOM layout or SVG measurements.
jest.mock('recharts', () => {
    const React = require('react');
    const Wrapper = ({ children }) => <div>{children}</div>;
    return {
        ResponsiveContainer: Wrapper, PieChart: Wrapper,
        BarChart: ({ data, children }) => <div data-testid="bar-data" data-values={JSON.stringify(data)}>{children}</div>,
        Bar: ({ name }) => <span>{name}</span>,
        Pie: ({ data, children }) => <div data-testid="pie-data" data-values={JSON.stringify(data)}>{children}</div>,
        Tooltip: ({ formatter }) => formatter ? <span>{formatter(2, 'Basic').reverse().join(': ')}</span> : null,
        Cell: () => null, Legend: () => null, CartesianGrid: () => null,
        XAxis: () => null, YAxis: () => null,
    };
});

beforeEach(() => {
    jest.clearAllMocks();
    Object.values(apiService).forEach(fetch => fetch.mockResolvedValue({ data: [] }));
});

test('preserves all five report series, response order and values, and pie percentages', async () => {
    const series = [{ month: '2026-02', value: 12.345 }, { month: '2026-01', value: -4 }];
    const methods = Object.keys(apiService).filter(name => name !== 'fetchActiveSubscriptionsByPlan');
    methods.forEach((name, index) => apiService[name].mockResolvedValue({ data: series.map(item => ({ ...item, value: item.value + index })) }));
    apiService.fetchActiveSubscriptionsByPlan.mockResolvedValue({ data: [
        { plan_name: 'Basic', active_count: 2 }, { plan_name: 'Premium', active_count: 1 },
    ] });
    render(<ReportsView />);
    await screen.findByTestId('pie-data');
    const bars = screen.getAllByTestId('bar-data');
    expect(bars).toHaveLength(5);
    bars.forEach((chart, index) => {
        expect(JSON.parse(chart.dataset.values)).toEqual(series.map(item => ({ ...item, value: item.value + index })));
    });
    ['Net Revenue', 'Total Sales', 'Unpaid Payments', 'Customers', 'Expenses'].forEach(label => expect(screen.getByText(label)).toBeTruthy());
    expect(JSON.parse(screen.getByTestId('pie-data').dataset.values).map(({ name, value }) => ({ name, value }))).toEqual([
        { name: 'Basic', value: 2 }, { name: 'Premium', value: 1 },
    ]);
    expect(screen.getByText('Basic: 2 (66.7%)')).toBeTruthy();
    Object.values(apiService).forEach(fetch => expect(fetch).toHaveBeenCalledTimes(1));
});

test('keeps the empty subscription message', async () => {
    render(<ReportsView />);
    await waitFor(() => expect(apiService.fetchActiveSubscriptionsByPlan).toHaveBeenCalledTimes(1));
    expect(screen.getByText('No active subscriptions found')).toBeTruthy();
    expect(screen.queryByTestId('pie-data')).toBeNull();
});
