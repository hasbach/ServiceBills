# Implementation Plan: Collector-Scoped Payments (all tenants)

**Spec**: [spec.md](spec.md) | **Date**: 2026-12-01 | **Implementers**: Gemini CLI (backend + tests), Antigravity CLI `agy` (frontend); Claude reviews

## Technical Context

- `Payment` (app.py): booleans `paid`, `collected`, `collected_by_id`, `is_refund`, `reverted_at`. "Collected not paid" = `collected=True AND paid=False AND is_refund=False`.
- `GET /api/payments` → `get_payments()` app.py:7688; totals via `_payment_totals(query)` app.py:7789 on the filtered query. Today `collected_by = request.args.get('collected_by', type=int)` and no role scoping.
- Roles: `_jwt_roles()` app.py:3834 (lowercased list from JWT), `_current_user()` app.py:11413. `GET /api/users` (4912) is admin-only → finance sees empty collector dropdown.
- Frontend `frontend/src/components/PaymentsView.js`: role parsing ~644; filters state ~772 (`collected_by: ''`); collectors loaded via `apiService.fetchUsers()` ~794; dropdown ~1840 (`<MenuItem value=""><em>All Collectors</em></MenuItem>`); totals bar `PaymentTotalsBar`.
- Tests: `tests/test_payment_totals.py` (`test_totals_visible_to_collector_and_cashier` asserts old tenant-wide view — must be updated).

## Design

### Backend
1. `_is_scoped_collector()` → roles include `collector` and none of `admin`, `finance`, `cashier`.
2. In `get_payments`, after building the base tenant query and BEFORE totals/pagination, if scoped collector: ignore `collected_by`, `collected_date`, `status`, date filters; apply `or_(and_(collected==False, paid==False, is_refund==False), and_(collected_by_id==me, collected==True, paid==False, is_refund==False))`. Keep search/customer filters.
3. Parse `collected_by` as string: `''` → no filter; `'all'` → `collected==True, paid==False, is_refund==False`; integer → same plus `collected_by_id==id`. Invalid → 400 or ignore (ignore).
4. New `GET /api/payments/collectors` (`admin_or_finance_required` or subscription desk roles) → `[{id, username, full_name}]` of tenant users whose role includes collector or cashier.
5. Totals computed on the scoped query (already true since `_payment_totals(query)` uses the filtered query — ensure the scope is applied before it).

### Frontend
6. Dropdown: `<MenuItem value=""><em>—</em></MenuItem>` (empty, default) + `<MenuItem value="all">All Collectors</MenuItem>` + collectors. Load collectors from new endpoint (add `fetchPaymentCollectors` to the api service in AppContext.js).
7. Hide collector dropdown and collected-date filter when the user is a scoped collector (collector role without admin/finance/cashier). Don't send those params for them.
8. When `collected_by` is set (all or id), don't force the `unpaid` status in a way that hides collected rows (collected-not-paid rows are unpaid, so OK — verify).

## Risks
- Collector workflow (collecting uncollected bills) must keep working → uncollected bills stay visible.
- Cashier folded into collector in the frontend today; backend scoping excludes cashier per spec.
