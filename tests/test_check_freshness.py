"""The daily staleness alarm (2026-11-26 to 12-21: four weeks unpublished, unnoticed)."""

import json
from datetime import datetime, timedelta, timezone

import check_freshness as cf

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


def _at(days_ago):
    return json.dumps({"checkedAt": (NOW - timedelta(days=days_ago)).isoformat()})


def test_a_normal_week_is_quiet():
    assert cf.problems(_at(7), _at(7), NOW) == []


def test_a_missed_review_is_reported():
    [line] = cf.problems(_at(25), _at(25), NOW)
    assert "25 days" in line and "claude_review.sh" in line


def test_a_deploy_that_never_landed_is_reported():
    [line] = cf.problems(_at(2), _at(9), NOW)
    assert "Cloudflare" in line


def test_a_deploy_still_building_is_not():
    assert cf.problems(_at(0.1), _at(7), NOW) == []


def test_a_site_that_will_not_answer_proves_nothing():
    def refuse(*args, **kwargs):
        raise OSError("403")
    assert cf.fetch_site(opener=refuse) is None
    assert cf.problems(_at(1), None, NOW) == []


def test_a_site_answering_with_html_is_reported():
    assert "not readable" in cf.problems(_at(1), "<!doctype html>", NOW)[0]
