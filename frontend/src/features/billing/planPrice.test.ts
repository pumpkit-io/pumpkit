import { describe, expect, it } from 'vitest';
import type { Plan } from '@/services/billingService';
import { billingPeriod, isBilledEvery, savingPercent } from './planPrice';

const MONTHLY: Plan = {
  key: 'monthly',
  productName: 'Pro',
  amount: 1900,
  currency: 'eur',
  interval: 'month',
  intervalCount: 1,
};
const ANNUAL: Plan = { ...MONTHLY, key: 'annual', amount: 19000, interval: 'year' };

describe('savingPercent', () => {
  it('compares a year with twelve monthly payments, in whole percent', () => {
    expect(savingPercent(ANNUAL, MONTHLY)).toBe(17);
  });

  it('compares a Plan of several months with as many monthly payments', () => {
    expect(savingPercent({ ...MONTHLY, amount: 5130, intervalCount: 3 }, MONTHLY)).toBe(10);
  });

  it('is null when the Plan saves nothing', () => {
    expect(savingPercent(MONTHLY, MONTHLY)).toBeNull();
    expect(savingPercent({ ...ANNUAL, amount: 30000 }, MONTHLY)).toBeNull();
  });

  it('is null across currencies and for an interval not made of months', () => {
    expect(savingPercent({ ...ANNUAL, currency: 'usd' }, MONTHLY)).toBeNull();
    expect(savingPercent({ ...ANNUAL, interval: 'week' }, MONTHLY)).toBeNull();
  });
});

describe('billingPeriod', () => {
  it('names one interval alone and counts several', () => {
    expect(billingPeriod('month', 1)).toBe('month');
    expect(billingPeriod('month', 3)).toBe('3 months');
  });
});

describe('isBilledEvery', () => {
  it('holds only for a single interval of that kind', () => {
    expect(isBilledEvery(MONTHLY, 'month')).toBe(true);
    expect(isBilledEvery(MONTHLY, 'year')).toBe(false);
    expect(isBilledEvery({ ...MONTHLY, intervalCount: 3 }, 'month')).toBe(false);
  });
});
