"""One unsettled event stays off the map; everything else publishes.

2026-11-26: two events blocked the week, their leftovers blocked the next
three, and the map stood still for a month.
"""

from datetime import timedelta

import pytest

import atomic_io
import scraper_utils
import weekly_review as wr
from test_weekly_review import _at, _event, _item_for, _review_paths, _worklist  # noqa: F401


@pytest.fixture
def finish_env(store, tmp_path, monkeypatch):
    """finish() with the real doctor and store; only network checks are stubbed."""
    import check_links
    import event_doctor
    import verify_events

    # The sample event is at the real Havana Club; its hub is not under test here.
    from event_store import paths
    monkeypatch.setattr(paths, "VENUES_JSON", tmp_path / "venues.json")
    atomic_io.write_json(paths.VENUES_JSON, [])
    report = tmp_path / "verification-report.json"
    monkeypatch.setattr(verify_events, "REPORT_PATH", report)
    monkeypatch.setattr(event_doctor, "REPORT_PATH", report)
    monkeypatch.setattr(event_doctor, "SIGNALS_PATH", tmp_path / "signals.json")
    # Copied at import, so conftest's redirect misses it once another test file
    # has imported the doctor: the tripwire then compared with the real map.
    monkeypatch.setattr(event_doctor, "PUBLIC_EVENTS_JSON", paths.PUBLIC_EVENTS_JSON)
    monkeypatch.setattr(event_doctor, "load_sources", lambda: [])
    monkeypatch.setattr(event_doctor, "scraper_commands", lambda: [])
    monkeypatch.setattr(check_links, "REPORT_PATH", tmp_path / "links.json")
    statuses, broken = {}, []
    monkeypatch.setattr(verify_events, "_check_event", lambda e: {
        "event_id": e["id"], "status": statuses.get(e["id"], "confirmed"), "notes": "",
        "source_url": e.get("url"), "verified_at": wr.datetime.now(wr.timezone.utc).isoformat()})
    monkeypatch.setattr(check_links, "check_all", lambda **kw: {"broken": broken, "ok": []})
    wr.save_worklist({"items": []})
    return statuses, broken


def _other(**over):
    return _event(**{"id": "evt-2", "name": "Mambo Room Night", "url": "https://example.com/mambo",
                     "startDate": _at(14).isoformat(),
                     "endDate": (_at(14) + timedelta(hours=3)).isoformat(),
                     "location": "45 Danforth St, Boston, MA", "lat": 42.31, "lng": -71.11, **over})


def _live_ids():
    from event_store import paths
    return {e["id"] for e in atomic_io.read_json(paths.PUBLIC_EVENTS_JSON) if not e.get("archived")}


def test_an_unverifiable_event_is_held_and_the_rest_publishes(store, finish_env):
    statuses, _ = finish_env
    store.save_active([_event(), _other()])
    statuses["evt-1"] = "date_mismatch"
    assert wr.finish() == 0, wr.SUMMARY_PATH.read_text()
    live = _live_ids()
    assert "evt-2" in live and "evt-1" not in live
    needs = wr.SUMMARY_PATH.read_text().split("## Needs you")[1].split("## Decisions")[0]
    assert "Tropical Fiesta Social" in needs and "date_mismatch" in needs


def test_a_held_event_is_asked_about_again_next_week(store, finish_env):
    statuses, _ = finish_env
    store.save_active([_event(), _other()])
    statuses["evt-1"] = "date_mismatch"
    wr.finish()
    wr.prepare(run_checks=False)
    assert not any(e.get("_held_back") for e in store.load_active())
    del statuses["evt-1"]
    wr.save_worklist({"items": []})
    assert wr.finish() == 0
    assert "evt-1" in _live_ids()


def test_a_link_that_died_after_the_questions_holds_only_its_event(store, finish_env):
    _, broken = finish_env
    store.save_active([_event(), _other()])
    broken.append({"url": "https://example.com/fiesta", "note": "HTTP 404", "appears_in": ["event: x"]})
    assert wr.finish() == 0
    assert "evt-1" not in _live_ids() and "evt-2" in _live_ids()


def test_a_dead_source_website_is_reported_without_blocking(store, finish_env):
    _, broken = finish_env
    store.save_active([_event()])
    broken.append({"url": "https://gone.example", "note": "HTTP 404", "appears_in": ["source: gone"]})
    assert wr.finish() == 0
    assert "https://gone.example" in wr.SUMMARY_PATH.read_text()


def test_holding_too_much_still_trips_the_wire(store, finish_env):
    from event_store import paths
    statuses, _ = finish_env
    events = [_other(id=f"e{i}", name=f"{w} Night", url=f"https://example.com/{w}",
                     startDate=_at(5 + i).isoformat(), endDate=(_at(5 + i) + timedelta(hours=3)).isoformat())
              for i, w in enumerate("Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliet Kilo Lima "
                                    "Mike November Oscar Papa Quebec Romeo Sierra Tango Uniform Victor "
                                    "Whiskey Xray Yankee".split())]
    store.save_active(events)
    assert wr.finish() == 0, wr.SUMMARY_PATH.read_text()
    before = paths.PUBLIC_EVENTS_JSON.read_text()
    statuses.update({f"e{i}": "unreachable" for i in range(20)})
    assert wr.finish() == 2
    assert paths.PUBLIC_EVENTS_JSON.read_text() == before


def test_a_whole_run_problem_still_blocks(store, finish_env, monkeypatch):
    import event_doctor
    store.save_active([_event()])
    monkeypatch.setattr(event_doctor, "scraper_commands", lambda: [("feed", ["x"])])
    monkeypatch.setattr(event_doctor, "load_scrape_health", lambda: {"feed": {
        "status": "fetch_error", "last_run": wr.datetime.now(wr.timezone.utc).isoformat()}})
    assert wr.finish() == 1


