# Implementation Plan: ServiceBills UI upgrade

**Spec**: [spec.md](spec.md) | **Date**: 2026-12-04 | **Branch**: `feat/ui-upgrade` (worktree `.claude/worktrees/ui-upgrade`)
**Implementers**: Codex CLI (`codex exec`) and Antigravity CLI (`agy`); Claude orchestrates, reviews every diff, builds and tests.

## Technical Context
- React 18 (CRA, `react-scripts`), MUI v5, Chart.js/recharts. No router: `App.js` `MainApp` keeps `currentView` state; `getDefaultView()` reads `?view=`/`?tab=`; `resolveView()` maps legacy keys. `NAV_ITEMS` (App.js ~66-100) carries `group`, `allowedRoles`, `module`, `visibleWhen`, `saasOnly`; filtered by `utils/navFilter.js` (`filterNavItems`).
- Theme: `src/theme.js` (single light theme from `src/brand/tokens.js`); `ThemeProvider` lives in `App.js` `App()`.
- Customer list filters are lifted into `App()` (`customerStatus` 'active'|'canceled'|'all', `searchQuery`, `customerExpiryDay`, …) and passed to `SubscriptionsView` (2.2k lines).
- API: `apiService` in `src/context/AppContext.js`. `fetchCustomers(page, perPage, search, sort_by, reseller_id, status, sortDesc, expiryDay)` returns `{customers,total,pages}`. No single-customer GET exists.
- Backend: `GET /api/customers` app.py ~6606 builds a per-customer dict inline. `/api/dashboard` returns totals incl. `totalCustomers`, `activeCustomers`, revenues, expenses, `outstandingBalance`, `subscriptionsBreakdown`.
- Standalone reusable pieces: `ReceivePaymentDialog.js`, `BalanceLogTable.js`.

## Design

### Shared foundation (Phase 1)
- `src/theme.js` → `export const buildTheme(mode)` ('light'|'dark') + keep `export default buildTheme('light')`. Dark palette: bg `#0B1220`, paper `#111A2E`, divider `rgba(148,163,184,0.16)`, text `#E2E8F0`/`#94A3B8`, primary teal light variant. Add `typography.fontFamilyMono` usage via `sx` (`'"JetBrains Mono", "Cascadia Mono", Consolas, monospace'`) and `fontVariantNumeric: 'tabular-nums'` helper.
- `src/context/UiPrefsContext.js`: `{ themePref: 'light'|'dark'|'system', setThemePref, resolvedMode, sidebarCollapsed, setSidebarCollapsed }`, persisted in `localStorage` (`sb.themePref`, `sb.sidebarCollapsed`); system mode via `matchMedia('(prefers-color-scheme: dark)')`.
- `src/context/NavigationContext.js`: `useNavigation()` → `{ currentView, navigate(view, params?), openCustomer(id) }`. Provided by `MainApp`.
- URL sync in `MainApp`: `navigate(view, params)` sets state and `history.pushState` with `?view=<view>&...params` (keep `tab`, `inbox`, `id`); `popstate` listener restores. `customer` view reads `id`.
- `NAV_ITEMS` gets `section`: overview (dashboard, reports, enhanced-reports), customers (subscriptions, subscription-plans, service), network (upstream-providers, network-devices, network-tree, network-map), accounting (finance, payments, receipts), messaging (messaging, cs-agent-voice), system (settings, billing). Keep `group` untouched for compatibility.
- `src/components/shell/AppSidebar.js` (desktop permanent drawer 248px / collapsed 72px, sections with headers, active highlight, badge for messaging, tenant logo + name header, collapse button at bottom), `AppTopBar.js` (title from nav label, search button showing "Ctrl K", theme menu Light/Dark/System, user chip with role + logout, mobile hamburger), `CommandPalette.js` (MUI Dialog, debounced `apiService.fetchCustomers(1, 8, q, 'name', '', 'all')`, page matches from filtered nav items, arrow/Enter navigation).
- UI primitives `src/components/ui/`: `StatusDot.js` (status → color + label), `PlanTag.js`, `DaysLeftBadge.js`, `KpiTile.js` (label, value, icon, caption, onClick, loading skeleton, tone), `Mono.js` (fixed-width inline text), `CopyButton.js`. Pure logic in `src/utils/customerStatus.js`: `daysLeft(expiry, today)`, `urgency(days)`, `customerStatus(customer, today)` with unit tests.

