export const SECTIONS = [
  { key: 'overview', label: 'Overview' },
  { key: 'customers', label: 'Customers' },
  { key: 'network', label: 'Network' },
  { key: 'accounting', label: 'Accounting' },
  { key: 'messaging', label: 'Messaging' },
  { key: 'system', label: 'System' },
];

export const groupBySection = (items) => SECTIONS
  .map((section) => ({ section, items: items.filter((item) => item.section === section.key) }))
  .filter((group) => group.items.length > 0);
