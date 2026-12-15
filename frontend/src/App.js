import React, { lazy, Suspense, useState, useEffect, useCallback, useMemo, useRef } from 'react';
import {
    Typography, Box, CircularProgress, Snackbar, Alert, Drawer, ListItemButton,
    ListItemIcon, ListItemText, useTheme, useMediaQuery,
    ThemeProvider, CssBaseline, Fab, Zoom, useScrollTrigger
} from '@mui/material';
import { BrowserRouter, useLocation } from 'react-router-dom';
import { buildTheme } from './theme';
import { UiPrefsProvider, useUiPrefs } from './context/UiPrefsContext';
import { NavigationContext } from './context/NavigationContext';
import AppSidebar, { AppNavList, SidebarBrand } from './components/shell/AppSidebar';
import AppTopBar from './components/shell/AppTopBar';
import CommandPalette from './components/shell/CommandPalette';
import CustomerDetailView from './components/customer/CustomerDetailView';
import {
    Dashboard as DashboardIcon,
    People as PeopleIcon,
    Payment as PaymentIcon,
    Receipt as ReceiptIcon,
    AccountBalance as ExpenseIcon,
    BarChart as ReportIcon,
    Build as ServiceIcon,
    TrendingUp as EnhancedReportIcon,
    Subscriptions as PlansIcon,
    Settings as SettingsIcon,
    Logout as LogoutIcon,
    Campaign as MessageIcon,
    KeyboardArrowUp as KeyboardArrowUpIcon,
    CloudQueue as UpstreamProviderIcon,
    NetworkCheck as NetworkDeviceIcon,
    AccountTree as NetworkTreeIcon,
    Map as NetworkMapIcon,
    SmartToy as SmartToyIcon,
} from '@mui/icons-material';
import { filterNavItems } from './utils/navFilter.js';
import { AppContextProvider, useAppContext, apiService } from './context/AppContext.js';
import DashboardView from './components/DashboardView.js';
import SubscriptionsView from './components/SubscriptionsView.js';
import PaymentsView from './components/PaymentsView.js';
import SubscriptionPlansView from './components/SubscriptionPlansView.js';
import ReceiptsView from './components/ReceiptsView.js';
import LoginView from './components/LoginView.js';
import SetupWizardView from './components/SetupWizardView.js';
import LicenseBanner from './components/LicenseBanner.js';
import RegisterView from './components/RegisterView.js';
import VerifyEmailView from './components/VerifyEmailView.js';
import ForgotPasswordView from './components/ForgotPasswordView.js';
import PublicPaymentView from './components/PublicPaymentView.js';
import PublicTenantPayView from './components/PublicTenantPayView.js';
import ResetPasswordView from './components/ResetPasswordView.js';
import BillingView from './components/BillingView.js';
import LandingView from './components/LandingView.js';
import TermsView from './components/TermsView.js';
import ServiceManagementView from './components/ServiceManagementView.js';
import UpstreamProviderManagementView from './components/UpstreamProviderManagementView.js';
import NetworkDeviceManagementView from './components/NetworkDeviceManagementView.js';
import OAuthConsentView from './components/OAuthConsentView.js';
import ErrorBoundary from './components/ErrorBoundary.js';

// CRA's homepage "./" resolves chunks relative to the URL. Keep SPA paths
// at the root or a single segment without a trailing slash.
const ReportsView = lazy(() => import('./components/ReportsView.js'));
const EnhancedReportsView = lazy(() => import('./components/EnhancedReportsView.js'));
const NetworkMapPage = lazy(() => import('./components/NetworkMapPage.js'));
const NetworkTreeView = lazy(() => import('./components/NetworkTreeView.js'));
const FinanceView = lazy(() => import('./components/FinanceView.js'));
const MessagingView = lazy(() => import('./components/MessagingView.js'));
const SettingsView = lazy(() => import('./components/SettingsView.js'));
const CSAgentVoiceTest = lazy(() => import('./components/CSAgentVoiceTest.js'));
const SuperAdminView = lazy(() => import('./components/SuperAdminView.js'));

