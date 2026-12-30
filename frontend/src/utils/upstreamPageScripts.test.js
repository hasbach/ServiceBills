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

// The markup the real portals had on Dec 30, 2026, without anybody's data.
const watchClicks = () => {
    window.clicked = [];
    document.querySelectorAll('button, a, li').forEach((b) => b.addEventListener('click', () => window.clicked.push(b.getAttribute('aria-label') || b.textContent)));
};
const tailwind = 'flex data-[disabled=true]:text-default-300 data-[disabled=true]:pointer-events-none';
const pager = (active, last) => `<nav aria-label="pagination navigation" data-slot="base"><ul>
    <li role="button" class="${tailwind}" aria-label="previous page button" ${active === 1 ? 'aria-disabled="true"' : ''}></li><span data-slot="cursor">${active}</span>
    ${Array.from({ length: last }, (_, i) => `<li role="button" class="${tailwind}" aria-label="pagination item ${i + 1}">${i + 1}</li>`).join('')}
    <li role="button" class="${tailwind}" aria-label="next page button" ${active === last ? 'aria-disabled="true"' : ''}></li></ul></nav>`;

describe('proradius_page.js on the real layouts', () => {
    const run = load('proradius_page.js');

    it('reads version 4.29, where a cell holds more than its value', () => {
        document.body.innerHTML = `<main><div>Columns <b>7</b></div><div>Total:<b> 10</b></div><table><thead><tr><th data-key="username">User<input></th><th data-key="servicename">Service<input></th>
            <th data-key="expire_datetime">Expiry<input></th><th data-key="actions"></th></tr></thead><tbody><tr>
            <td data-key="u1@ispu1@ispusername"><button aria-label="Select u1@isp"><span aria-label="Online">M</span></button><span>u1@isp</span><span class="bg-green-100"><span></span>Expired</span></td>
            <td><span>Up to 12M 600GB</span><div></div><span>D:2.77 GB · T:27.9GB/600.0GB</span></td><td><span>12d left</span><span>2027-01-11 12:08</span></td><td><button>Renew</button></td></tr></tbody></table>${pager(1, 1)}</main>`;
        const got = run({ action: 'read', page: 1 });
        expect(got).toMatchObject({ loading: false, total: 10, hasNext: false, headers: ['Username', 'Service', 'Expiry', 'actions'] });
        expect(got.rows[0]).toEqual({ cells: ['u1@isp', 'Up to 12M 600GB', '2027-01-11 12:08', 'Renew'], chip: '', status: 'Expired' });
    });

    const northern = (body, active = 1) => {
        document.body.innerHTML = `<main><b>53</b> users<table><thead><tr><th data-key="username">Username</th><th data-key="servicename">Service</th><th data-key="expire_datetime">Expiry</th></tr></thead>
            <tbody>${body}</tbody></table>${pager(active, 6)}${pager(active, 6)}</main>`;
        watchClicks();
    };

    it('reads and pages version 5.25', () => {
        northern(`<tr><td data-key="u1u1username"><button></button><div class="bg-warning/20"><span><div>u1</div></span></div></td>
            <td><div>15Mupto20M</div><div>D:0.0 GB</div></td><td><div>2026-12-13 16:00</div></td></tr>`);
        const got = run({ action: 'read', page: 1 });
        expect(got).toMatchObject({ loading: false, total: 53, hasNext: true });
        expect(got.rows[0]).toMatchObject({ cells: ['u1', '15Mupto20M', '2026-12-13 16:00'], chip: 'bg-warning/20' });
        expect(run({ action: 'next', page: 2 }).clicked).toBe(true);
        expect(window.clicked).toEqual(['pagination item 2']);
        northern('', 6);
        expect(run({ action: 'next', page: 7 }).clicked).toBe(false);
    });

    it('waits for the rows instead of reading the "Loading..." row', () => {
        northern('<tr><td>Loading...</td><td></td></tr>');
        expect(run({ action: 'read', page: 2 })).toMatchObject({ loading: true, rows: [] });
        northern('<tr><td colspan="3">No data found</td></tr>');
        expect(run({ action: 'read', page: 1 })).toMatchObject({ loading: false, rows: [] });
    });
});

describe('krypton_new_page.js', () => {
    const run = load('krypton_new_page.js');
    const page = (showing, rows, last) => {
        document.body.innerHTML = `<div style="display:none"><p>Showing 1–25 / 141</p><button>Previous</button><button>Next</button></div>
            <table><thead><tr><th></th><th><div>Username</div></th><th><div>Expiry Date</div><span title="Drag to resize column"></span></th></tr></thead>
            <tbody>${rows}</tbody></table><div><p>${showing}</p><div><button>Previous</button><button>1</button><button ${last ? 'disabled' : ''}>Next</button></div></div>`;
        document.querySelectorAll('button').forEach((b, i) => { b.id = `b${i}`; });
        window.clicked = [];
        document.querySelectorAll('button').forEach((b) => b.addEventListener('click', () => window.clicked.push(b.closest('[style], tr') ? 'wrong' : b.textContent)));
    };
    const row = '<tr><td><button>Next</button></td><td>u1</td><td><span>Dec 30, 2026, 02:00 PM</span></td></tr>';

    it('reads the rows and presses only the list\'s own Next', () => {
        page('Showing 1 to 1 of 141 items', row, false);
        expect(run({ action: 'read' })).toEqual({ loading: false, headers: ['', 'Username', 'Expiry Date'], total: 141, hasNext: true,
            rows: [{ cells: ['Next', 'u1', 'Dec 30, 2026, 02:00 PM'] }] });
        expect(run({ action: 'next' }).clicked).toBe(true);
        expect(window.clicked).toEqual(['Next']);
    });

    it('is loading until every row it announces is there, and ends on the last page', () => {
        page('Showing 26 to 50 of 141 items', row, false);
        expect(run({ action: 'read' }).loading).toBe(true);
        page('Showing 141 to 141 of 141 items', row, true);
        expect(run({ action: 'read' })).toMatchObject({ loading: false, hasNext: false });
        expect(run({ action: 'next' }).clicked).toBe(false);
        page('', '', true);
        expect(run({ action: 'read' }).loading).toBe(true);
    });
});

describe('price_list.js', () => {
    const run = load('price_list.js');

    it('finds the plan list by its exact menu name, in order of preference', () => {
        usersPage('');
        expect(run({ action: 'link', names: ['list services', 'services'] })).toBe('http://localhost/services');
        expect(run({ action: 'link', names: ['plans', 'packages'] })).toBeNull();
    });

    it('answers what is on the page, and reads its text without scripts', () => {
        document.body.innerHTML = '<input name="login_username"><script>var x = 1;</script><h3>Renew forecast</h3><b>Today</b><i>0</i>';
        expect(run({ action: 'has', names: ['input[name="login_username"]'] })).toBe(true);
        expect(run({ action: 'has', names: ['#other'] })).toBe(false);
        expect(run({ action: 'text', names: [] })).toBe('Renew forecast Today 0');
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
