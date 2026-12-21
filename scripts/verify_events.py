#!/usr/bin/env python3
"""
Event verification engine.

Checks each event's source URL to confirm details (date, location, status)
are still accurate. Produces a structured report for human review.

Verification strategies by URL type:
  1. Direct organizer site  -- HTTP fetch + JSON-LD / text extraction
  2. Facebook event URL     -- og-scraper fetch, date read from the preview
  3. Facebook page URL      -- needs browser MCP (flagged for agent)
  4. Instagram / social     -- the link guard reads the post; unverifiable if it cannot
  5. No URL                 -- flagged for web search

Facebook event pages carry no JSON-LD, but their link preview states the
date outright ("Event in Cambridge, MA by Liz Lister on Saturday, August 15
2026"), and asking as `facebookexternalhit/1.1` is what makes it readable at
all — see scripts/link_meta.py. Before that these short-circuited to
needs_browser, a status nothing ever drained, so a Facebook-linked event was
never actually checked.

Usage:
    python3 scripts/verify_events.py                # verify all active events
    python3 scripts/verify_events.py --id <id>      # verify one event
    python3 scripts/verify_events.py --stale-days 7  # only events not verified in 7+ days
"""

import hashlib
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from atomic_io import read_json, write_json
from link_guard import check_link_for_event
from link_meta import link_meta, looks_like_render_timestamp
from scraper_utils import DEV_UA, publishes_without_link
from event_store import load_active, save_active, store_lock
from event_store.paths import EVENTS_DIR
from event_store.storage import append_changelog
from recurrence_utils import NY_TZ, parse_date


def _ny_calendar_day(iso_str: str) -> Optional[str]:
    """Return the Boston calendar day (YYYY-MM-DD) for an ISO datetime/date string."""
    if not iso_str:
        return None
    dt = parse_date(iso_str)
    if dt is None:
        try:
            dt = datetime.fromisoformat(iso_str[:10])
        except (ValueError, TypeError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=NY_TZ)
    return dt.astimezone(NY_TZ).date().isoformat()

REPORT_PATH = EVENTS_DIR / "verification-report.json"
# The honest identity (with a contact address) — the same one the scrapers use.
UA = {"User-Agent": DEV_UA}

# A series' own page showing a night this long ago, and nothing since, is what
# an ended or out-of-season series looks like from here. A calendar entry that
# repeats forever keeps projecting it: "Egleston Park Summer Social" was listed
# for Dec 20 in an outdoor garden while the organizer's last page was Sep 20
# (2026-11-23). The age of the page is the only thing we can see, so it becomes
# a question for the weekly review rather than a verdict.
SERIES_PAGE_STALE_DAYS = 45
# How long a reviewer's "checked, still running" stands before the page's age
# is questioned again.
SERIES_RUNNING_VALID_DAYS = 30


def stale_series_page(event: dict, page_day: Optional[str],
                      now: Optional[datetime] = None) -> Optional[tuple[str, str]]:
    """(note, next listed occurrence) when a recurring series' own page is for
    a night long past while we still list upcoming nights; None otherwise."""
    if not page_day or not (event.get("recurring") or event.get("recurrences")):
        return None
    now = now or datetime.now(timezone.utc)
    try:
        page_date = datetime.fromisoformat(page_day[:10]).date()
    except ValueError:
        return None
    today = now.astimezone(NY_TZ).date()
    age = (today - page_date).days
    if age <= SERIES_PAGE_STALE_DAYS:
        return None
    checked = parse_date(event.get("_series_running_checked_at") or "")
    if checked is not None:
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=NY_TZ)
        if now - checked <= timedelta(days=SERIES_RUNNING_VALID_DAYS):
            return None
    upcoming = sorted(
        raw for raw in [event.get("startDate", "")] + list(event.get("recurrences") or [])
        if (_ny_calendar_day(raw) or "") >= today.isoformat()
    )
    if not upcoming:
        return None
    return (f"series page is for {page_date.isoformat()}, {age} days ago, and shows nothing "
            f"newer; we list it next on {_ny_calendar_day(upcoming[0])}", upcoming[0])