// ── Navigation config ────────────────────────────────────────────────────────
const NAV_ITEMS = [
    { key: 'dashboard',          label: 'Dashboard',          icon: <DashboardIcon />,      group: 'main', section: 'overview',      allowedRoles: ['admin', 'finance'] },
    // 'employee'/'collector' get a read-only view here (status only, no
    // balance/actions) -- enforced inside SubscriptionsView.js, not by this
    // nav entry. A combined role like "employee,collector" stays read-only
    // too, since that check only grants the full view for admin/finance.
    { key: 'subscriptions',      label: 'Subscriptions',      icon: <PeopleIcon />,          group: 'main', section: 'customers',      allowedRoles: ['admin', 'finance', 'cashier', 'employee', 'collector'] },
    { key: 'finance',            label: 'Finance',            icon: <ExpenseIcon />,         group: 'main', section: 'accounting',      allowedRoles: ['admin', 'finance'] },
    // Concept A/B (see docs/superpowers/specs/2026-08-12-network-enforcement-design.md):
    // only one of these is ever relevant, gated by BusinessSettings.network_mode, not roles.
    { key: 'upstream-providers',  label: 'Upstream Providers',  icon: <UpstreamProviderIcon />, group: 'main', section: 'network',    allowedRoles: ['admin', 'finance'], module: 'upstream_sync', visibleWhen: (bs) => bs?.network_mode === 'upstream_bridge' },
    { key: 'network-devices',    label: 'Network Devices',    icon: <NetworkDeviceIcon />,    group: 'main', section: 'network',    allowedRoles: ['admin', 'finance'], module: 'network' },
    // 'employee'/'collector' get the tree read-only: they need to see which
    // ONU a customer sits behind and whether it's down. The write action on
    // the page (Match Labels) is hidden from them in NetworkTreeView.js and
    // refused by admin_or_finance_required() on the endpoints behind it.
    { key: 'network-tree',       label: 'Network Tree',       icon: <NetworkTreeIcon />,      group: 'main', section: 'network',    allowedRoles: ['admin', 'finance', 'cashier', 'employee', 'collector'], module: 'network' },
    // Same roles as network-tree above: the map's read endpoints are also
    // network_view_required() (admin/finance/employee/collector), and writes
    // are admin_or_finance_required() -- enforced inside NetworkMapView.js
    // (canEdit) and the backend itself, not by this nav entry.
    { key: 'network-map',        label: 'Network Map',        icon: <NetworkMapIcon />,       group: 'main', section: 'network',    allowedRoles: ['admin', 'finance', 'cashier', 'employee', 'collector'], module: 'network' },
    { key: 'payments',           label: 'Payments',           icon: <PaymentIcon />,         group: 'main', section: 'accounting',      allowedRoles: ['admin', 'finance', 'cashier', 'collector'] },
    { key: 'receipts',           label: 'Receipts',           icon: <ReceiptIcon />,         group: 'main', section: 'accounting',      allowedRoles: ['admin', 'finance'] },
    { key: 'reports',            label: 'Reports',            icon: <ReportIcon />,          group: 'analytics', section: 'overview', allowedRoles: ['admin'] },
    { key: 'enhanced-reports',   label: 'Enhanced Reports',   icon: <EnhancedReportIcon />,  group: 'analytics', section: 'overview', allowedRoles: ['admin'] },
    { key: 'service',            label: 'Service Management', icon: <ServiceIcon />,         group: 'manage', section: 'customers',    allowedRoles: ['admin', 'employee', 'technician'] },
    { key: 'subscription-plans', label: 'Subscription Plans', icon: <PlansIcon />,           group: 'manage', section: 'customers',    allowedRoles: ['admin', 'finance'] },
    { key: 'messaging',          label: 'Messaging',          icon: <MessageIcon />,         group: 'manage', section: 'messaging',    allowedRoles: ['admin'], module: 'whatsapp' },
    { key: 'settings',           label: 'Settings',           icon: <SettingsIcon />,        group: 'manage', section: 'system',    allowedRoles: ['admin'] },
    { key: 'cs-agent-voice',     label: 'AI Voice Agent',     icon: <SmartToyIcon />,        group: 'manage', section: 'messaging',    allowedRoles: ['admin'], module: 'ai_cs' },
    { key: 'billing',            label: 'Billing & Plan',     icon: <PaymentIcon />,         group: 'manage', section: 'system',    allowedRoles: ['admin'], saasOnly: true },
];

