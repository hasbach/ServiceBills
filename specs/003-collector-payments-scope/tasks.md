# Tasks: Collector-Scoped Payments (all tenants)

## Phase 1 — Backend (Gemini CLI) — tests in `tests/test_collector_payments_scope.py`
- [ ] T001 [TDD] Scoped collector sees: uncollected unpaid bills + own collected-unpaid (all dates); not others' collected, not paid, not refunds
- [ ] T002 [TDD] Scoped collector: tampered params (`collected_by=<other>`, `status=paid`, `collected_date`, date range) do not widen results; totals match list
- [ ] T003 [TDD] Office `collected_by=''` → unchanged; `all` → collected-unpaid of all collectors; `<id>` → that collector's collected-unpaid; totals match
- [ ] T004 [TDD] Cashier and admin+collector users keep the office view
- [ ] T005 [TDD] `GET /api/payments/collectors` for admin & finance, tenant-scoped, 403 for collector
- [ ] T006 Update `tests/test_payment_totals.py::test_totals_visible_to_collector_and_cashier` to the new rule

## Phase 2 — Frontend (Antigravity CLI)
- [ ] T007 api service `fetchPaymentCollectors()` in `frontend/src/context/AppContext.js` (or wherever apiService lives)
- [ ] T008 PaymentsView dropdown: empty default, explicit "All Collectors" = `all`, collectors from new endpoint
- [ ] T009 Hide collector + collected-date filters for scoped collectors
- [ ] T010 `npm run build` (frontend) succeeds

## Phase 3 — Verify (Claude)
- [ ] T011 Full pytest suite green; review diffs
