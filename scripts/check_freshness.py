#!/usr/bin/env python3
"""Fail when the map has gone stale, so GitHub emails about it.

Run daily by .github/workflows/freshness.yml, away from the laptop that runs
the weekly review. The review's own alarm is a popup and a tray icon on that
laptop, and from 2026-11-26 to 2026-12-21 nobody noticed them: four weeks in a
row went unpublished.

Two things can be old:
  the repo   data/last-checked.json: no review has published lately
  the site   /last-checked.json: a review published but the deploy did not land
The site is asked politely; if it will not answer a datacenter, that alone is
no proof of anything and only prints a note.

Exit codes: 0 fresh, 1 stale.
"""

import argparse
import json
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
LAST_CHECKED = ROOT / "data" / "last-checked.json"
SITE_URL = "https://bostonsalsa.org/last-checked.json"

# The review is weekly, so eight days means one was missed.
MAX_AGE_DAYS = 8
# A push is live within minutes; a day leaves room for a slow build.
DEPLOY_GRACE = timedelta(days=1)


def _parse(text: str) -> datetime:
    checked = datetime.fromisoformat(json.loads(text)["checkedAt"])
    if checked.tzinfo is None:
        raise ValueError("checkedAt has no timezone")
    return checked


def problems(repo_text: str, site_text: Optional[str], now: datetime,
             max_age_days: int = MAX_AGE_DAYS) -> list[str]:
    """What is stale, in words worth reading in an email. Empty when fresh."""
    found = []
    repo = _parse(repo_text)
    age = now - repo
    if age > timedelta(days=max_age_days):
        found.append(
            f"No weekly review has published for {age.days} days (sources last checked "
            f"{repo:%a %b %-d}). On the laptop, open automation/logs/last-agent-summary.md "
            "for the reason, then run automation/claude_review.sh.")
    if site_text is not None:
        try:
            site = _parse(site_text)
        except (ValueError, KeyError, TypeError):
            found.append("bostonsalsa.org/last-checked.json is not readable; check the last deploy.")
        else:
            if site < repo and now - repo > DEPLOY_GRACE:
                found.append(
                    f"The site still shows listings checked {site:%a %b %-d}, but the repo has "
                    f"{repo:%a %b %-d}. The Cloudflare build probably failed; check its dashboard.")
    return found


def fetch_site(url: str = SITE_URL, opener: Callable = urllib.request.urlopen) -> Optional[str]:
    request = urllib.request.Request(url, headers={"User-Agent": "freshness-check"})
    try:
        with opener(request, timeout=30) as response:
            return response.read().decode("utf-8")
    except OSError as exc:  # URLError and timeouts are OSErrors
        print(f"note: could not read {url} ({exc}); checked the repo only")
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-age-days", type=int, default=MAX_AGE_DAYS)
    ap.add_argument("--skip-site", action="store_true", help="only check the repo's own date")
    args = ap.parse_args()
    found = problems(LAST_CHECKED.read_text(encoding="utf-8"),
                     None if args.skip_site else fetch_site(),
                     datetime.now(timezone.utc), args.max_age_days)
    for line in found:
        print(f"::error title=The map is out of date::{line}")
    if not found:
        print("The map is up to date.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
