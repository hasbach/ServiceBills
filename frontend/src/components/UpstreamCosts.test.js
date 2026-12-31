import React from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import UpstreamCosts, { formatCost } from './UpstreamCosts';

const mockApi = {};
const mockSnackbar = jest.fn();
jest.mock('../context/AppContext.js', () => ({
    useAppContext: () => ({ apiService: mockApi, setSnackbar: mockSnackbar }),
}));

const b = (users, cost, real = users, typed = 0, none = 0) => ({
    users, cost, from_upstream: real, from_servicebills: typed, without_cost: none,
});
const provider = (over = {}) => ({
    id: 1, name: 'Smart Networks', can_read: true, reading: false, users_from: 'upstream', read_at: '2026-12-30T02:41:00Z',
    error: null, complete: true, cost_column: 'Reseller Price', cost_column_confirmed: true, not_in_servicebills: 0,
    not_on_upstream: 0, no_expiry: 0, today: b(3, 54), tomorrow: b(2, 43), both_days: b(5, 97), all_active: b(40, 760),
    people: [
        { when: 'today', username: 'ali1', customer_id: 7, name: 'علي حسن', plan: '10M', cost: 18, cost_from: 'upstream' },
        { when: 'tomorrow', username: 'x9', customer_id: null, name: null, plan: null, cost: null, cost_from: null },
    ],
    ...over,
});
const summary = (...providers) => ({
    data: {
        today: '2026-12-30', tomorrow: '2026-12-31', currency: 'USD', missing_rates: [], providers,
        totals: { today: b(4, 60), tomorrow: b(2, 43), both_days: b(6, 103), all_active: b(50, 900) },
    },
});

beforeEach(() => {
    mockSnackbar.mockReset();
    mockApi.fetchUpstreamCosts = jest.fn();
    mockApi.refreshUpstreamCosts = jest.fn().mockResolvedValue({ data: { started: [1] } });
    mockApi.fetchUpstreamPlanLinks = jest.fn();
    mockApi.saveUpstreamPlanLinks = jest.fn();
});

it('shows users and cost for today, tomorrow and both, with the source', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary(provider()));
    render(<UpstreamCosts />);
    const card = within(await screen.findByTestId('upstream-1'));
    expect(card.getByText('Today, Dec 30')).toBeInTheDocument();
    expect(card.getByText('$54.00')).toBeInTheDocument();
    expect(card.getByText('$97.00')).toBeInTheDocument();
    expect(card.getByText('Upstream page')).toBeInTheDocument();
    expect(card.getByText(/Costs from the upstream page\./)).toBeInTheDocument();
    expect(screen.queryByTestId('upstream-total')).toBeNull(); // one upstream needs no total
    fireEvent.click(card.getByText('Show 2 users'));
    expect(card.getByText('علي حسن')).toBeInTheDocument();
    expect(card.getByText(/not in ServiceBills/)).toBeInTheDocument();
});

it('says when figures are typed data, a cost is missing or a read failed', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary(provider({
        users_from: 'servicebills', error: 'auth_failed', people: [],
        today: b(1, 0, 0, 0, 1), all_active: b(10, 140, 2, 6, 2),
    }), provider({ id: 2, name: 'terraNet' })));
    render(<UpstreamCosts />);
    const card = within(await screen.findByTestId('upstream-1'));
    expect(card.getByText('ServiceBills data')).toBeInTheDocument();
    expect(card.getByText('No cost')).toBeInTheDocument(); // never "$0.00"
    expect(card.getByText(/2 from the upstream page, 6 typed in ServiceBills, 2 with no cost, not in the total/)).toBeInTheDocument();
    expect(card.getByText(/couldn't sign in/)).toBeInTheDocument();
    expect(within(screen.getByTestId('upstream-total')).getByText('$103.00')).toBeInTheDocument();
});

it('lists the upstream users that no customer is linked to', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary(provider({
        not_in_servicebills: 2, unlinked: [
            { username: 'x9', plan: '10M', expires: '2027-01-17' }, { username: 'y2', plan: null, expires: '2027-01-30' }],
    })));
    render(<UpstreamCosts />);
    const card = within(await screen.findByTestId('upstream-1'));
    expect(card.getByText(/2 users on the upstream aren't linked/)).toBeInTheDocument();
    expect(card.queryByText('x9')).toBeNull();
    fireEvent.click(card.getByText('Show who'));
    expect(card.getAllByTestId('unlinked-user').map((x) => x.textContent)).toEqual(['x910MJan 17', 'y2Jan 30']);
    fireEvent.click(card.getByText('Hide'));
});

