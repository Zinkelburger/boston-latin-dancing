import { CHECKED_AT } from '@/lib/last-checked';

export const dynamic = 'force-static';

/** Read by scripts/check_freshness.py to see how old the deployed map is. */
export function GET() {
  return Response.json({ checkedAt: CHECKED_AT });
}
