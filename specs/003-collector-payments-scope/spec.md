# Feature Specification: Collector-Scoped Payments View and Collector Filter

**Feature Branch**: `fix/cs-agent-and-collector-payments`

**Created**: 2026-12-01

**Status**: Draft

**Input**: User description: "Collectors in payment can see the total of collected payment of all the day and all collectors; instead each collector should see only his own collected payments of all time which are not marked as paid. Also the filter by collector has a default 'All collectors' which shows all payments with all statuses paid and collected; this should be an empty row, and if 'All collectors' is selected only collected payments show, or if a collector is selected it displays his collected payments."

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Collector sees only their own outstanding collections (Priority: P1)

A field collector opens Payments. They see the bills still waiting to be collected (so they can go collect them) and, among collected bills, only the ones THEY collected that the office has not yet confirmed as paid — of all time, not just today. They never see other collectors' collections, paid bills, or tenant-wide totals.

**Why this priority**: Privacy/cash-control issue: collectors currently see the whole team's daily cash.

**Independent Test**: Log in as collector A with bills collected by A (unconfirmed, from several days), by B, and paid bills; verify only A's unconfirmed collections and uncollected bills appear and totals reflect only them.

**Acceptance Scenarios**:

1. **Given** collector A collected 2 bills last week and 1 today (all unconfirmed) and collector B collected 3, **When** A opens Payments, **Then** A sees exactly A's 3 collected bills in the collected view and the "Collected" total equals the sum of those 3.
2. **Given** one of A's bills is confirmed as paid by finance, **When** A refreshes, **Then** it disappears from A's list and totals.
3. **Given** A tries to request another collector's payments or paid bills through the address bar / API parameters, **Then** the server still returns only A's own unconfirmed collections and uncollected bills.
4. **Given** A is a collector, **When** A opens Payments, **Then** the collector filter and collected-date filter are not shown.

---

### User Story 2 - Collector filter for office staff (Priority: P1)

Admin/finance staff use the "Collector" filter. Its default is an empty option meaning "no collector filter" (normal list). Choosing "All collectors" shows only payments in collected-but-not-paid state for every collector. Choosing a specific collector shows only that collector's collected-but-not-paid payments.

**Why this priority**: Directly requested; current default mixes paid and collected bills under a misleading label.

**Independent Test**: As admin, switch the filter among empty / All collectors / collector A and verify list and totals.

**Acceptance Scenarios**:

1. **Given** the page loads, **When** nothing is chosen, **Then** the collector filter shows an empty value and the list behaves as it does without any collector filter.
2. **Given** "All collectors" is chosen, **Then** only collected, not-yet-paid payments (any collector) are listed and totals match.
3. **Given** collector A is chosen, **Then** only A's collected, not-yet-paid payments are listed and totals match.
4. **Given** a finance (non-admin) user opens Payments, **Then** the collector list is populated (it is currently empty for non-admins).

### Edge Cases

- A user who is both admin/finance and collector: treated as office staff (full view).
- Cashier role: keeps the office view (cashiers work the desk); only pure collectors are scoped.
- Reverted payments (collection undone): no longer count as collected for anyone.
- Refund rows are excluded from collected views.
- Collector with no collections: empty collected list, zero totals, uncollected bills still visible.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: For a user whose roles include collector and none of admin, finance or cashier, the server MUST restrict the payments list and its totals to: (a) payments not yet collected and not paid, plus (b) payments collected by that user and not yet paid. Any client-sent collector, status or date parameters that would widen this MUST be ignored.
- **FR-002**: For such a collector, date filters MUST NOT limit their own collected-unpaid items (they see all time).
- **FR-003**: The payments list MUST accept a collector filter value meaning "all collectors" that returns only collected, not-paid, non-refund payments for any collector.
- **FR-004**: A specific collector filter value MUST return only that collector's collected, not-paid, non-refund payments.
- **FR-005**: An empty collector filter MUST apply no collector or collected-state restriction.
- **FR-006**: The Payments page collector dropdown MUST default to an empty option, and offer an explicit "All collectors" option followed by each collector.
- **FR-007**: The collector dropdown and collected-date filter MUST be hidden for scoped collectors.
- **FR-008**: Admin and finance users MUST be able to load the list of collectors for the dropdown.
- **FR-009**: Totals shown with the list MUST always be computed on the same restricted set as the list.

### Key Entities

- **Payment**: a bill with states uncollected → collected (cash with collector, unconfirmed) → paid (confirmed); records who collected it.
- **User roles**: admin, finance, cashier, collector (a user may hold several).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: A collector can never see another collector's collected amounts, verified by automated tests covering list, totals and parameter tampering.
- **SC-002**: Office staff can isolate one collector's unconfirmed cash in one selection.
- **SC-003**: All existing payments tests pass (updated where they asserted the old tenant-wide collector view).

## Assumptions

- Owner decision (2026-12-01): applies to ALL tenants.

- "Not marked as paid" = collected but not yet confirmed paid by finance/admin.
- Collectors still need to see uncollected bills so they can collect them; only collected/paid visibility is restricted.
- Cashiers are office staff and keep the current view.
