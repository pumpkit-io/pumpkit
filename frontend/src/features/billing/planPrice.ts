import type { Plan } from '@/services/billingService';

export function isBilledEvery(plan: Plan, interval: 'month' | 'year'): boolean {
  return plan.interval === interval && plan.intervalCount === 1;
}

/** "month" or "3 months". */
export function intervalLabel(interval: string, count: number): string {
  return count === 1 ? interval : `${count} ${interval}s`;
}

function monthsIn(plan: Plan): number | null {
  if (plan.interval === 'month') return plan.intervalCount;
  if (plan.interval === 'year') return 12 * plan.intervalCount;
  return null;
}

/**
 * What `plan` saves over paying `monthly` for as long, in whole percent. Null when it saves
 * nothing or the two can't be compared.
 */
export function savingPercent(plan: Plan, monthly: Plan): number | null {
  const months = monthsIn(plan);
  if (months === null || plan.currency !== monthly.currency) return null;
  const percent = Math.round((1 - plan.amount / (monthly.amount * months)) * 100);
  return percent > 0 ? percent : null;
}