it('says when a page never opened from the server', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary(provider({ error: 'unreachable' })));
    render(<UpstreamCosts />);
    expect(await screen.findByText(/didn't open from the ServiceBills server/)).toBeInTheDocument();
});

it('does not call the figures "Upstream page" when the costs were typed', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary(
        provider({ all_active: b(10, 140, 0, 10) }), provider({ id: 2, all_active: b(10, 140, 4, 6) })));
    render(<UpstreamCosts />);
    expect(await screen.findByText('Upstream page, typed costs')).toBeInTheDocument();
    expect(screen.getByText('Upstream page, some typed costs')).toBeInTheDocument();
});

it('asks to check an unconfirmed cost column', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary(provider({ cost_column_confirmed: false })));
    render(<UpstreamCosts />);
    expect(await screen.findByText(/"Reseller Price" column\. Check it once/)).toBeInTheDocument();
});

it('shows nothing for a business with no upstreams', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary());
    const { container } = render(<UpstreamCosts />);
    await waitFor(() => expect(container).toBeEmptyDOMElement());
});

it('reads the pages on request and polls until the read ends', async () => {
    jest.useFakeTimers();
    try {
        mockApi.fetchUpstreamCosts
            .mockResolvedValueOnce(summary(provider()))
            .mockResolvedValueOnce(summary(provider({ reading: true })))
            .mockResolvedValue(summary(provider({ today: b(1, 18) })));
        render(<UpstreamCosts />);
        await act(async () => {});
        await act(async () => { fireEvent.click(screen.getByText('Read upstream pages now')); });
        expect(mockApi.refreshUpstreamCosts).toHaveBeenCalledWith({});
        expect(screen.getByText('Reading upstream pages').closest('button')).toBeDisabled();
        await act(async () => { jest.advanceTimersByTime(5000); });
        expect(screen.getByText('$18.00')).toBeInTheDocument();
        await act(async () => { jest.advanceTimersByTime(30000); });
        expect(mockApi.fetchUpstreamCosts).toHaveBeenCalledTimes(3);
    } finally {
        jest.useRealTimers();
    }
});

it('offers a retry when the summary fails to load', async () => {
    mockApi.fetchUpstreamCosts.mockRejectedValueOnce(new Error('x')).mockResolvedValue(summary(provider()));
    render(<UpstreamCosts />);
    fireEvent.click(await screen.findByText('Retry'));
    expect(await screen.findByTestId('upstream-1')).toBeInTheDocument();
});

it('links plans from the suggestion and reads again after a column change', async () => {
    mockApi.fetchUpstreamCosts.mockResolvedValue(summary(provider()));
    mockApi.fetchUpstreamPlanLinks.mockResolvedValue({
        data: {
            headers: ['Username', 'Service', 'Reseller Price'], plan_column: null, cost_column: null,
            plan_column_used: 'Service', cost_column_used: 'Reseller Price',
            upstream_plans: [{ name: '10M', users: 12, cost: 18, currency: 'USD' }],
            plans: [{ plan_id: 3, name: 'انترنت ', price: 25, currency: 'USD', typed_cost: null, customers: 14, link: null, link_found: true, on_other_plan: 0, suggestion: { name: '10M', matched: 12, of: 13 } }],
        },
    });
    mockApi.saveUpstreamPlanLinks.mockResolvedValue({ data: { read_again: true } });
    render(<UpstreamCosts />);
    fireEvent.click(await screen.findByText('Link plans'));
    expect(await screen.findByText(/12 of 13 customers found there are on "10M"/)).toBeInTheDocument();
    fireEvent.click(screen.getByText('Use them'));
    await act(async () => { fireEvent.click(screen.getByText('Save')); });
    expect(mockApi.saveUpstreamPlanLinks).toHaveBeenCalledWith(1, {
        links: [{ plan_id: 3, upstream_plan_name: '10M' }], plan_column: null, cost_column: null,
    });
    expect(mockApi.refreshUpstreamCosts).toHaveBeenCalledWith({ provider_id: 1, force: true });
});

it('formats money', () => {
    expect(formatCost(1234.5)).toBe('$1,234.50');
    expect(formatCost(1600000, 'LBP')).toBe('1,600,000 LBP');
});