### Phase 2 — Dashboard
- `DashboardView.js` accepts props `onShowCustomers(status)`; tiles via `KpiTile`; period chips compute start/end (This month, Last month, 3M, 6M, 12M, Custom → shows date fields); skeletons while loading; plan breakdown chart (existing chart lib) + list. Numbers unchanged (same endpoint, same fields).
- App wires `onShowCustomers = (status) => { setCustomerStatus(status); setSearchQuery(''); setCurrentPage(1); navigate('subscriptions'); }`.

### Phase 3 — Customer page
- Backend: extract `_customer_to_dict(c, upstream_names)` from `get_customers`; add `GET /api/customers/<int:customer_id>` with the same decorators/roles as the list GET, tenant scoped via `tenant_query(Customer)`, 404 JSON when missing. Test in `tests/test_customer_detail_endpoint.py` (fields equal list entry; other tenant → 404).
- Frontend: `apiService.fetchCustomer(id)`; `src/components/customer/CustomerDetailView.js` per spec Story 5. Payments via `apiService.fetchPayments(customerId, ...)` (check signature), receive payment via `ReceivePaymentDialog`, balance log via `BalanceLogTable`/`getCustomerBalanceLog`, renew via `renewSubscription`, activate/cancel via existing calls, WA reminder via `sendWhatsappReminder`, network status via `fetchCustomerNetworkStatus`/`syncCustomerUpstreamStatus` only when applicable. Edit → navigates to Subscriptions with search set to the customer name (existing edit dialog) unless the edit form is trivially reusable. Role gating mirrors SubscriptionsView.
- App: `case 'customer'` renders it with `id` from URL/nav params; not in sidebar (highlight Subscriptions).

### Phase 4 — List styling
- `SubscriptionsView.js`: customer name becomes a link → `openCustomer(id)`; use `StatusDot`, `PlanTag`, `DaysLeftBadge`, `Mono` for PPPoE/upstream username/MACs, tabular balances, in both grid and list modes. No behaviour change to filters, bulk actions or dialogs.
- Light sweep: replace hard-coded `'white'` backgrounds in App.js/PaymentsView.js with `background.paper`.

## Work split & isolation
- Phase 1 (Codex) first — everything depends on it.
- Then in parallel (disjoint files): Phase 2 (`DashboardView.js` only) → agy; Phase 3 (`app.py`, tests, `AppContext.js` one line, `components/customer/*`) → Codex; Phase 4 (`SubscriptionsView.js`, `PaymentsView.js`) → Codex after Phase 3 or agy. App.js wiring for phases 2–3 is done by Claude to avoid conflicts.
- Each worker: no `git add -A`, no commits; Claude reviews diff, runs `CI=true npm test -- --watchAll=false`, `npm run build`, targeted pytest, then commits per phase.

## Verification
- Local run isolated per memory rule: scratch SQLite DB copied/seeded, launcher pins cwd + DATABASE_URL and asserts them; frontend dev server from worktree on a non-default port pointed at the scratch backend.
- Browser check of each story in light and dark, desktop and mobile widths, as admin and as cashier/collector.

## Risks
- `SubscriptionsView` size → keep Phase 4 to presentational edits.
- Dark mode exposes hard-coded colours on secondary pages → acceptable if readable; main five pages must pass.
- URL push changes Back behaviour → `popstate` must restore view.
