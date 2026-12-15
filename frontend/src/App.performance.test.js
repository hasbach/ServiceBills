import React from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { UiPrefsProvider } from './context/UiPrefsContext';
import { AppContent, AppContentWrapper } from './App';
import { AppContextProvider, apiService, useAppContext } from './context/AppContext';
// Routing itself is outside these regressions; CRA Jest cannot resolve the
// installed router's react-router/dom export.
jest.mock('react-router-dom', () => ({
    useLocation: () => ({ pathname: '/', search: '?view=subscriptions' }),
    BrowserRouter: ({ children }) => children,
}));
jest.mock('axios', () => ({ create: () => ({ interceptors: { request: { use: jest.fn() }, response: { use: jest.fn() } } }) }));
// Use the real debounce with a minimal page to isolate unrelated dialogs.
jest.mock('./components/SubscriptionsView.js', () => {
    const { DebouncedSearchInput } = jest.requireActual('./components/SubscriptionsView.js');
    return { __esModule: true, default: props => <>
        <DebouncedSearchInput inputProps={{ 'aria-label': 'Customer search' }} value={props.searchQuery}
            onChange={value => { props.setSearchQuery(value); props.setCurrentPage(1); }} />
        <button onClick={() => props.setCurrentPage(3)}>Page three</button>
    </> };
});
jest.mock('./components/shell/CommandPalette', () => () => null);
jest.mock('./components/customer/CustomerDetailView', () => () => null);
jest.mock('./components/DashboardView.js', () => () => null);
jest.mock('./components/PaymentsView.js', () => () => null);
jest.mock('./components/SettingsView.js', () => () => null);
jest.mock('./components/SubscriptionPlansView.js', () => () => null);
jest.mock('./components/ReceiptsView.js', () => () => null);
jest.mock('./components/LoginView.js', () => () => null);
jest.mock('./components/SetupWizardView.js', () => () => null);
jest.mock('./components/LicenseBanner.js', () => () => null);
jest.mock('./components/RegisterView.js', () => () => null);
jest.mock('./components/VerifyEmailView.js', () => () => null);
jest.mock('./components/ForgotPasswordView.js', () => () => null);
jest.mock('./components/PublicPaymentView.js', () => () => null);
jest.mock('./components/PublicTenantPayView.js', () => () => null);
jest.mock('./components/ResetPasswordView.js', () => () => null);
jest.mock('./components/BillingView.js', () => () => null);
jest.mock('./components/SuperAdminView.js', () => () => null);
jest.mock('./components/LandingView.js', () => () => null);
jest.mock('./components/TermsView.js', () => () => null);
jest.mock('./components/ServiceManagementView.js', () => () => null);
jest.mock('./components/FinanceView.js', () => () => null);
jest.mock('./components/MessagingView.js', () => () => null);
jest.mock('./components/UpstreamProviderManagementView.js', () => () => null);
jest.mock('./components/NetworkDeviceManagementView.js', () => () => null);
jest.mock('./components/NetworkTreeView.js', () => () => null);
jest.mock('./components/OAuthConsentView.js', () => () => null);
jest.mock('./components/CSAgentVoiceTest.js', () => () => null);

let context;
const renders = jest.fn();
function Consumer() {
    context = useAppContext();
    renders(context.apiService);
    return <button onClick={() => context.setSnackbar({ open: true, message: 'Saved', severity: 'success' })}>Toast</button>;
}
beforeEach(() => {
    jest.useFakeTimers();
    localStorage.clear();
    localStorage.setItem('token', 'test');
    localStorage.setItem('user', JSON.stringify({ role: 'cashier', username: 'Cashier' }));
    jest.spyOn(apiService, 'tenantMe').mockResolvedValue({ data: { modules: ['core', 'office'] } });
    jest.spyOn(apiService, 'systemInfo').mockResolvedValue({ data: { deployment_mode: 'saas' } });
    jest.spyOn(apiService, 'fetchSubscriptionPlans').mockResolvedValue([]);
    jest.spyOn(apiService, 'fetchBusinessSettings').mockResolvedValue({ data: { settings: {} } });
    jest.spyOn(apiService, 'fetchCustomers').mockResolvedValue({ customers: [], pages: 4, total: 100, current_page: 1 });
});
afterEach(() => { jest.useRealTimers(); jest.restoreAllMocks(); });
async function mount() {
    await act(async () => {
        render(<UiPrefsProvider>
            <AppContextProvider><AppContentWrapper><Consumer /><AppContent /></AppContentWrapper></AppContextProvider>
        </UiPrefsProvider>);
    });
}
test('toast open and close preserve context consumers and nav nodes', async () => {
    await mount();
    const count = renders.mock.calls.length;
    const value = context;
    const button = screen.getAllByRole('button', { name: 'Subscriptions' })[0];
    fireEvent.click(screen.getByText('Toast'));
    expect(screen.getByText('Saved')).toBeTruthy();
    expect(renders).toHaveBeenCalledTimes(count);
    expect(context).toBe(value);
    expect(screen.getAllByRole('button', { name: 'Subscriptions' })[0]).toBe(button);
    act(() => { jest.advanceTimersByTime(6000); });
    expect(renders).toHaveBeenCalledTimes(count);
    expect(screen.getAllByRole('button', { name: 'Subscriptions' })[0]).toBe(button);
});
test('one fetch at 500 ms after the last key uses the new query and page one', async () => {
    await mount();
    await act(async () => { fireEvent.click(screen.getByText('Page three')); });
    expect(apiService.fetchCustomers.mock.calls.slice(-1)[0][0]).toBe(3);
    apiService.fetchCustomers.mockClear();
    const input = screen.getByRole('textbox', { name: 'Customer search' });
    fireEvent.change(input, { target: { value: 'Al' } });
    act(() => { jest.advanceTimersByTime(300); });
    fireEvent.change(input, { target: { value: 'Alice' } });
    act(() => { jest.advanceTimersByTime(499); });
    expect(apiService.fetchCustomers).not.toHaveBeenCalled();
    await act(async () => { jest.advanceTimersByTime(1); });
    expect(apiService.fetchCustomers).toHaveBeenCalledTimes(1);
    expect(apiService.fetchCustomers).toHaveBeenCalledWith(1, 25, 'Alice', 'expiry_date', '', 'active', false, '');
    await act(async () => { jest.advanceTimersByTime(1000); });
    expect(apiService.fetchCustomers).toHaveBeenCalledTimes(1);
});
