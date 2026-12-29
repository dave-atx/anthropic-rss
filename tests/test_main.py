"""Tests for main.py's pub_date time-of-day handling: discovery stamps and sitemap enrichment."""

from datetime import UTC, datetime

from claude_blog_rss import archives, main
from claude_blog_rss.main import (
    _preserve_pub_times,
    check_bodies,
    enrich_pub_dates,
    stamp_discovery_times,
)


def _post(pub_date: str, precise: bool = False) -> dict:
    return {"slug": "x", "pub_date": pub_date, "pub_date_precise": precise}


def test_enrich_upgrades_same_day_match():
    posts = {"a": _post("2026-08-04T00:00:00+00:00")}
    lastmods = {"a": datetime(2026, 8, 4, 22, 48, 15, 722000, tzinfo=UTC)}

    updated = enrich_pub_dates(posts, lastmods)

    assert updated == 1
    assert posts["a"]["pub_date"] == "2026-08-04T22:48:15+00:00"
    assert posts["a"]["pub_date_precise"] is True


def test_enrich_leaves_different_day_untouched():
    posts = {"a": _post("2026-08-04T00:00:00+00:00")}
    lastmods = {"a": datetime(2026, 8, 10, 15, 40, 35, tzinfo=UTC)}

    updated = enrich_pub_dates(posts, lastmods)

    assert updated == 0
    assert posts["a"]["pub_date"] == "2026-08-04T00:00:00+00:00"
    assert "pub_date_precise" not in posts["a"] or posts["a"]["pub_date_precise"] is False


def test_enrich_skips_posts_missing_from_sitemap():
    posts = {"a": _post("2026-08-04T00:00:00+00:00")}

    updated = enrich_pub_dates(posts, {})

    assert updated == 0
    assert posts["a"]["pub_date"] == "2026-08-04T00:00:00+00:00"


def test_enrich_never_reverts_locked_in_precise_date():
    posts = {"a": _post("2026-08-04T22:48:15+00:00", precise=True)}
    # A later unrelated edit bumped lastmod to a different day.
    lastmods = {"a": datetime(2026, 8, 10, 9, 0, 0, tzinfo=UTC)}

    updated = enrich_pub_dates(posts, lastmods)

    assert updated == 0
    assert posts["a"]["pub_date"] == "2026-08-04T22:48:15+00:00"


def test_enrich_skips_posts_with_no_pub_date():
    posts = {"a": _post("")}

    updated = enrich_pub_dates(posts, {"a": datetime(2026, 8, 4, tzinfo=UTC)})

    assert updated == 0


# ── --refresh merge (preserving a locked-in precise date) ─────────────────────


def test_preserve_pub_times_survives_refetch():
    """--refresh re-fetches the page (midnight, no flag); the previously
    locked-in precise pub_date must carry over rather than being lost."""
    posts = {"a": _post("2026-08-04T22:48:15+00:00", precise=True)}
    refetched = {"a": _post("2026-08-04T00:00:00+00:00", precise=False)}

    _preserve_pub_times(posts, refetched)
    posts.update(refetched)

    assert posts["a"]["pub_date"] == "2026-08-04T22:48:15+00:00"
    assert posts["a"]["pub_date_precise"] is True


def test_preserve_pub_times_leaves_non_precise_refetch_alone():
    posts = {"a": _post("2026-08-04T00:00:00+00:00", precise=False)}
    refetched = {"a": _post("2026-08-04T00:00:00+00:00", precise=False)}

    _preserve_pub_times(posts, refetched)
    posts.update(refetched)

    assert posts["a"]["pub_date_precise"] is False


def test_preserve_pub_times_handles_new_slug_not_in_posts():
    posts = {}
    refetched = {"a": _post("2026-08-04T00:00:00+00:00", precise=False)}

    _preserve_pub_times(posts, refetched)  # should not raise

    assert refetched["a"]["pub_date_precise"] is False


def test_preserve_pub_times_keeps_same_day_discovery_time():
    posts = {"a": _post("2026-08-04T17:56:12+00:00")}
    refetched = {"a": _post("2026-08-04T00:00:00+00:00")}

    _preserve_pub_times(posts, refetched)

    assert refetched["a"]["pub_date"] == "2026-08-04T17:56:12+00:00"
    assert refetched["a"]["pub_date_precise"] is False


