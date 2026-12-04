const DAY_MS = 86400000;

export function daysLeft(expiryDateStr, today = new Date()) {
  if (!expiryDateStr) return null;
  const [year, month, day] = expiryDateStr.split('-').map(Number);
  // Compare calendar dates on a uniform timeline, independent of DST.
  return (Date.UTC(year, month - 1, day) - Date.UTC(today.getFullYear(), today.getMonth(), today.getDate())) / DAY_MS;
}

export function urgency(days) {
  if (days === null) return 'none';
  if (days < 0) return 'expired';
  if (days <= 3) return 'critical';
  if (days <= 7) return 'warning';
  return 'ok';
}

export function customerStatus(customer, today) {
  if (!customer.is_subscription_active) return 'cancelled';
  const days = daysLeft(customer.subscription_expiry_date, today);
  return days !== null && days < 0 ? 'expired' : 'active';
}
