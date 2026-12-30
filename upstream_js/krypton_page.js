// Runs inside a Krypton portal's subscriber page (upstream_list.py). Reads one
// page of the list through the table's own DataTables API. Draws only: it never
// clicks anything, so it can't renew, block or change a subscriber.
async ({ page, length, timeoutMs }) => {
  const el = document.querySelector('#example-1');
  const jq = window.jQuery;
  if (!el || !jq || !jq.fn || !jq.fn.dataTable || !jq.fn.dataTable.isDataTable(el)) return { error: 'no_table' };
  const table = jq(el).DataTable();
  const toText = (html) => {
    if (html === null || html === undefined) return '';
    const doc = new DOMParser().parseFromString('<body>' + String(html) + '</body>', 'text/html');
    return doc.body.textContent.replace(/\s+/g, ' ').trim();
  };
  const label = (th) => {
    const own = Array.from(th.childNodes).filter((n) => n.nodeType === 3).map((n) => n.textContent).join(' ').trim();
    if (own) return own.replace(/\s+/g, ' ');
    const copy = th.cloneNode(true);
    copy.querySelectorAll('input,select,button').forEach((n) => n.remove());
    return copy.textContent.replace(/\s+/g, ' ').trim();
  };
  const drawn = await new Promise((resolve) => {
    const timer = setTimeout(() => { jq(el).off('draw.dt.sbread'); resolve(false); }, timeoutMs);
    jq(el).one('draw.dt.sbread', () => { clearTimeout(timer); resolve(true); });
    if (page === 0) table.search('').columns().search('').page.len(length).page(0).draw();
    else table.page(page).draw('page');
  });
  if (!drawn) return { error: 'timeout' };
  const info = table.page.info();
  if (info.page !== page && page !== 0) return { error: 'wrong_page' };
  const headers = table.columns().header().toArray().map(label);
  const rows = table.rows({ page: 'current' }).indexes().toArray().map((r) =>
    headers.map((_, c) => toText(table.cell(r, c).render('display'))));
  return { headers, rows, total: info.recordsDisplay, pages: info.pages };
}