# ── a queued duplicate whose counterpart merged away (Noise, 2026-11-26) ──

def _noise(store):
    start = _at(10, 21).isoformat()
    kept = _event(id="sensualeros", name="Noise: Tribute to Colombian Salsa", startDate=start,
                  location="PKL Boston, 64 C St, South Boston, MA 02127", _big_event_reviewed=True)
    copy = _event(id="noise-fb", name="🔥 Tribute to Colombian Salsa | Salsa and Bachata live 🔥",
                  startDate=start, location="", lat=None, lng=None, url="https://www.facebook.com/events/1/",
                  _dedup_candidate_of="posh-copy", _dedup_confidence="review", _dedup_reason="word_overlap")
    return kept, copy


def test_an_orphaned_duplicate_is_asked_about_against_the_merged_record(store):
    kept, copy = _noise(store)
    store.save_active([kept])
    store.save_pending([copy])
    item = _item_for(wr.prepare(run_checks=False), "possible_duplicate")
    assert item["evidence"]["already_listed"]["id"] == "sensualeros"
    assert wr.answer(item["id"], "same")["ok"] is True
    assert store.load_pending() == [] and [e["id"] for e in store.load_active()] == ["sensualeros"]


def test_an_orphan_with_no_match_left_is_a_new_event(store):
    _, copy = _noise(store)
    store.save_pending([copy])
    assert _item_for(wr.prepare(run_checks=False), "new_event")["subject"] == "noise-fb"


def test_a_row_nobody_decided_is_parked_not_a_blocker(store, finish_env):
    _, copy = _noise(store)
    store.save_active([_other()])
    store.save_pending([copy])
    assert wr.finish() == 0, wr.SUMMARY_PATH.read_text()
    assert store.load_pending() == []
    assert [e["id"] for e in store.load_rejected()] == ["noise-fb"]


# ── every offered answer leaves something finish can publish ──────────

def _date_conflict_item(url="https://example.com/fiesta"):
    cross = {"disagreements": [{
        "event_id": "evt-1", "our_date": "x",
        "claims": [{"url": url, "date": "2026-07-08", "location": None, "via": "json-ld"}],
        "date": {"verdict": "disagree"}, "location": {"verdict": "agree"}}]}
    return _item_for(_worklist(cross=cross), "link_date_conflict")


def test_the_only_link_can_be_dropped_when_it_is_for_another_night(store):
    store.save_active([_event(source="beatrice-calendar")])
    assert scraper_utils.publishes_without_link("beatrice-calendar")
    assert wr.answer(_date_conflict_item()["id"], "drop_link", url="https://example.com/fiesta")["ok"] is True
    [event] = store.load_active()
    assert not event.get("url") and event["no_link_searched_at"]


def test_cannot_tell_keeps_the_event_off_the_map_and_publishes_the_rest(store, finish_env):
    store.save_active([_event(), _other()])
    item = _date_conflict_item()
    assert wr.answer(item["id"], "flag_manual", note="no page found for this night")["ok"] is True
    wr.save_worklist({"items": []})
    assert wr.finish() == 0
    assert "evt-1" not in _live_ids() and "evt-2" in _live_ids()


@pytest.mark.parametrize("status,kind,choice", [
    ("location_mismatch", "location_mismatch", "keep_ours"),
    ("cancelled", "cancelled", "keep"),
    ("page_gone", "cancelled", "keep"),
])
def test_an_event_the_reviewer_kept_is_published(store, finish_env, status, kind, choice):
    import verify_events
    statuses, _ = finish_env
    store.save_active([_event()])
    statuses["evt-1"] = status
    report = verify_events.verify_all()
    item = _item_for(_worklist(verification=report), kind)
    assert wr.answer(item["id"], choice, note="the organizer confirms it is on")["ok"] is True
    wr.save_worklist({"items": []})
    assert wr.finish() == 0, wr.SUMMARY_PATH.read_text()
    assert "evt-1" in _live_ids()


def test_a_kept_ruling_does_not_cover_a_different_problem(store):
    import verify_events
    event = _event()
    event["_reviewer_kept"] = verify_events.reviewer_kept_marker(event, "location_mismatch", "ours is right")
    assert verify_events._honour_reviewer(event, {"status": "location_mismatch"})["status"] == "reachable_only"
    assert verify_events._honour_reviewer(event, {"status": "cancelled"})["status"] == "cancelled"
    moved = {**event, "startDate": _at(11).isoformat()}
    assert verify_events._honour_reviewer(moved, {"status": "location_mismatch"})["status"] == "location_mismatch"


# ── the date shown on the site ────────────────────────────────────────

def test_last_checked_is_the_oldest_source_run_not_the_publish_time(store, monkeypatch):
    from event_store import paths
    monkeypatch.setattr(scraper_utils, "scraper_commands", lambda: [("a", []), ("b", [])])
    health = {"a": {"last_run": "2026-12-20T17:00:00+00:00"}}
    monkeypatch.setattr(scraper_utils, "load_scrape_health", lambda: health)
    store.publish()
    assert not paths.LAST_CHECKED_JSON.exists()     # b never ran: claim nothing
    health["b"] = {"last_run": "2026-12-19T17:00:00+00:00"}
    store.publish()
    assert atomic_io.read_json(paths.LAST_CHECKED_JSON) == {"checkedAt": "2026-12-19T12:00:00-05:00"}
