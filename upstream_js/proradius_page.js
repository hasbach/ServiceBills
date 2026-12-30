// Runs inside a PROradius portal's /users page (upstream_list.py).
// action 'read': returns the visible rows. action 'next': opens page `page` of
// the list. The only thing it can ever click is a page number or a "next" arrow
// inside a pagination bar -- never anything in a row, a menu or a dialog.
({ action, page }) => {
  const table = document.querySelector('table');
  if (!table) return { error: 'no_table' };
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const bars = Array.from(document.querySelectorAll('[class*="pagination" i], [aria-label*="pagination" i], [data-slot*="pagination" i]'))
    .filter((b) => !b.contains(table) && !table.contains(b) && !b.closest('[role="dialog"]'));
  const control = (wanted) => {
    const buttons = bars.flatMap((b) => Array.from(b.querySelectorAll('button, a, li, [role="button"]')))
      .filter((b) => !b.disabled && b.getAttribute('aria-disabled') !== 'true'
        && !/\bdisabled\b/.test(b.className || '') && !b.closest('.disabled'));
    const innermost = buttons.filter((b) => !buttons.some((o) => o !== b && b.contains(o)));
    const isNext = (b) => [b.getAttribute('aria-label'), b.title, b.textContent]
      .some((t) => /^(next|next page|go to next page|›|»|>|→)$/i.test(clean(t)));
    return innermost.find((b) => clean(b.textContent) === String(wanted)) || innermost.find(isNext) || null;
  };
  if (action === 'next') {
    const button = control(page);
    if (!button) return { clicked: false };
    button.click();
    return { clicked: true };
  }
  const headers = Array.from(table.querySelectorAll('thead th')).map((th) => {
    const copy = th.cloneNode(true);
    copy.querySelectorAll('input,select,button').forEach((n) => n.remove());
    return clean(copy.textContent) || th.getAttribute('data-key') || '';
  });
  const rows = Array.from(table.querySelectorAll('tbody tr')).map((tr) => {
    const cells = Array.from(tr.querySelectorAll('td'));
    const chip = cells[0] && cells[0].querySelector('[class*="bg-success"], [class*="bg-warning"], [class*="bg-danger"]');
    return { cells: cells.map((td) => clean(td.textContent)), chip: chip ? String(chip.getAttribute('class') || '') : '' };
  });
  const near = bars.map((b) => clean(b.textContent)).concat(clean((table.closest('main, section, .card, body') || document.body).textContent));
  let total = null;
  for (const text of near) {
    const m = text.match(/\b\d[\d,]*\s*(?:-|–|to)\s*\d[\d,]*\s+of\s+(\d[\d,]*)/i);
    if (m) { total = Number(m[1].replace(/,/g, '')); break; }
  }
  return { headers, rows, total, hasNext: Boolean(control(page + 1)) };
}