ATTESTATION_STATUSES = {
    "confirmed",
    "cancelled",
    "page_gone",
    "date_mismatch",
    "location_mismatch",
    "needs_review",
}
_FINGERPRINT_FIELDS = (
    "id",
    "startDate",
    "endDate",
    "location",
    "url",
    "urls",
    "recurrences",
)


def event_fingerprint(event: dict) -> str:
    """Fingerprint externally verifiable facts, excluding mutable metadata."""
    payload = {key: event.get(key) for key in _FINGERPRINT_FIELDS}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _fresh_attestation(event: dict) -> Optional[dict]:
    attestation = event.get("_verification_attestation")
    if not isinstance(attestation, dict):
        return None
    if attestation.get("fingerprint") != event_fingerprint(event):
        return None
    try:
        expires_at = datetime.fromisoformat(attestation["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if expires_at.tzinfo is None or expires_at <= datetime.now(timezone.utc):
        return None
    return attestation


def attest_event(
    event_id: str,
    source_url: str,
    status: str = "confirmed",
    notes: str = "",
    observed_start: Optional[str] = None,
    observed_end: Optional[str] = None,
    observed_location: Optional[str] = None,
    valid_days: int = 7,
) -> dict:
    """Record a time-limited browser verification tied to current event facts."""
    parsed_url = urlparse(source_url or "")
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return {"status": "invalid", "problems": ["source_url must be an http(s) URL"]}
    if status not in ATTESTATION_STATUSES:
        return {
            "status": "invalid",
            "problems": [f"status must be one of {', '.join(sorted(ATTESTATION_STATUSES))}"],
        }
    if not isinstance(valid_days, int) or isinstance(valid_days, bool) or not 1 <= valid_days <= 30:
        return {"status": "invalid", "problems": ["valid_days must be an integer from 1 to 30"]}
    if not isinstance(notes, str):
        return {"status": "invalid", "problems": ["notes must be a string"]}
    if observed_location is not None and not isinstance(observed_location, str):
        return {"status": "invalid", "problems": ["observed_location must be a string"]}
    for label, value in (("observed_start", observed_start), ("observed_end", observed_end)):
        if value is not None and (not isinstance(value, str) or _ny_calendar_day(value) is None):
            return {"status": "invalid", "problems": [f"{label} must be an ISO date or datetime"]}

    with store_lock():
        active = load_active()
        event = next((candidate for candidate in active if candidate.get("id") == event_id), None)
        if event is None:
            return {"status": "not_found", "message": f"No active event with id '{event_id}'"}

        now = datetime.now(timezone.utc)
        attestation = {
            "attested_at": now.isoformat(),
            "expires_at": (now + timedelta(days=valid_days)).isoformat(),
            "source_url": source_url,
            "status": status,
            "notes": notes,
            "observed_start": observed_start,
            "observed_end": observed_end,
            "observed_location": observed_location,
            "fingerprint": event_fingerprint(event),
        }
        event["_verification_attestation"] = attestation
        event["_verified_at"] = attestation["attested_at"]
        event["_verified_status"] = status
        event["_verified_notes"] = notes
        event["_verification_url"] = source_url
        save_active(active)

        entry = {
            "event_id": event_id,
            "event_name": event.get("name", ""),
            "status": status,
            "notes": notes,
            "source_url": source_url,
            "our_date": _ny_calendar_day(event.get("startDate", "")),
            "source_date": _ny_calendar_day(observed_start or ""),
            "our_location": event.get("location", ""),
            "source_location": observed_location or "",
            "verified_at": attestation["attested_at"],
            "expires_at": attestation["expires_at"],
            "method": "browser_attestation",
        }
        report = read_json(REPORT_PATH, default=[])
        if not isinstance(report, list):
            report = []
        report = [row for row in report if row.get("event_id") != event_id]
        report.append(entry)
        write_json(REPORT_PATH, report)
        append_changelog("verify_attest", event_id, f"{status}: {source_url}")
        return {"status": "attested", "event_id": event_id, "attestation": attestation, "report": entry}


# ── URL classification ────────────────────────────────────────────────

def classify_url(url: Optional[str]) -> str:
    """Classify a URL into a verification strategy type."""
    if not url:
        return "no_url"
    lower = url.lower()
    parsed = urlparse(lower)
    host = parsed.hostname or ""

    if "facebook.com" in host or "fb.com" in host:
        if "/events/" in lower or "/events?" in lower:
            return "facebook_event"
        return "facebook_page"
    if "instagram.com" in host:
        return "instagram"
    if "eventbrite.com" in host:
        return "eventbrite"
    if host in ("twitter.com", "x.com", "www.twitter.com", "www.x.com"):
        return "social"
    return "direct"


# ── Strategy 1: Direct website fetch ─────────────────────────────────

_JSONLD_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S
)

_CANCELLED_PATTERNS = [
    re.compile(r"\b(cancel+ed|postponed|rescheduled)\b", re.I),
]

# Policy boilerplate like "all concerts will be canceled in the event of
# inclement weather" (boston.gov) is not a cancellation notice.
_CONDITIONAL_CONTEXT = re.compile(
    r"(in the event of|in case of|\bif\b|will be|may be|weather|rain)", re.I
)


def _cancellation_mention(html: str) -> Optional[re.Match]:
    """Find a cancellation mention that isn't conditional/policy phrasing."""
    for pat in _CANCELLED_PATTERNS:
        for m in pat.finditer(html[:5000]):
            prefix = html[max(0, m.start() - 80):m.start()]
            if _CONDITIONAL_CONTEXT.search(prefix):
                continue
            return m
    return None


def _extract_jsonld_events(html: str) -> list[dict]:
    events = []
    for m in _JSONLD_RE.finditer(html):
        try:
            data = json.loads(m.group(1))
            items = data if isinstance(data, list) else [data]
            for item in items:
                if item.get("@type") in ("Event", "SocialEvent", "DanceEvent"):
                    events.append(item)
        except (json.JSONDecodeError, TypeError):
            pass
    return events


def _location_from_jsonld(event_ld: dict) -> Optional[str]:
    loc = event_ld.get("location", {})
    if isinstance(loc, str):
        return loc
    if isinstance(loc, dict):
        name = loc.get("name", "")
        addr = loc.get("address", "")
        if isinstance(addr, dict):
            addr = addr.get("streetAddress", "")
        parts = [p for p in [name, addr] if p]
        return ", ".join(parts) if parts else None
    return None


FETCH_ATTEMPTS = 3


def _get_with_retry(url: str, pause: float = 3.0) -> requests.Response:
    """GET, retrying connection errors and timeouts (not HTTP errors)."""
    for attempt in range(1, FETCH_ATTEMPTS):
        try:
            return requests.get(url, headers=UA, timeout=15, allow_redirects=True)
        except (requests.ConnectionError, requests.Timeout):
            time.sleep(pause * attempt)
    return requests.get(url, headers=UA, timeout=15, allow_redirects=True)


def verify_direct(event: dict, url: str) -> dict:
    """Fetch a direct URL and compare against event data."""
    result = {
        "event_id": event["id"],
        "event_name": event["name"],
        "url_type": "direct",
        "source_url": url,
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        resp = _get_with_retry(url)
    except requests.RequestException as e:
        # A reset or timeout says nothing about the page. Calling it page_gone
        # asked "cancelled?" about Kiz Thursday (2026-10-07) and blocked the
        # publish over one dropped connection.
        result["status"] = "unreachable"
        result["notes"] = f"Request failed after {FETCH_ATTEMPTS} tries: {e}"
        return result

    if resp.status_code == 404:
        result["status"] = "page_gone"
        result["notes"] = f"HTTP 404"
        return result
    if resp.status_code >= 400:
        result["status"] = "page_gone"
        result["notes"] = f"HTTP {resp.status_code}"
        return result

    html = resp.text

    ld_events = _extract_jsonld_events(html)
    ld_status = ld_events[0].get("eventStatus", "") if ld_events else ""

    # JSON-LD eventStatus is authoritative; only fall back to scanning the
    # page text when the structured data doesn't declare a status.
    if ld_status == "https://schema.org/EventCancelled":
        result["status"] = "cancelled"
        result["notes"] = "JSON-LD eventStatus = EventCancelled"
        return result
    if ld_status != "https://schema.org/EventScheduled":
        m = _cancellation_mention(html)
        if m:
            result["status"] = "needs_review"
            result["notes"] = f"Page contains '{m.group(0)}' — may be cancelled or rescheduled"
            return result

    if ld_events:
        ld = ld_events[0]
        source_loc = _location_from_jsonld(ld)
        source_start = ld.get("startDate", "")

        issues = []
        notes = []

        # Date check — highest-stakes field: a wrong day sends people to an empty
        # room. Skip recurring series (JSON-LD carries one occurrence; our stored
        # startDate is the first of many, so a diff there is expected, not wrong).
        our_start = event.get("startDate", "")
        # Some calendars stamp the page's render clock into startDate rather
        # than the event's — boston.gov does, and the seconds tick between
        # fetches. A date_mismatch is acted on as "the source wins", so
        # believing it would rewrite a correct date to today's.
        if looks_like_render_timestamp(source_start):
            source_start = ""
            notes.append("source startDate is the page's render clock — ignored")
        date_checked = False
        if source_start and our_start and not event.get("recurrences") and not event.get("recurring"):
            src_day = _ny_calendar_day(source_start)
            our_day = _ny_calendar_day(our_start)
            date_checked = bool(src_day and our_day)
            if src_day and our_day and src_day != our_day:
                result["source_date"] = source_start
                result["our_date"] = our_start
                issues.append("date_mismatch")
                notes.append(f"date: source {src_day} vs our {our_day}")

        if source_loc:
            result["source_location"] = source_loc
            result["our_location"] = event.get("location", "")
            our_loc_lower = event.get("location", "").lower()
            src_loc_lower = source_loc.lower()
            if our_loc_lower and src_loc_lower:
                if our_loc_lower not in src_loc_lower and src_loc_lower not in our_loc_lower:
                    our_words = set(our_loc_lower.split()) - {"the", "at", "in"}
                    src_words = set(src_loc_lower.split()) - {"the", "at", "in"}
                    if our_words and src_words:
                        overlap = our_words & src_words
                        if len(overlap) < max(1, min(len(our_words), len(src_words)) * 0.3):
                            issues.append("location_mismatch")
                            notes.append(f"location: source '{source_loc}' vs our '{event.get('location', '')}'")

        stale = stale_series_page(event, _ny_calendar_day(source_start) if source_start else None)
        if stale:
            result["source_date"] = source_start
            result["our_date"] = stale[1]
            issues.append("series_page_stale")
            notes.append(stale[0])

        if issues:
            # date_mismatch is the higher-stakes signal — surface it first.
            issues.sort(key=lambda s: 0 if s == "date_mismatch" else 1)
            result["status"] = issues[0]
            result["notes"] = "; ".join(notes)
        else:
            # Say what was actually checked. Claiming "date + location" when
            # the date was discarded as a render clock, or when the source
            # published no date at all, reads as a stronger confirmation than
            # we earned — and a reviewer trusts it.
            checked = [f for f, present in
                       (("date", date_checked), ("location", bool(source_loc))) if present]
            if checked:
                result["status"] = "confirmed"
                result["notes"] = "; ".join(
                    notes + [f"JSON-LD matches ({' + '.join(checked)} checked)"])
            elif ld_status == "https://schema.org/EventScheduled":
                # Nothing comparable was published, but the source does state
                # outright that the event is still on — worth more than a page
                # that merely loaded.
                result["status"] = "confirmed"
                result["notes"] = "; ".join(
                    notes + ["JSON-LD says the event is scheduled; "
                             "no date or location published to compare"])
            else:
                result["status"] = "reachable_only"
                result["notes"] = "; ".join(
                    notes + ["JSON-LD found but it published nothing to check"])
        return result

    # A reachable page with no structured data proves the URL is live but confirms
    # nothing about date or location — do not call that "confirmed".
    result["status"] = "reachable_only"
    result["notes"] = "Page accessible, no JSON-LD found — date/location NOT verified"
    return result


def verify_eventbrite(event: dict, url: str) -> dict:
    """Eventbrite pages have good JSON-LD — use the direct strategy."""
    return verify_direct(event, url)


# ── Strategies that need browser MCP ─────────────────────────────────

def verify_facebook_event(event: dict, url: str) -> dict:
    """Verify a Facebook event against its own link preview.

    This used to short-circuit to needs_browser, a status nothing ever drained,
    so every Facebook-linked event went permanently unchecked. Facebook ships
    no JSON-LD, but asked as its own og-scraper it states the facts in the
    preview sentence — "Event in Cambridge, MA by Liz Lister on Saturday,
    August 15 2026" — which is enough to check the date, the field where being
    wrong sends people to an empty room.
    """
    result = {
        "event_id": event["id"],
        "event_name": event["name"],
        "url_type": "facebook_event",
        "source_url": url,
        "our_location": event.get("location", ""),
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }

    meta = link_meta(url)
    status = meta["status"]

    if status == 404:
        result["status"] = "page_gone"
        result["notes"] = "HTTP 404"
        return result
    if status is None or status >= 500 or status in (401, 403, 429):
        result["status"] = "needs_browser"
        result["notes"] = f"Facebook would not answer ({meta['error'] or f'HTTP {status}'})"
        return result
    if not meta["og_title"]:
        # A live event always previews with a title; its absence is the same
        # signal a deleted post gives.
        result["status"] = "page_gone"
        result["notes"] = "No preview metadata — event appears deleted"
        return result

    details = meta.get("facebook_event")
    if not details:
        result["status"] = "reachable_only"
        result["notes"] = f"Event page live ('{meta['og_title'][:60]}'), but the preview carried no date"
        return result

    result["source_date"] = details["date"]
    result["our_date"] = event.get("startDate", "")
    if details["location"]:
        result["source_location"] = details["location"]

    # Recurring series carry one occurrence upstream against many of ours, so a
    # difference there is expected rather than wrong.
    our_day = _ny_calendar_day(event.get("startDate", ""))
    if our_day and not event.get("recurring") and not event.get("recurrences"):
        if details["date"] != our_day:
            result["status"] = "date_mismatch"
            result["notes"] = (f"date: source {details['date']} ({details['weekday']}) "
                               f"vs our {our_day}")
            return result
        result["status"] = "confirmed"
        result["notes"] = (f"Facebook preview matches (date checked); "
                           f"by {details['organizer']}")
        return result

    stale = stale_series_page(event, details["date"])
    if stale:
        result["status"] = "series_page_stale"
        result["notes"] = stale[0]
        result["our_date"] = stale[1]
        return result
    result["status"] = "reachable_only"
    result["notes"] = (f"Event page live, upstream date {details['date']} — recurring series, "
                       f"not compared against our first occurrence")
    return result


def verify_facebook_page(event: dict, url: str) -> dict:
    """A Facebook post, video or page, checked like any link we attach.

    Organizers often announce a night in a post or video rather than an Event
    (Noise Boston's PKL Halloween party, 2026-10-06): its preview text carries
    the name, date and venue. The link guard that accepted the link at attach
    time decides here too; only a page it cannot read needs a browser.
    """
    result = {
        "event_id": event["id"],
        "event_name": event["name"],
        "url_type": "facebook_page",
        "source_url": url,
        "status": "needs_browser",
        "notes": "Facebook page — agent should check Events tab for upcoming events",
        "our_location": event.get("location", ""),
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }
    verdict = check_link_for_event(url, event)
    if verdict["accepted"]:
        dated = bool((verdict.get("page") or {}).get("stated_dates"))
        result["status"] = "confirmed" if dated else "reachable_only"
        result["notes"] = ("Facebook post names the event and states its date" if dated
                           else "Facebook post names the event; no date in its preview")
    return result


def flag_instagram(event: dict, url: str) -> dict:
    """An Instagram post, checked by the link guard like a Facebook post.

    Instagram serves a post's caption in its preview, and organizers announce
    nights there: Lili's 2026-10-31 social was only an untitled post giving its
    address and date (2026-10-15). Only a page the guard cannot read is left
    for a person.
    """
    result = {
        "event_id": event["id"],
        "event_name": event["name"],
        "url_type": "instagram",
        "source_url": url,
        "status": "unverifiable",
        "notes": "Instagram link — cannot scrape programmatically. Manual check recommended.",
        "our_location": event.get("location", ""),
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }
    verdict = check_link_for_event(url, event)
    if verdict["accepted"]:
        dated = bool((verdict.get("page") or {}).get("stated_dates"))
        result["status"] = "confirmed" if dated else "reachable_only"
        result["notes"] = f"Instagram post: {verdict['reason']}"
    return result


# How long "searched, found no link" stands before the weekly review asks again.
NO_LINK_SEARCH_VALID_DAYS = 14


def flag_no_url(event: dict) -> dict:
    location = event.get("location", "")
    name = event.get("name", "")
    searched = parse_date(event.get("no_link_searched_at") or "")
    if (searched is not None and publishes_without_link(event.get("source"))
            and datetime.now(timezone.utc) - searched.astimezone(timezone.utc)
            <= timedelta(days=NO_LINK_SEARCH_VALID_DAYS)):
        return {
            "event_id": event["id"],
            "event_name": event["name"],
            "url_type": "no_url",
            "source_url": None,
            "status": "calendar_only",
            "notes": (f"No link; listed by trusted calendar {event.get('source')} and a search on "
                      f"{searched.date().isoformat()} found no organizer page."),
            "our_location": location,
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }
    search_hint = f"{name} {location} boston"
    return {
        "event_id": event["id"],
        "event_name": event["name"],
        "url_type": "no_url",
        "source_url": None,
        "status": "no_source",
        "notes": f"No URL. Search suggestion: \"{search_hint}\"",
        "our_location": location,
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }


def flag_social(event: dict, url: str) -> dict:
    return {
        "event_id": event["id"],
        "event_name": event["name"],
        "url_type": "social",
        "source_url": url,
        "status": "unverifiable",
        "notes": "Social media link — limited scrapeability. Manual check recommended.",
        "our_location": event.get("location", ""),
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }


# ── Main verification dispatcher ─────────────────────────────────────

def _verifiable_alternate(event: dict) -> Optional[str]:
    """First entry in urls[] we can actually check without a browser.

    Social links short-circuit to needs_browser, which is a status nothing ever
    drains — so an event whose primary is Facebook went unverified forever even
    when a scrapeable organizer page sat one field over in urls[].
    """
    for alt in event.get("urls") or []:
        if alt and classify_url(alt) in ("direct", "eventbrite"):
            return alt
    return None


# How long a reviewer's "keep it as listed" stands before the check is believed again.
REVIEWER_KEPT_DAYS = 30


def reviewer_kept_marker(event: dict, status: str, note: str) -> dict:
    """Record that a reviewer saw this check result and kept the event as is."""
    return {"status": status, "note": note, "fingerprint": event_fingerprint(event),
            "at": datetime.now(timezone.utc).isoformat()}


def _honour_reviewer(event: dict, entry: dict) -> dict:
    """The same finding a reviewer already overruled is not a new problem.

    "Keep ours" used to leave the event failing verification, so the answer
    itself blocked the publish. Any other finding, or an edit to the event's
    facts, voids the ruling.
    """
    kept = event.get("_reviewer_kept")
    if not isinstance(kept, dict) or kept.get("status") != entry.get("status"):
        return entry
    at = parse_date(kept.get("at") or "")
    if (kept.get("fingerprint") != event_fingerprint(event) or at is None
            or datetime.now(timezone.utc) - at.astimezone(timezone.utc)
            > timedelta(days=REVIEWER_KEPT_DAYS)):
        return entry
    return {**entry, "status": "reachable_only",
            "notes": f"Reviewer kept it as listed ({kept['status']}): {kept.get('note', '')}"}


def verify_event(event: dict) -> dict:
    """Verify a single event. Returns a report entry."""
    return _honour_reviewer(event, _check_event(event))


def _check_event(event: dict) -> dict:
    attestation = _fresh_attestation(event)
    if attestation:
        return {
            "event_id": event.get("id"),
            "event_name": event.get("name", ""),
            "status": attestation["status"],
            "notes": attestation.get("notes", ""),
            "source_url": attestation.get("source_url"),
            "our_date": _ny_calendar_day(event.get("startDate", "")),
            "source_date": _ny_calendar_day(attestation.get("observed_start") or ""),
            "our_location": event.get("location", ""),
            "source_location": attestation.get("observed_location") or "",
            "verified_at": attestation["attested_at"],
            "expires_at": attestation["expires_at"],
            "method": "browser_attestation",
        }

    url = event.get("url")
    url_type = classify_url(url)

    # Primary needs a browser, but an alternate doesn't: verify against the
    # alternate and record which URL actually answered.
    if url_type in ("facebook_event", "facebook_page", "instagram", "social"):
        alt = _verifiable_alternate(event)
        if alt:
            result = (verify_eventbrite if classify_url(alt) == "eventbrite"
                      else verify_direct)(event, alt)
            result["notes"] = (
                f"{result.get('notes', '')} (verified via urls[] alternate; "
                f"primary {url_type} link not checkable)"
            ).strip()
            return result

    if url_type == "direct":
        return verify_direct(event, url)
    elif url_type == "eventbrite":
        return verify_eventbrite(event, url)
    elif url_type == "facebook_event":
        return verify_facebook_event(event, url)
    elif url_type == "facebook_page":
        return verify_facebook_page(event, url)
    elif url_type == "instagram":
        return flag_instagram(event, url)
    elif url_type == "social":
        return flag_social(event, url)
    elif url_type == "no_url":
        return flag_no_url(event)
    else:
        return flag_no_url(event)


def update_event_verification(event_id: str, report_entry: dict) -> None:
    """Write verification metadata back to the event in active.json."""
    with store_lock():
        active = load_active()
        for ev in active:
            if ev["id"] == event_id:
                ev["_verified_at"] = report_entry["verified_at"]
                ev["_verified_status"] = report_entry["status"]
                ev["_verified_notes"] = report_entry.get("notes", "")
                ev["_verification_url"] = report_entry.get("source_url")
                break
        save_active(active)


def verify_all(
    event_id: Optional[str] = None,
    stale_days: Optional[int] = None,
) -> list[dict]:
    """Verify events and produce a report.

    Args:
        event_id: If set, verify only this event.
        stale_days: If set, only verify events not checked in N+ days.
    """
    all_active = load_active()
    active = all_active

    if event_id:
        active = [e for e in active if e["id"] == event_id]
        if not active:
            print(f"Event '{event_id}' not found in active store.")
            return []

    if stale_days is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=stale_days)
        # The doctor reads the report, not the event: an event with a recent
        # _verified_at but no report row (one back from the archive) is
        # unverified as far as publishing is concerned, so check it now.
        existing = read_json(REPORT_PATH, default=[])
        reported = {row.get("event_id") for row in existing if isinstance(row, dict)} \
            if isinstance(existing, list) else set()
        filtered = []
        for e in active:
            last_check = e.get("_verified_at")
            if not last_check or e["id"] not in reported:
                filtered.append(e)
                continue
            try:
                last_dt = datetime.fromisoformat(last_check)
                if last_dt < cutoff:
                    filtered.append(e)
            except ValueError:
                filtered.append(e)
        active = filtered

    report: list[dict] = []
    for i, event in enumerate(active):
        print(f"[{i+1}/{len(active)}] Verifying: {event['name'][:60]}...")
        entry = verify_event(event)
        report.append(entry)
        update_event_verification(event["id"], entry)

    # Targeted and stale-only runs update coverage instead of erasing every
    # event that was intentionally not checked in this invocation.
    if event_id is not None or stale_days is not None:
        existing = read_json(REPORT_PATH, default=[])
        if not isinstance(existing, list):
            existing = []
        checked_ids = {row.get("event_id") for row in report}
        active_ids = {event.get("id") for event in all_active}
        kept = [
            row for row in existing
            if isinstance(row, dict)
            and row.get("event_id") in active_ids
            and row.get("event_id") not in checked_ids
        ]
        report = kept + report

    write_json(REPORT_PATH, report)
    print(f"\nWrote verification report to {REPORT_PATH}")
    return report


def print_report(report: list[dict]) -> None:
    """Print a human-readable summary of the verification report."""
    status_groups: dict[str, list[dict]] = {}
    for entry in report:
        status = entry["status"]
        status_groups.setdefault(status, []).append(entry)

    status_order = [
        "cancelled", "page_gone", "date_mismatch", "location_mismatch", "series_page_stale",
        "needs_review", "needs_browser", "unreachable", "no_source", "unverifiable",
        "calendar_only", "reachable_only", "confirmed",
    ]

    labels = {
        "confirmed": "CONFIRMED (date + location)",
        "reachable_only": "REACHABLE ONLY (URL live, details unverified)",
        "location_mismatch": "LOCATION MISMATCH",
        "date_mismatch": "DATE MISMATCH",
        "series_page_stale": "SERIES PAGE STALE (page is for a night long past)",
        "cancelled": "CANCELLED",
        "page_gone": "PAGE GONE (404)",
        "needs_review": "NEEDS REVIEW",
        "needs_browser": "NEEDS BROWSER (Facebook)",
        "unreachable": "UNREACHABLE (connection failed after retries)",
        "no_source": "NO SOURCE URL",
        "calendar_only": "CALENDAR ONLY (trusted calendar, no link exists)",
        "unverifiable": "UNVERIFIABLE (social link)",
    }

    print(f"\n{'='*70}")
    print(f"  Event Verification Report  ({len(report)} events)")
    print(f"{'='*70}")

    for status in status_order:
        entries = status_groups.pop(status, [])
        if not entries:
            continue
        label = labels.get(status, status.upper())
        print(f"\n  --- {label} ({len(entries)}) ---")
        for e in entries:
            print(f"    [{e['event_id'][:16]}] {e['event_name'][:55]}")
            if e.get("source_url"):
                print(f"      URL: {e['source_url'][:70]}")
            if e.get("notes"):
                print(f"      {e['notes'][:100]}")
            if e.get("source_location"):
                print(f"      Source loc: {e['source_location'][:60]}")
                print(f"      Our loc:    {e.get('our_location', '')[:60]}")

    for status, entries in status_groups.items():
        if entries:
            print(f"\n  --- {status.upper()} ({len(entries)}) ---")
            for e in entries:
                print(f"    [{e['event_id'][:16]}] {e['event_name'][:55]}")

    counts = {s: len(es) for s, es in {**{s: [e for e in report if e["status"] == s] for s in set(e["status"] for e in report)}}.items()}
    print(f"\n  Summary: {counts}")
    print()


def main():
    event_id = None
    stale_days = None

    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--id" and i + 1 < len(args):
            event_id = args[i + 1]
            i += 2
        elif args[i] == "--stale-days" and i + 1 < len(args):
            stale_days = int(args[i + 1])
            i += 2
        else:
            i += 1

    report = verify_all(event_id=event_id, stale_days=stale_days)
    print_report(report)


if __name__ == "__main__":
    main()
