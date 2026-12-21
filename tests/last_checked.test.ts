import { describe, expect, it } from 'vitest';
import { formatCheckedOn } from '@/lib/last-checked';

describe('formatCheckedOn', () => {
  it('reads as a Boston calendar date', () => {
    // 02:00 UTC is still the evening before in Boston.
    expect(formatCheckedOn('2026-12-22T02:00:00+00:00')).toBe('Dec 21, 2026');
  });
});
