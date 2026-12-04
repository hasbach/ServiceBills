import { customerStatus, daysLeft, urgency } from './customerStatus';

const today = new Date(2024, 2, 10, 23, 30);

test.each([[null, null], ['2024-03-09', -1], ['2024-03-10', 0], ['2024-03-11', 1]])(
  'counts local calendar days to %s', (expiry, expected) => {
    expect(daysLeft(expiry, today)).toBe(expected);
  }
);

test.each([[null, 'none'], [-1, 'expired'], [0, 'critical'], [3, 'critical'], [4, 'warning'], [7, 'warning'], [8, 'ok']])(
  'classifies urgency for %s days', (days, expected) => {
    expect(urgency(days)).toBe(expected);
  }
);

test.each([
  [false, '2024-03-09', 'cancelled'], [true, '2024-03-09', 'expired'],
  [true, '2024-03-10', 'active'], [true, null, 'active'],
])('classifies subscription with active=%s and expiry=%s', (active, expiry, expected) => {
  expect(customerStatus({ is_subscription_active: active, subscription_expiry_date: expiry }, today)).toBe(expected);
});