// The app-wide default logo (frontend/public/serviceBillsLogo.png) is a static
// frontend asset, not something the API serves — resolve it relative to this
// origin even in dev, unlike tenant-uploaded logos which live behind the API.
const DEFAULT_LOGO_PATH = '/serviceBillsLogo.png';
const resolveLogoUrl = (logoUrl) => {
    if (!logoUrl) return null;
    if (logoUrl.startsWith('http') || logoUrl === DEFAULT_LOGO_PATH) return logoUrl;
    const apiBase = process.env.REACT_APP_API_URL ?? (process.env.NODE_ENV === 'production' ? '' : 'http://localhost:5000');
    return `${apiBase}${logoUrl}`;
};

// Legacy top-level views that now live as tabs inside Finance.
const LEGACY_FINANCE_VIEWS = ['resellers', 'suppliers', 'employees', 'expenses'];
// Maps a raw view key (+ optional ?tab= value) to { view, tab }.
export const resolveView = (rawView, rawTab) => {
    if (LEGACY_FINANCE_VIEWS.includes(rawView)) return { view: 'finance', tab: rawView };
    if (rawView === 'cash-flow') return { view: 'finance', tab: 'cash-flow' };
    return { view: rawView, tab: rawTab || null };
};

// ── Drawer width ─────────────────────────────────────────────────────────────
const DRAWER_WIDTH = 280;

