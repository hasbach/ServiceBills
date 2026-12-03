# Feature Specification: ServiceBills UI upgrade (SAMM-inspired)

**Feature Branch**: `feat/ui-upgrade`
**Created**: 2026-12-04
**Status**: Draft
**Input**: "Compare SAMM with ServiceBills and improve ServiceBills' UI — sidebar shell, Ctrl+K search, dark mode, dashboard tiles, full customer page, richer tables. Work isolated, test locally, then update on-prem once approved."

## Background

The owner compared ServiceBills with SAMM (SecuryTik Active Mikrotik Manager) and prefers SAMM's interface: a grouped left sidebar, a top bar with search and theme, a dashboard of informative tiles, a full page per customer, and dense tables with status dots, plan tags and "days left" badges. ServiceBills' features stay as they are; only how they are presented changes.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Find my way around (Priority: P1)

An admin on a desktop sees a left sidebar grouped into sections (Overview, Customers, Network, Accounting, Messaging, System) instead of a wrapping row of buttons. The sidebar can collapse to icons. A top bar shows the current page title, a search button, a theme switch and the signed-in user with logout.

**Why this priority**: every page sits inside this shell; it is the most visible change.

**Independent Test**: sign in as admin, cashier and collector; each sees only the pages their role and the tenant's modules allow, grouped in the sidebar; clicking each item opens the same page as before.

**Acceptance Scenarios**:
1. **Given** an admin on a ≥900px screen, **When** the app loads, **Then** a left sidebar lists the allowed pages in labelled groups and the active page is highlighted.
2. **Given** the sidebar is collapsed, **When** the page reloads, **Then** it stays collapsed (remembered per browser).
3. **Given** a phone-width screen, **When** the user taps the menu button, **Then** the existing slide-in drawer opens with the same grouped items.
4. **Given** the WhatsApp inbox has items needing attention, **Then** the Messaging item shows the count badge.
5. **Given** a page is opened, **Then** the browser address keeps `?view=<key>` so refresh and shared links open the same page, and Back returns to the previous page.

### User Story 2 - Search anything with Ctrl+K (Priority: P1)

From any page, pressing Ctrl+K (or clicking the search button) opens a search box. Typing a name, phone or username lists matching customers (with plan and status) and matching pages; Enter or click opens the result.

**Independent Test**: press Ctrl+K, type part of a customer's name, pick the customer, land on that customer's page.

**Acceptance Scenarios**:
1. **Given** any page, **When** Ctrl+K (Cmd+K on Mac) is pressed, **Then** the search box opens focused; Esc closes it.
2. **Given** ≥2 typed characters, **Then** up to 8 matching customers appear within about a second, plus matching page names.
3. **Given** the arrow keys and Enter, **Then** the highlighted result opens.
4. **Given** a user whose role cannot see customers, **Then** only page results appear.

### User Story 3 - Dark mode (Priority: P2)

The user switches between Light, Dark and "Match system" from the top bar; the choice is remembered. All shell elements and the main pages (Dashboard, Subscriptions, customer page, Payments, Finance) remain readable in dark mode.

**Acceptance Scenarios**:
1. **Given** Dark is chosen, **Then** backgrounds, cards, tables and text switch to the dark palette and stay readable after reload.
2. **Given** "Match system", **Then** the app follows the operating system setting.

### User Story 4 - Dashboard that says something (Priority: P2)

The dashboard shows tiles with a small label, a large number, an icon and a one-line explanation (e.g. "Active customers — 241 of 277"). Clicking a customer tile opens the Subscriptions list already filtered (e.g. active / cancelled). Money tiles (revenue, expenses, outstanding) use tabular figures. The date range is chosen with quick period chips (This month, Last month, 3M, 6M, 12M, Custom) instead of only two date fields. The plan breakdown is shown as a chart plus list.

**Acceptance Scenarios**:
1. **Given** the dashboard, **When** the "Active" tile is clicked, **Then** Subscriptions opens filtered to active customers.
2. **Given** a period chip is clicked, **Then** all period-dependent tiles reload for that range.
3. **Given** the metrics are loading, **Then** tiles show skeleton placeholders, not a blank page.

### User Story 5 - A full page per customer (Priority: P1)

