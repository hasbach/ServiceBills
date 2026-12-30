// Runs inside a PROradius portal's /users and /transactions/list (upstream_list.py).
// Columns and layout differ between versions (4.29 and 5.25 seen); the headings'
// data-key names are the same on both.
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
      // The class exactly: Tailwind's "data-[disabled=true]:..." is on every page number.
      .filter((b) => !b.disabled && b.getAttribute('aria-disabled') !== 'true' && !b.closest('.disabled'));
    const innermost = buttons.filter((b) => !buttons.some((o) => o !== b && b.contains(o)));
    const isNext = (b) => [b.getAttribute('aria-label'), b.title, b.textContent]
      .some((t) => /^(next|next page|next page button|go to next page|›|»|>|→)$/i.test(clean(t)));
    return innermost.find((b) => clean(b.textContent) === String(wanted)) || innermost.find(isNext) || null;
  };
  if (action === 'next') {
    const button = control(page);
    if (!button) return { clicked: false };
    button.click();
    return { clicked: true };
  }
  const keys = Array.from(table.querySelectorAll('thead th')).map((th) => th.getAttribute('data-key') || '');
  const headers = Array.from(table.querySelectorAll('thead th')).map((th) => {
    if (th.getAttribute('data-key') === 'username') return 'Username'; // 4.29 says "User"
    const copy = th.cloneNode(true);
    copy.querySelectorAll('input,select,button').forEach((n) => n.remove());
    return clean(copy.textContent) || th.getAttribute('data-key') || '';
  });
  const texts = (el) => {
    const out = [];
    const walk = (n) => (n.nodeType === 3 ? out.push(clean(n.nodeValue)) : n.childNodes.forEach(walk));
    walk(el);
    return out.filter(Boolean);
  };
  // One cell can hold more than the value: an avatar and a status by the name,
  // the used traffic under the plan, "12d left" over the date.
  const value = (td, key) => {
    const parts = texts(td);
    if (key === 'username') {
      const own = (td.getAttribute('data-key') || '').replace(/username$/, '');
      const name = own.slice(0, own.length / 2);
      return name && name + name === own && parts.includes(name) ? name : clean(td.textContent);
    }
    if (key === 'expire_datetime') return parts.find((t) => /\d{4}-\d\d-\d\d|\d\d?[/.-]\d\d?[/.-]\d{2,4}/.test(t)) || clean(td.textContent);
    return ['servicename', 'type', 'amount'].includes(key) ? parts[0] || '' : clean(td.textContent);
  };
  // While a page loads, and when there is nothing to show, the table holds one
  // placeholder row instead of rows with every column.
  const trs = Array.from(table.querySelectorAll('tbody tr'));
  const placeholder = trs.some((tr) => tr.querySelectorAll('td').length < headers.length);
  const loading = !trs.length || (placeholder && !/\bno (data|results?|users?|records?|rows)\b/i.test(trs[0].textContent));
  const rows = (placeholder ? [] : trs).map((tr) => {
    const cells = Array.from(tr.querySelectorAll('td'));
    const chip = cells[0] && cells[0].querySelector('[class*="bg-success"], [class*="bg-warning"], [class*="bg-danger"]');
    const status = cells[0] && texts(cells[0]).find((t) => /^(online|offline|inactive|expired|punished)$/i.test(t));
    return { cells: cells.map((td, i) => value(td, keys[i])), chip: chip ? String(chip.getAttribute('class') || '') : '', status: status || '' };
  });
  const near = bars.concat(table.closest('main, section, .card, body') || document.body).map((el) => texts(el).join(' '));
  let total = null;
  for (const text of near) {
    const m = text.match(/\b\d[\d,]*\s*(?:-|–|to)\s*\d[\d,]*\s+of\s+(\d[\d,]*)/i)
      || text.match(/\bTotal:\s*(\d[\d,]*)/) || text.match(/\b(\d[\d,]*)\s+users\b/);
    if (m) { total = Number(m[1].replace(/,/g, '')); break; }
  }
  return { loading, headers, rows, total, hasNext: Boolean(control(page + 1)) };
}
