# Upstream expiries and costs on the dashboard, and plan links

**Status (2026-12-30): built and tested on local copies of the portal pages. Not yet run against a real portal.**

## What it answers

For admin and finance (this app's "manager" role): per upstream, how many users expire today and tomorrow, what renewing them costs, both days together, and all active users. The figures come from the upstream's own page where possible.

## Where each figure comes from

| Figure | First choice | Fallback |
|---|---|---|
| Users and expiry | the upstream's list, read in the last 26 hours | ServiceBills customers linked to that upstream (expiry from the daily status check when fresh, else the billing expiry) |
| Cost | the subscriber's price on the page, its upstream plan's price, or the price of the upstream plan its ServiceBills plan is linked to | `cost_override`, then the plan's typed `cost`, then the typed cost of the linked ServiceBills plan |

- A user with no cost anywhere is counted and shown as "no cost", never as $0.
- Costs convert to the reporting currency with the tenant's exchange rates. No rate: left out of the total, and the screen says so.
- "Today" is the business's own day. A portal's expiry is taken as its page shows it.
- It is a forecast: it writes no payment, balance or ledger entry. Profit reports still count top-ups only, so nothing is counted twice.

## Reading (`upstream_list.py`, `upstream_js/`)

- One login, whole list. Reads only: Krypton through the DataTables API (no clicks); PROradius by the page controls in its pagination bar.
- Columns are found by heading. What the reseller pays is preferred over a bare "Price"; a retail heading ("User Price") is never chosen automatically. The owner can pick the column in "Link plans".
- PROradius' list has no price column, so its own plan list ("Services") is tried.
- A failed read keeps the last good one and records the reason.
- Runs in the daily status-sync job (same opt-in switch) and from the button on the dashboard, always in the background.

## Not confirmed on a real portal

Krypton's plan and cost column names; PROradius' pagination markup and the contents of its Services page; whether either shows the reseller's price outside the Renew window. If PROradius' list can't be paged, the customers ServiceBills knows are looked up one by one, as the status sync does.

## Later, not built

Month forecast and top-up reminders; margin per customer; recording a renewal's real cost by itself.