def test_preserve_pub_times_drops_discovery_time_when_page_date_changes():
    posts = {"a": _post("2026-08-04T17:56:12+00:00")}
    refetched = {"a": _post("2026-08-05T00:00:00+00:00")}

    _preserve_pub_times(posts, refetched)

    assert refetched["a"]["pub_date"] == "2026-08-05T00:00:00+00:00"


def test_preserve_pub_times_prefers_a_page_time_over_a_discovery_time():
    """An off-site page that publishes a real time beats the time we first saw it."""
    posts = {"a": _post("2026-10-06T19:40:00+00:00")}
    refetched = {"a": _post("2026-10-06T19:00:00+00:00", precise=True)}

    _preserve_pub_times(posts, refetched)

    assert refetched["a"]["pub_date"] == "2026-10-06T19:00:00+00:00"
    assert refetched["a"]["pub_date_precise"] is True


# ── discovery-time stamping ───────────────────────────────────────────────────


def test_stamp_uses_discovery_time_on_same_day():
    fetched = {"a": _post("2026-09-22T00:00:00+00:00")}

    stamped = stamp_discovery_times(fetched, datetime(2026, 9, 22, 17, 56, 57, 123, tzinfo=UTC))

    assert stamped == 1
    assert fetched["a"]["pub_date"] == "2026-09-22T17:56:57+00:00"
    # Not locked in: a same-day sitemap lastmod may still replace it.
    assert fetched["a"]["pub_date_precise"] is False


def test_stamp_skips_post_seen_on_a_later_day():
    fetched = {"a": _post("2026-09-21T00:00:00+00:00")}

    stamped = stamp_discovery_times(fetched, datetime(2026, 9, 22, 0, 30, tzinfo=UTC))

    assert stamped == 0
    assert fetched["a"]["pub_date"] == "2026-09-21T00:00:00+00:00"


def test_stamp_skips_missing_or_already_timed_pub_date():
    fetched = {"a": _post(""), "b": _post("2026-09-22T09:15:00+00:00")}

    stamped = stamp_discovery_times(fetched, datetime(2026, 9, 22, 17, 0, tzinfo=UTC))

    assert stamped == 0
    assert fetched["b"]["pub_date"] == "2026-09-22T09:15:00+00:00"


def test_enrich_replaces_discovery_time_with_sitemap_time():
    posts = {"a": _post("2026-09-22T17:56:57+00:00")}
    lastmods = {"a": datetime(2026, 9, 22, 17, 31, 4, tzinfo=UTC)}

    assert enrich_pub_dates(posts, lastmods) == 1
    assert posts["a"]["pub_date"] == "2026-09-22T17:31:04+00:00"
    assert posts["a"]["pub_date_precise"] is True


def test_check_bodies_keeps_new_bodyless_posts_but_not_lossy_refetches():
    posts = {"old": {"html_body": "<p>stored</p>"}, "fine": {"html_body": "<p>x</p>"}}
    fetched = {
        "old": {"html_body": ""},
        "new": {"html_body": ""},
        "fine": {"html_body": "<p>y</p>"},
    }
    assert check_bodies(posts, fetched) == ["old", "new"]
    assert fetched == {"new": {"html_body": ""}, "fine": {"html_body": "<p>y</p>"}}


def test_corpus_survives_the_turn_of_the_year(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DOCS_PATH", tmp_path)
    for name in ("CURRENT_JSON_PATH", "FEED_JSON_PATH", "ATOM_PATH"):
        monkeypatch.setattr(main, name, tmp_path / getattr(main, name).name)
    posts = {}
    for i in range(60):
        slug = f"p{i:02d}"
        posts[slug] = {
            "slug": slug,
            "url": f"https://claude.dev/blog/{slug}/",
            "title": slug,
            "date_str": "",
            "pub_date": f"2026-{i // 28 + 1:02d}-{i % 28 + 1:02d}T00:00:00+00:00",
            "categories": [],
            "authors": [],
            "summary": "",
            "image_url": "",
            "html_body": "<p>x</p>",
        }

    for year in ("2026", "2027", "2027"):
        for module in (archives, main):
            monkeypatch.setattr(module, "current_year", lambda year=year: year)
        main.save_documents(posts)
        assert main.load_state() == posts
        # Every post stays reachable by Atom, and the subscription stays small.
        assert (tmp_path / "archive-2026.xml").read_text().count("<entry>") == 60
        assert (tmp_path / "atom.xml").read_text().count("<entry>") == 50
        assert "archive-2026.xml" in (tmp_path / "atom.xml").read_text()
