# Tasks: ServiceBills UI upgrade

## Phase 1 — Shell, search, dark mode (Codex)
- [x] T001 `src/theme.js` buildTheme(mode) + dark palette; default export unchanged
- [x] T002 `src/context/UiPrefsContext.js` (theme pref + sidebar collapsed, localStorage, system mode)
- [x] T003 `src/context/NavigationContext.js` (useNavigation: currentView, navigate, openCustomer)
- [x] T004 `src/utils/customerStatus.js` + tests (daysLeft, urgency, customerStatus)
- [x] T005 `src/components/ui/` StatusDot, PlanTag, DaysLeftBadge, KpiTile, Mono, CopyButton
- [x] T006 `NAV_ITEMS.section` + `src/components/shell/navSections.js` (section order/labels/grouping helper + test)
- [x] T007 `src/components/shell/AppSidebar.js` (desktop) and grouped mobile drawer
- [x] T008 `src/components/shell/AppTopBar.js`
- [x] T009 `src/components/shell/CommandPalette.js` + Ctrl/Cmd+K
- [x] T010 App.js: new layout, ThemeProvider from prefs, URL push/popstate, NavigationContext provider, `customer` view placeholder
- [x] T011 Build + all tests green

## Phase 2 — Dashboard (agy)
- [x] T020 DashboardView: KpiTile tiles with captions/icons, skeletons
- [x] T021 Period chips + custom range
- [x] T022 Plan breakdown chart + list; `onShowCustomers(status)` on customer tiles
- [x] T023 App wiring (Claude)

## Phase 3 — Customer page (Codex)
- [x] T030 Backend `_customer_to_dict` + `GET /api/customers/<id>` + pytest
- [x] T031 `apiService.fetchCustomer`
- [x] T032 `components/customer/CustomerDetailView.js` header, toolbar, KPI strip
- [x] T033 Sections: profile, bills, balance log, network status
- [x] T034 App `customer` view wiring (Claude)

## Phase 4 — List styling (Codex/agy)
- [x] T040 SubscriptionsView: name links to customer page
- [x] T041 StatusDot / PlanTag / DaysLeftBadge / Mono in grid + list modes
- [x] T042 Hard-coded white backgrounds → theme paper

## Phase 5 — Verification (Claude)
- [x] T050 Isolated local backend + frontend run
- [x] T051 Browser walkthrough: roles, light/dark, desktop/mobile, every story's acceptance scenarios
- [x] T052 Full test suites (jest + pytest) and production build