Clicking a customer's name (in Subscriptions, search results, or anywhere a customer is linked) opens a full customer page at `?view=customer&id=<id>`:
- Header: name, status pill (Active / Expired / Cancelled), back link to Subscriptions.
- Action toolbar: Renew, Receive payment, Send WhatsApp reminder, Activate/Cancel, Edit (role-gated exactly as today).
- KPI strip: Expires in (days + date), Plan (name + price), Balance (owed / credit), Last payment.
- Sections: Profile (phone, address, PPPoE/upstream username, MACs with copy buttons, reseller, notes), Bills (the customer's payments with existing per-row actions available), Balance log, Network status (where the network module/upstream applies).

**Acceptance Scenarios**:
1. **Given** a customer link, **When** clicked, **Then** the customer page opens and the address bar shows `?view=customer&id=<id>`; refreshing keeps it.
2. **Given** Renew or Receive payment is used on the customer page, **Then** the same backend action runs as from the Subscriptions page and the page refreshes its numbers.
3. **Given** a role without access to an action, **Then** that action is hidden, as today.
4. **Given** an id of a customer not in the tenant, **Then** a "Customer not found" message with a link back is shown.
5. **Given** the existing Subscriptions dialogs, **Then** they still work (the customer page is added, not a forced replacement).

### User Story 6 - Richer customer list (Priority: P3)

In Subscriptions, each customer row/card shows: a status dot with word, the plan as a coloured tag, a "days left" badge coloured by urgency (expired = red, ≤3 days = orange, ≤7 = amber, otherwise neutral), usernames/MACs in a fixed-width font, and balances with tabular digits. The existing grid/list toggle stays.

**Acceptance Scenarios**:
1. **Given** a customer expiring in 2 days, **Then** an orange "2d" badge shows.
2. **Given** an expired customer, **Then** a red "Expired" badge and status dot show.

### Edge Cases
- Tenants with modules switched off: gated pages never appear in sidebar or search.
- On-prem build: licence banner still shows above content; version line still shows.
- Deep links from push notifications (`?view=messaging&inbox=<id>`) still open the right page.
- Very long tenant names truncate in sidebar header.
- Search with no matches shows "No results".
- Customer page for a cashier (who may receive payments but not edit) shows only allowed actions.

## Requirements *(mandatory)*

### Functional Requirements
- **FR-001**: The desktop layout MUST present navigation as a grouped, collapsible left sidebar; mobile MUST keep a slide-in drawer.
- **FR-002**: Navigation items MUST continue to respect role, module, on-prem/SaaS and network-mode gating exactly as today.
- **FR-003**: A top bar MUST show the page title, search trigger, theme switch, and user identity with logout.
- **FR-004**: Ctrl/Cmd+K MUST open a global search over customers (name/phone/username) and page names, keyboard navigable.
- **FR-005**: Users MUST be able to choose Light, Dark or System theme; the choice MUST persist per browser.
- **FR-006**: The current page MUST be reflected in the address bar and browser Back MUST move between pages.
- **FR-007**: Dashboard MUST show icon tiles with explanation lines; customer-count tiles MUST open the filtered Subscriptions list.
- **FR-008**: Dashboard MUST offer period chips that drive the metrics date range.
- **FR-009**: A customer page MUST exist with header, action toolbar, KPI strip and the sections listed in Story 5.
- **FR-010**: Customer page actions MUST call the same backend operations as the existing screens; no business rule changes.
- **FR-011**: The system MUST provide a read-only way to load a single customer by id (same fields and tenant scoping as the list).
- **FR-012**: Customer lists MUST show status dot, plan tag, days-left urgency badge and fixed-width identifiers.
- **FR-013**: All existing automated frontend and backend tests MUST still pass.

### Key Entities
- **Customer** (existing): id, name, phone, address, plan, start/expiry dates, active flag, balance, reseller, upstream/network identifiers, notes.
- **Payment / bill** (existing): amount, billing date, paid/collected status.
- **UI preferences** (new, browser-only): theme mode, sidebar collapsed.

## Success Criteria *(mandatory)*
- **SC-001**: An admin reaches any page in ≤2 clicks from any other page, without horizontal button rows wrapping.
- **SC-002**: A customer can be found and opened from anywhere in ≤5 seconds using Ctrl+K.
- **SC-003**: Every role (admin, finance, cashier, collector, employee/technician) sees exactly the same set of pages as before the change.
- **SC-004**: All dashboard numbers equal the values shown before the change for the same date range.
- **SC-005**: Renew and Receive payment from the customer page produce identical results to the same actions from Subscriptions.
- **SC-006**: Dark mode has no unreadable (dark-on-dark or light-on-light) text on the five main pages.
- **SC-007**: Production build succeeds and all existing tests pass.

## Assumptions
- Frontend-led; the only backend change is one read-only "get customer by id" endpoint reusing the list's fields and tenant scoping.
- Existing Subscriptions dialogs remain; the customer page is an additional entry point, so nothing regresses.
- SAMM features tied to self-hosted Mikrotik/RADIUS (live sessions, hotspot cards, CoA) are out of scope.
- Theme and sidebar preferences live in browser storage (no server setting).
- The on-prem installer is rebuilt and released only after the owner approves the finished work.
