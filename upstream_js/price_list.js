// Runs on either portal (upstream_list.py). action 'link': the address of the
// portal's own plan list ("Services"), if its menu has one. action 'read': every
// table on the page as text. Reads only, clicks nothing.
({ action, names }) => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  if (action === 'link') {
    const links = Array.from(document.querySelectorAll('a[href]')).filter((a) => a.origin === window.location.origin
      && !/^javascript:/i.test(a.getAttribute('href')) && !a.getAttribute('href').startsWith('#'));
    for (const name of names) {
      const hit = links.find((a) => clean(a.textContent).toLowerCase() === name);
      if (hit) return hit.href;
    }
    return null;
  }
  return Array.from(document.querySelectorAll('table')).map((t) => ({
    headers: Array.from(t.querySelectorAll('thead th')).map((th) => {
      const copy = th.cloneNode(true);
      copy.querySelectorAll('input,select,button').forEach((n) => n.remove());
      return clean(copy.textContent);
    }),
    rows: Array.from(t.querySelectorAll('tbody tr')).map((tr) => Array.from(tr.querySelectorAll('td')).map((td) => clean(td.textContent))),
  }));
}
