import { describe, expect, it } from 'vitest';
import { initials } from './initials';

describe('initials', () => {
  it('takes the first and last word', () => {
    expect(initials('ada king lovelace')).toBe('AL');
  });

  it('takes one letter from a single word', () => {
    expect(initials(' ada ')).toBe('A');
  });

  it('falls back to a dot for a blank name', () => {
    expect(initials('  ')).toBe('•');
  });
});
