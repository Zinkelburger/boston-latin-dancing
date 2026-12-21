import lastChecked from '@/data/last-checked.json';

/** When every source was last checked; written by each publish. */
export const CHECKED_AT = lastChecked.checkedAt;

/**
 * "Dec 21, 2026", in Boston time. Always with the year: leaving it off "this
 * year" would make the prerendered page and the browser disagree in January.
 */
export function formatCheckedOn(iso: string): string {
  return new Date(iso).toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    timeZone: 'America/New_York',
  });
}
