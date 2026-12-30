// Runs inside the new Krypton app's /dashboard/users/list (upstream_list.py).
// action 'read': the visible rows. action 'next': the next page. The only thing
// it can ever click is the "Next" button beside "Showing 1 to 25 of 141 items".
({ action }) => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const table = document.querySelector('table');
  // The hidden phone layout has a pager of its own, worded "Showing 1-25 / 141".
  const counts = (e) => clean(e.textContent).match(/^Showing\s+([\d,]+)\s+to\s+([\d,]+)\s+of\s+([\d,]+)/i);
  const showing = Array.from(document.querySelectorAll('p, span, div')).find((e) => !e.children.length && counts(e));
  if (!table || !showing) return { loading: true, headers: [], rows: [], total: null, hasNext: false };
  const next = Array.from(showing.parentElement.querySelectorAll('button'))
    .find((b) => /^next$/i.test(clean(b.textContent)) && !b.disabled);
  if (action === 'next') {
    if (!next) return { clicked: false };
    next.click();
    return { clicked: true };
  }
  const [from, to, total] = counts(showing).slice(1).map((n) => Number(n.replace(/,/g, '')));
  const trs = total ? Array.from(table.querySelectorAll('tbody tr')) : [];
  return {
    loading: total > 0 && trs.length !== to - from + 1,
    headers: Array.from(table.querySelectorAll('thead th')).map((th) => clean(th.textContent)),
    rows: trs.map((tr) => ({
      cells: Array.from(tr.querySelectorAll('td')).map((td) => clean(td.textContent)),
    })),
    total,
    hasNext: Boolean(next),
  };
}
