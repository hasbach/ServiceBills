# Tasks: ServiceBills UI upgrade

## Phase 1 — Shell, search, dark mode (Codex)
- [ ] T001 `src/theme.js` buildTheme(mode) + dark palette; default export unchanged
- [ ] T002 `src/context/UiPrefsContext.js` (theme pref + sidebar collapsed, localStorage, system mode)
- [ ] T003 `src/context/NavigationContext.js` (useNavigation: currentView, navigate, openCustomer)
- [ ] T004 `src/utils/customerStatus.js` + tests (daysLeft, urgency, customerStatus)
- [ ] T005 `src/components/ui/` StatusDot, PlanTag, DaysLeftBadge, KpiTile, Mono, CopyButton
- [ ] T006 `NAV_ITEMS.section` + `src/components/shell/navSections.js` (section order/labels/grouping helper + test)
- [ ] T007 `src/components/shell/AppSidebar.js` (desktop) and grouped mobile drawer
- [ ] T008 `src/components/shell/AppTopBar.js`
- [ ] T009 `src/components/shell/CommandPalette.js` + Ctrl/Cmd+K
- [ ] T010 App.js: new layout, ThemeProvider from prefs, URL push/popstate, NavigationContext provider, `customer` view placeholder
- [ ] T011 Build + all tests green

## Phase 2 — Dashboard (agy)
- [ ] T020 DashboardView: KpiTile tiles with captions/icons, skeletons
- [ ] T021 Period chips + custom range
- [ ] T022 Plan breakdown chart + list; `onShowCustomers(status)` on customer tiles
- [ ] T023 App wiring (Claude)

## Phase 3 — Customer page (Codex)
- [ ] T030 Backend `_customer_to_dict` + `GET /api/customers/<id>` + pytest
- [ ] T031 `apiService.fetchCustomer`
- [ ] T032 `components/customer/CustomerDetailView.js` header, toolbar, KPI strip
- [ ] T033 Sections: profile, bills, balance log, network status
- [ ] T034 App `customer` view wiring (Claude)

## Phase 4 — List styling (Codex/agy)
- [ ] T040 SubscriptionsView: name links to customer page
- [ ] T041 StatusDot / PlanTag / DaysLeftBadge / Mono in grid + list modes
- [ ] T042 Hard-coded white backgrounds → theme paper

## Phase 5 — Verification (Claude)
- [ ] T050 Isolated local backend + frontend run
- [ ] T051 Browser walkthrough: roles, light/dark, desktop/mobile, every story's acceptance scenarios
- [ ] T052 Full test suites (jest + pytest) and production build
