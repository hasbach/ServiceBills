/* The scripts that upstream_list.py runs inside the portals' pages. They live
   in upstream_js/ because Python loads them; here they run against copies of the
   pages. What must never happen is a click on anything but a page control. */
import fs from 'fs';
import path from 'path';

const load = (name) => {
    const text = fs.readFileSync(path.join(process.cwd(), '..', 'upstream_js', name), 'utf8');
    // eslint-disable-next-line no-eval
    return (0, eval)(`(${text.replace(/^\s*\/\/.*\n/gm, '').trim()})`);
};

const usersPage = (pager) => {
    window.clicked = [];
    document.body.innerHTML = `
        <nav><a href="/users">List Users</a><a href="/services">Services</a><a href="#x">Next</a><a href="javascript:void(0)">Plans</a></nav>
        <main><table><thead><tr><th data-key="username">Username<input></th><th data-key="svc"><button>sort</button></th><th>Expiry</th></tr></thead>
        <tbody><tr><td>ali<span class="chip bg-warning"></span></td><td>10M  Home</td><td>2026-12-30</td><td><button class="renew">Next</button><button>2</button></td></tr></tbody></table>${pager}</main>`;
    document.querySelectorAll('button, a').forEach((b) => b.addEventListener('click', (e) => { e.preventDefault(); window.clicked.push(b); }));
};

describe('proradius_page.js', () => {
    const run = load('proradius_page.js');

    it('reads headings, rows and the status chip', () => {
        usersPage('<div class="pagination">Showing 1 to 10 of 1,250</div>');
        const got = run({ action: 'read', page: 1 });
        expect(got.headers).toEqual(['Username', 'svc', 'Expiry']);
        expect(got.rows[0].cells.slice(0, 3)).toEqual(['ali', '10M Home', '2026-12-30']);
        expect(got.rows[0].chip).toContain('bg-warning');
        expect(got.total).toBe(1250);
        expect(got.hasNext).toBe(false);
    });

    it('clicks only the wanted page number inside the pagination bar', () => {
        usersPage('<ul class="pagination"><li><button>1</button></li><li><button id="two">2</button></li></ul>');
        expect(run({ action: 'read', page: 1 }).hasNext).toBe(true);
        expect(run({ action: 'next', page: 2 })).toEqual({ clicked: true });
        expect(window.clicked.map((b) => b.id)).toEqual(['two']);
    });

    it('uses a next arrow, and stops when it is disabled', () => {
        usersPage('<div class="pager-pagination"><button aria-label="Next page" id="next"></button></div>');
        expect(run({ action: 'next', page: 2 }).clicked).toBe(true);
        expect(window.clicked.map((b) => b.id)).toEqual(['next']);
        usersPage('<div class="pager-pagination"><button aria-label="Next page" disabled></button></div>');
        expect(run({ action: 'next', page: 2 }).clicked).toBe(false);
    });

    it('never clicks a "Next" or "2" in a row or the menu', () => {
        usersPage('');
        expect(run({ action: 'read', page: 1 }).hasNext).toBe(false);
        expect(run({ action: 'next', page: 2 }).clicked).toBe(false);
        expect(window.clicked).toEqual([]);
    });

    it('says so when there is no table', () => {
        document.body.innerHTML = '<p>Maintenance</p>';
        expect(run({ action: 'read', page: 1 })).toEqual({ error: 'no_table' });
    });
});

describe('price_list.js', () => {
    const run = load('price_list.js');

    it('finds the plan list by its exact menu name, in order of preference', () => {
        usersPage('');
        expect(run({ action: 'link', names: ['list services', 'services'] })).toBe('http://localhost/services');
        expect(run({ action: 'link', names: ['plans', 'packages'] })).toBeNull();
    });

    it('returns every table as text', () => {
        document.body.innerHTML = '<table><thead><tr><th>Name</th><th>Price</th></tr></thead><tbody><tr><td> 10M </td><td>18 USD</td></tr></tbody></table>';
        expect(run({ action: 'read', names: [] })).toEqual([{ headers: ['Name', 'Price'], rows: [['10M', '18 USD']] }]);
    });
});

describe('krypton_page.js', () => {
    it('says so when the DataTable is not there', async () => {
        document.body.innerHTML = '<table id="example-1"></table>';
        expect(await load('krypton_page.js')({ page: 0, length: 100, timeoutMs: 50 })).toEqual({ error: 'no_table' });
    });
});
