// Runs on any portal page (upstream_list.py). Reads only, clicks nothing.
// 'link': the address of the portal's own plan list, if its menu has one.
// 'has': is one of these selectors on the page? 'text': the page's text.
// 'read': every table on the page as text.
({ action, names }) => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  if (action === 'has') return names.some((n) => document.querySelector(n) !== null);
  if (action === 'text') {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT,
      { acceptNode: (n) => (/^(SCRIPT|STYLE)$/.test(n.parentNode.nodeName) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT) });
    const out = [];
    while (walker.nextNode()) out.push(clean(walker.currentNode.nodeValue));
    return out.filter(Boolean).join(' ');
  }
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