// ── MainApp ──────────────────────────────────────────────────────────────────
const MainApp = ({
    customers, pagination, subscriptionPlans, businessSettings,
    refetchCustomers, refetchSubscriptionPlans, setSnackbar, setBusinessSettings,
    currentPage, setCurrentPage, itemsPerPage, setItemsPerPage,
    searchQuery, setSearchQuery, customerSortBy, setCustomerSortBy,
    customerResellerId, setCustomerResellerId,
    customerStatus, setCustomerStatus,
    customerExpiryDay, setCustomerExpiryDay
}) => {
    const { user, logout, modules, hasModule, isOnprem, systemInfo } = useAppContext();
    const [settingsTab, setSettingsTab] = useState(() => new URLSearchParams(window.location.search).get('tab'));
    const theme = useTheme();
    const isMobile = useMediaQuery(theme.breakpoints.down('md'));
    const userRoles = (user?.role || '').split(',').map(r => r.trim());
    const hasRole = (role) => userRoles.includes(role);

    // Floating "back to top" button (mobile only) -- the AppBar/hamburger is
    // sticky, but on long pages scrolling back up to it can still take a
    // while, so surface a shortcut once the user has scrolled past a screen.
    const scrollTrigger = useScrollTrigger({ target: window, disableHysteresis: true, threshold: 300 });
    const scrollToTop = () => window.scrollTo({ top: 0, behavior: 'smooth' });

    const defaultView = hasRole('admin') || hasRole('finance') ? 'dashboard'
        : hasRole('employee') || hasRole('technician') ? 'service'
        : hasRole('cashier') ? 'subscriptions'
        : hasRole('collector') ? 'payments' : 'dashboard';
    const getLocationView = (location) => {
        const params = new URLSearchParams(location.search);
        return params.get('view') || (location.pathname.startsWith('/billing') ? 'billing' : defaultView);
    };
    const [currentView, setCurrentViewRaw] = useState(() => resolveView(getLocationView(window.location)).view);
    const [financeTab, setFinanceTab] = useState(() => {
        const params = new URLSearchParams(window.location.search);
        return resolveView(getLocationView(window.location), params.get('tab')).tab;
    });
    // Accepts legacy keys (resellers|suppliers|employees|expenses|cash-flow) too.
    const setCurrentView = useCallback((key, tab) => {
        const route = resolveView(key, tab);
        if (route.view === 'finance') setFinanceTab(route.tab);
        if (route.view === 'settings') setSettingsTab(route.tab);
        setCurrentViewRaw(route.view);
    }, []);
    const [drawerOpen, setDrawerOpen] = useState(false);
    const [searchOpen, setSearchOpen] = useState(false);
    const [customerId, setCustomerId] = useState(() => new URLSearchParams(window.location.search).get('id'));
    const [inboxOpenId, setInboxOpenId] = useState(() => {
        const value = new URLSearchParams(window.location.search).get('inbox');
        return value ? Number(value) : null;
    });
    const [inboxAttention, setInboxAttention] = useState(0);

    useEffect(() => {
        if (!hasRole('admin') || !hasModule('whatsapp')) return undefined;
        let cancelled = false;
        const poll = () => {
            if (document.hidden) return;
            return apiService.fetchInboxSummary()
                .then(r => { if (!cancelled) setInboxAttention(r.data.needs_attention || 0); })
                .catch(() => {});
        };
        poll();
        const i = setInterval(poll, 20000);
        document.addEventListener('visibilitychange', poll);
        return () => {
            cancelled = true; clearInterval(i);
            document.removeEventListener('visibilitychange', poll);
        };
    }, [modules]); // eslint-disable-line react-hooks/exhaustive-deps

    const restoreRoute = useCallback((location) => {
        const params = new URLSearchParams(location.search);
        const view = params.get('view') || (location.pathname.startsWith('/billing') ? 'billing' : defaultView);
        setCurrentView(view, params.get('tab'));
        setCustomerId(params.get('id'));
        setInboxOpenId(params.get('inbox') ? Number(params.get('inbox')) : null);
    }, [defaultView, setCurrentView]);

    useEffect(() => {
        const onPopState = () => restoreRoute(window.location);
        window.addEventListener('popstate', onPopState);
        return () => window.removeEventListener('popstate', onPopState);
    }, [restoreRoute]);

    useEffect(() => {
        if (!('serviceWorker' in navigator)) return undefined;
        const onMessage = (event) => {
            if (event.data?.type !== 'open-url') return;
            const url = new URL(event.data.url, window.location.origin);
            if (event.data.conversationId) url.searchParams.set('inbox', event.data.conversationId);
            restoreRoute(url);
            window.history.replaceState(null, '', url.pathname + url.search);
        };
        navigator.serviceWorker.addEventListener('message', onMessage);
        return () => navigator.serviceWorker.removeEventListener('message', onMessage);
    }, [restoreRoute]);

    useEffect(() => {
        const onKeyDown = (event) => {
            if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
                event.preventDefault();
                setSearchOpen(true);
            }
        };
        window.addEventListener('keydown', onKeyDown);
        return () => window.removeEventListener('keydown', onKeyDown);
    }, []);

    const navigate = useCallback((view, params = {}) => {
        setCurrentView(view, params.tab);
        setCustomerId(params.id == null ? null : String(params.id));
        setInboxOpenId(params.inbox ? Number(params.inbox) : null);
        setDrawerOpen(false);
        window.history.pushState(null, '', '?' + new URLSearchParams({ view, ...params }));
    }, [setCurrentView]);

    const navigation = useMemo(() => ({
        currentView, navigate, openCustomer: id => navigate('customer', { id }),
    }), [currentView, navigate]);
    const canSearchCustomers = ['admin', 'finance', 'cashier', 'collector', 'employee'].some(hasRole);

    const navItems = filterNavItems(NAV_ITEMS, { hasRole, businessSettings, hasModule, isOnprem });

    // A deep link (?view=network-tree) or push-notification target must not
    // render a page whose module is off: once modules have loaded, fall back
    // to the role's default view (not getDefaultView(), which re-reads ?view=).
    useEffect(() => {
        if (modules === null) return;
        const gated = NAV_ITEMS.find(n => n.key === currentView && n.module);
        if (gated && !hasModule(gated.module)) {
            setCurrentView(defaultView);
            window.history.replaceState(null, '', '?' + new URLSearchParams({ view: defaultView }));
        }
    }, [modules, currentView, defaultView, hasModule, setCurrentView]);

    const activeNavView = currentView === 'customer' ? 'subscriptions' : currentView;
    const currentItem = NAV_ITEMS.find(item => item.key === activeNavView);
    const currentLabel = currentView === 'customer' ? 'Customer' : currentItem?.label || 'Dashboard';

    // Per-tenant branding: resolve the logo (custom upload or app default) to an absolute URL.
    const logoSrc = resolveLogoUrl(businessSettings?.logo_url) || DEFAULT_LOGO_PATH;
    const brandName = businessSettings?.business_name || 'servicesBills';

    // ── renderView ────────────────────────────────────────────────────────────
    const renderView = () => {
        // Don't mount a gated page before modules load (or while the effect
        // above redirects away) -- it would fetch and flash a load error.
        const gatedView = NAV_ITEMS.find(n => n.key === currentView && n.module);
        if (gatedView && !hasModule(gatedView.module)) return null;
        switch (currentView) {
            case 'customer': return canSearchCustomers
                ? <CustomerDetailView key={customerId} customerId={customerId} businessSettings={businessSettings} setSnackbar={setSnackbar} refetchCustomers={refetchCustomers} />
                : <Typography>Access Denied</Typography>;
            case 'dashboard': return <DashboardView onShowCustomers={(status) => {
                setCustomerStatus(status);
                setSearchQuery('');
                setCurrentPage(1);
                navigate('subscriptions');
            }} />;
            case 'finance': return <FinanceView key={financeTab || 'default'} initialTab={financeTab} />;
            case 'upstream-providers': return <UpstreamProviderManagementView />;
            case 'network-devices': return <NetworkDeviceManagementView />;
            case 'network-tree': return <NetworkTreeView />;
            case 'network-map': return <NetworkMapPage />;
            case 'subscriptions': return <SubscriptionsView customers={customers} pagination={pagination} subscriptionPlans={subscriptionPlans} businessSettings={businessSettings} refetchCustomers={refetchCustomers} setSnackbar={setSnackbar} currentPage={currentPage} setCurrentPage={setCurrentPage} itemsPerPage={itemsPerPage} setItemsPerPage={setItemsPerPage} searchQuery={searchQuery} setSearchQuery={setSearchQuery} customerSortBy={customerSortBy} setCustomerSortBy={setCustomerSortBy} customerResellerId={customerResellerId} setCustomerResellerId={setCustomerResellerId} customerStatus={customerStatus} setCustomerStatus={setCustomerStatus} customerExpiryDay={customerExpiryDay} setCustomerExpiryDay={setCustomerExpiryDay} />;
            case 'payments': return <PaymentsView />;
            case 'receipts': return <ReceiptsView />;
            case 'reports': return <ReportsView />;
            case 'service': return <ServiceManagementView />;
            case 'enhanced-reports': return <EnhancedReportsView />;
            case 'subscription-plans': return <SubscriptionPlansView subscriptionPlans={subscriptionPlans} refetchSubscriptionPlans={refetchSubscriptionPlans} setSnackbar={setSnackbar} />;
            case 'messaging': return hasRole('admin') ? <MessagingView openConversationId={inboxOpenId} /> : <Typography>Access Denied</Typography>;
            case 'settings': return hasRole('admin') ? <SettingsView key={settingsTab || 'default'} initialTab={settingsTab} businessSettings={businessSettings} setBusinessSettings={setBusinessSettings} setSnackbar={setSnackbar} /> : <Typography>Access Denied</Typography>;
            case 'cs-agent-voice': return hasRole('admin') ? <CSAgentVoiceTest /> : <Typography>Access Denied</Typography>;
            case 'billing': return hasRole('admin') ? <BillingView /> : <Typography>Access Denied</Typography>;
            default:
                if (hasRole('employee') || hasRole('technician')) return <ServiceManagementView />;
                return <SubscriptionsView customers={customers} pagination={pagination} subscriptionPlans={subscriptionPlans} businessSettings={businessSettings} refetchCustomers={refetchCustomers} setSnackbar={setSnackbar} currentPage={currentPage} setCurrentPage={setCurrentPage} itemsPerPage={itemsPerPage} setItemsPerPage={setItemsPerPage} searchQuery={searchQuery} setSearchQuery={setSearchQuery} customerSortBy={customerSortBy} setCustomerSortBy={setCustomerSortBy} customerResellerId={customerResellerId} setCustomerResellerId={setCustomerResellerId} customerStatus={customerStatus} setCustomerStatus={setCustomerStatus} customerExpiryDay={customerExpiryDay} setCustomerExpiryDay={setCustomerExpiryDay} />;
        }
    };

    const navProps = { items: navItems, currentView: activeNavView, onNavigate: navigate, inboxAttention };
    return (
        <NavigationContext.Provider value={navigation}>
            <Box sx={{ display: 'flex', minHeight: '100vh', bgcolor: 'background.default' }}>
                {!isMobile && <AppSidebar {...navProps} logoSrc={logoSrc} brandName={brandName} />}
                {isMobile && (
                    <Drawer open={drawerOpen} onClose={() => setDrawerOpen(false)}
                        PaperProps={{ sx: { width: DRAWER_WIDTH, maxWidth: '100vw' } }}>
                        <SidebarBrand logoSrc={logoSrc} brandName={brandName} onClose={() => setDrawerOpen(false)} />
                        <AppNavList {...navProps} />
                        <Box sx={{ p: 1, borderTop: 1, borderColor: 'divider' }}>
                            <ListItemButton onClick={logout} sx={{ color: 'error.main', borderRadius: 1 }}>
                                <ListItemIcon sx={{ color: 'inherit', minWidth: 36 }}>
                                    <LogoutIcon fontSize="small" />
                                </ListItemIcon>
                                <ListItemText primary="Logout" />
                            </ListItemButton>
                        </Box>
                    </Drawer>
                )}

                <Box sx={{ flex: 1, minWidth: 0 }}>
                    <AppTopBar title={currentLabel} icon={currentItem?.icon}
                        onOpenSearch={() => setSearchOpen(true)} onMenuClick={() => setDrawerOpen(true)}
                        isMobile={isMobile} user={user} onLogout={logout} />
                    {isOnprem && <LicenseBanner onEnterLicense={() => navigate('settings', { tab: 'license' })} />}
                    <Box component="main" sx={{ px: { xs: 1, sm: 2, md: 3 }, py: { xs: 1.5, sm: 2, md: 3 } }}>
                        <Suspense fallback={<CircularProgress aria-label="Loading page" />}>
                            {renderView()}
                        </Suspense>
                    </Box>
                    {isOnprem && systemInfo?.app_version && (
                        <Typography variant="caption" color="text.secondary" sx={{ display: 'block', textAlign: 'center', pb: 2 }}>
                            ServiceBills v{systemInfo.app_version}
                        </Typography>
                    )}
                </Box>

                <CommandPalette open={searchOpen} onClose={() => setSearchOpen(false)}
                    navItems={navItems} canSearchCustomers={canSearchCustomers}
                    onSelectCustomer={navigation.openCustomer} onSelectPage={navigate} />

                {isMobile && (
                    <Zoom in={scrollTrigger}>
                        <Fab size="small" color="primary" aria-label="Scroll back to top"
                            onClick={scrollToTop}
                            sx={{ position: 'fixed', bottom: 24, right: 16, zIndex: theme.zIndex.tooltip }}>
                            <KeyboardArrowUpIcon />
                        </Fab>
                    </Zoom>
                )}
            </Box>
        </NavigationContext.Provider>
    );
};



