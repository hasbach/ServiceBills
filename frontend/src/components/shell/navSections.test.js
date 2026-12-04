import { groupBySection, SECTIONS } from './navSections';

test('groups items in section order, preserves item order and skips empty sections', () => {
  expect(SECTIONS.map(section => section.label)).toEqual(['Overview', 'Customers', 'Network', 'Accounting', 'Messaging', 'System']);
  const tree = { key: 'network-tree', section: 'network' };
  const reports = { key: 'reports', section: 'overview' };
  const dashboard = { key: 'dashboard', section: 'overview' };
  expect(groupBySection([tree, reports, dashboard])).toEqual([
    { section: { key: 'overview', label: 'Overview' }, items: [reports, dashboard] },
    { section: { key: 'network', label: 'Network' }, items: [tree] },
  ]);
  expect(groupBySection([])).toEqual([]);
});
