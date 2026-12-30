# Upstream expiries and costs on the dashboard, and plan links

**Status (2026-12-30): the five real portals were looked at signed in, read only, and the page scripts were run on them by hand. The whole read, with the app's own login and headless browser, has only run on local copies of those pages.**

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
- No list shows the reseller's cost, so it is read elsewhere on the same portal (below).
- A failed read keeps the last good one and records the reason.
- Runs in the daily status-sync job (same opt-in switch) and from the button on the dashboard, always in the background.

## What the real portals show (2026-12-30)

| Portal | List | What a renewal costs the reseller |
|---|---|---|
| Classic Krypton (MYISP, Farah Net) | `#example-1`, 35 columns | Plans > List Plans, "Price", plus "F.Q. Price" when the subscriber's F-Q is ON |
| New Krypton app (Smart Networks) | `/dashboard/users/list`, React, Previous/Next pager | Plans > My Plans Summary, same columns |
| PROradius 4.29 (Terra), 5.25 (Northern) | `/users`; columns differ, `data-key` names don't | List Transactions: "Renew" amounts of the current month. The dashboard's "Renew forecast" fills one missing plan price per day |

- Checked against each portal's transaction report: the plan price is what left the balance. "Selling Price" is the reseller's own field and is never used.
- PROradius prices are kept between reads, because the transaction list starts empty every month.
- The page number buttons carry Tailwind classes with the word "disabled", and a page being loaded shows one "Loading..." row. Both broke the first version of the script and are in the tests now.

## The per-customer status sync is affected by the same changes, and is not changed here

`upstream_portal_krypton.py` looks for the old login form, so it can't open Smart's new app. `upstream_portal.py` reads the expiry from column 9, which neither PROradius version has now, and compares the whole first cell with the username, which fails on 4.29. A successful list read writes the same status and expiry for every listed customer, so the daily job recovers them; the "sync now" button on one customer does not.

## Later, not built

Month forecast and top-up reminders; margin per customer; recording a renewal's real cost by itself.