// This component now decides whether to show the Login/Register screens or the MainApp
const AppContent = () => {
    const { isAuthenticated, setSnackbar, user, systemInfo, systemInfoLoaded } = useAppContext();
    const location = useLocation();
    const isSuperadmin = (user?.role || '') === 'superadmin';

    const [customers, setCustomers] = useState([]);
    const [pagination, setPagination] = useState({ pages: 1, total: 0, current_page: 1 });
    const [subscriptionPlans, setSubscriptionPlans] = useState([]);
    const [businessSettings, setBusinessSettings] = useState(null);
    const [loading, setLoading] = useState(true); // --- FIX: Start with loading true

    // --- PAGINATION STATE (lifted from SubscriptionsView) ---
    const [currentPage, setCurrentPage] = useState(1);
    const [itemsPerPage, setItemsPerPage] = useState(25);
    const [searchQuery, setSearchQuery] = useState('');
    const [customerSortBy, setCustomerSortBy] = useState('expiry_date');
    const [customerResellerId, setCustomerResellerId] = useState('');
    const [customerStatus, setCustomerStatus] = useState('active'); // 'active' | 'canceled' | 'all'
    const [customerExpiryDay, setCustomerExpiryDay] = useState(''); // '' = any day, else 1-31

    useEffect(() => {
        if (businessSettings) {
            if (businessSettings.business_name) {
                document.title = businessSettings.business_name;
            }
            const url = resolveLogoUrl(businessSettings.logo_url) || DEFAULT_LOGO_PATH;

            let link = document.querySelector("link[rel~='icon']");
            if (!link) {
                link = document.createElement('link');
                link.rel = 'icon';
                document.head.appendChild(link);
            }
            link.href = url;

            let appleLink = document.querySelector("link[rel='apple-touch-icon']");
            if (!appleLink) {
                appleLink = document.createElement('link');
                appleLink.rel = 'apple-touch-icon';
                document.head.appendChild(appleLink);
            }
            appleLink.href = url;
        }
    }, [businessSettings]);

    const userRoles = (user?.role || '').split(',').map(r => r.trim().toLowerCase());
    // Cashier needs the plan list to change a customer's plan in the edit
    // dialog (GET /api/subscription_plans is subscription_desk_required()).
    const canManagePlans = userRoles.includes('admin') || userRoles.includes('finance') || userRoles.includes('cashier');

    const refetchSubscriptionPlans = useCallback(async () => {
        if (!canManagePlans) return;
        try {
            const plansRes = await apiService.fetchSubscriptionPlans();
            setSubscriptionPlans(plansRes || []);
        } catch (error) {
            console.error("Error fetching subscription plans:", error);
            setSnackbar({ open: true, message: 'Failed to refresh subscription plans.', severity: 'error' });
        }
    }, [canManagePlans, setSnackbar]);

    // Latest Subscriptions query (page, filters, sort), read at call time so
    // refetchCustomers() always reloads exactly what's on screen -- callers
    // after an edit/renew/etc. used to pass only (page, perPage, search) and
    // silently drop the sort and reseller filter.
    const customerQueryRef = useRef(null);
    const customerFetchSeqRef = useRef(0);
    const refetchCustomers = useCallback(async () => {
        const q = customerQueryRef.current;
        if (!q) return;
        // Ignore a slower, older response landing after a newer one.
        const seq = ++customerFetchSeqRef.current;
        try {
            // Server does the status filter and the ordering; ascending, so
            // Expiry Date lists the nearest expiry first and Name/Address A-Z.
            const response = await apiService.fetchCustomers(q.page, q.perPage, q.search, q.sortBy, q.resellerId, q.status, false, q.expiryDay);
            if (seq !== customerFetchSeqRef.current) return;
            setCustomers(response.customers || []);
            setPagination({
                total: response.total,
                pages: response.pages,
                currentPage: response.current_page
            });
        } catch (error) {
            console.error("Error fetching customers:", error);
            setSnackbar({ open: true, message: 'Failed to refresh customers list.', severity: 'error' });
        }
    }, [setSnackbar]);

    // Debounced search query
    const [debouncedSearchQuery, setDebouncedSearchQuery] = useState('');

    useEffect(() => {
        const timerId = setTimeout(() => {
            setDebouncedSearchQuery(searchQuery);
        }, 500);
        return () => clearTimeout(timerId);
    }, [searchQuery]);

    customerQueryRef.current = {
        page: currentPage, perPage: itemsPerPage, search: debouncedSearchQuery,
        sortBy: customerSortBy, resellerId: customerResellerId, status: customerStatus,
        expiryDay: customerExpiryDay,
    };

    // Auto-fetch when pagination/filter state changes. This is also the
    // initial customers load -- loadInitialData below no longer fetches its
    // own (unpaginated, per_page=999) copy that raced this one.
    useEffect(() => {
        if (isAuthenticated && !isSuperadmin) {
            refetchCustomers();
        }
    }, [currentPage, itemsPerPage, debouncedSearchQuery, customerSortBy, customerResellerId, customerStatus, customerExpiryDay, isAuthenticated, isSuperadmin, refetchCustomers]);

    useEffect(() => {
        if (isAuthenticated && !isSuperadmin) {
            const loadInitialData = async () => {
                setLoading(true);
                try {
                    // --- FIX: Correctly await and destructure responses ---
                    const [plansRes, settingsRes] = await Promise.all([
                        canManagePlans ? apiService.fetchSubscriptionPlans() : Promise.resolve([]),
                        apiService.fetchBusinessSettings(),
                    ]);

                    // --- FIX: Remove the extra .data access ---
                    setSubscriptionPlans(plansRes || []);
                    if (settingsRes.data?.settings) {
                        setBusinessSettings(settingsRes.data.settings);
                    }
                } catch (error) {
                    console.error("Error loading initial data:", error);
                    setSnackbar({ open: true, message: 'Failed to load initial data. Please check the console for details.', severity: 'error' });
                } finally {
                    setLoading(false);
                }
            };
            loadInitialData();
        } else {
            setLoading(false); // If not authenticated, stop loading
        }
    }, [isAuthenticated, isSuperadmin, canManagePlans, setSnackbar]);


    // Public deep-link screens render regardless of auth (email links land here).
    if (location.pathname === '/terms') return <TermsView />;
    if (location.pathname === '/verify') return <VerifyEmailView />;
    if (location.pathname === '/reset-password') return <ResetPasswordView />;
    if (location.pathname === '/forgot-password') return <ForgotPasswordView />;
    if (location.pathname === '/pay') return <PublicPaymentView />;
    if (location.pathname === '/pay-business') return <PublicTenantPayView />;
    if (location.pathname === '/oauth-consent') return <OAuthConsentView />;

    // First-run setup wins over a stale token left from a previous install.
    if (systemInfoLoaded && systemInfo?.setup_required) {
        return <SetupWizardView />;
    }

    if (!isAuthenticated) {
        // Don't flash the SaaS landing page over an on-prem install (or vice
        // versa) while deployment info loads. If the request fails, systemInfo
        // stays null and we fall through to SaaS behaviour.
        if (!systemInfoLoaded) {
            return (
                <Box sx={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100vh' }}>
                    <CircularProgress />
                </Box>
            );
        }
        if (systemInfo?.deployment_mode === 'onprem') {
            return systemInfo.setup_required ? <SetupWizardView /> : <LoginView />;
        }
        if (location.pathname === '/register') return <RegisterView />;
        if (location.pathname === '/login') return <LoginView />;
        return <LandingView />; // public landing at '/' (and any other path)
    }

    // Platform operators get the cross-tenant admin console, not the tenant app.
    if (isSuperadmin) {
        return (
            <Suspense fallback={<CircularProgress aria-label="Loading page" />}>
                <SuperAdminView />
            </Suspense>
        );
    }

    // --- FIX: Show loader while loading is true, even after authentication ---
    if (loading) {
        return (
            <Box sx={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100vh' }}>
                <CircularProgress />
                <Typography sx={{ ml: 2 }}>Loading initial data...</Typography>
            </Box>
        );
    }

    return <MainApp
        customers={customers}
        pagination={pagination}
        subscriptionPlans={subscriptionPlans}
        businessSettings={businessSettings}
        refetchCustomers={refetchCustomers}
        refetchSubscriptionPlans={refetchSubscriptionPlans}
        setSnackbar={setSnackbar}
        setBusinessSettings={setBusinessSettings}
        currentPage={currentPage}
        setCurrentPage={setCurrentPage}
        itemsPerPage={itemsPerPage}
        setItemsPerPage={setItemsPerPage}
        searchQuery={searchQuery}
        setSearchQuery={setSearchQuery}
        customerSortBy={customerSortBy}
        setCustomerSortBy={setCustomerSortBy}
        customerResellerId={customerResellerId}
        setCustomerResellerId={setCustomerResellerId}
        customerStatus={customerStatus}
        setCustomerStatus={setCustomerStatus}
        customerExpiryDay={customerExpiryDay}
        setCustomerExpiryDay={setCustomerExpiryDay}
    />;
};


// The final App component wraps everything in the context provider
function App() {
    return <UiPrefsProvider><ThemedApp /></UiPrefsProvider>;
}

function ThemedApp() {
    const { resolvedMode } = useUiPrefs();
    const theme = useMemo(() => buildTheme(resolvedMode), [resolvedMode]);
    return (
        <ThemeProvider theme={theme}>
            <CssBaseline />
            <ErrorBoundary>
                <BrowserRouter>
                    <AppContextProvider>
                        <AppContentWrapper />
                    </AppContextProvider>
                </BrowserRouter>
            </ErrorBoundary>
        </ThemeProvider>
    );
}

// A new wrapper component to handle the snackbar logic
const AppContentWrapper = () => {
    const { snackbar, setSnackbar } = useAppContext();

    const handleCloseSnackbar = (event, reason) => {
        if (reason === 'clickaway') {
            return;
        }
        setSnackbar({ ...snackbar, open: false });
    };

    return (
        <>
            <AppContent />
            <Snackbar open={snackbar.open} autoHideDuration={6000} onClose={handleCloseSnackbar}>
                <Alert onClose={handleCloseSnackbar} severity={snackbar.severity} sx={{ width: '100%' }}>
                    {snackbar.message}
                </Alert>
            </Snackbar>
        </>
    );
};

export default App;
