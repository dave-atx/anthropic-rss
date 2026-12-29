"""Orchestrate: load state → diff → scrape new → save → render feeds."""

import argparse
import json
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from .archives import current_year, partition
from .feed import atom_archive_url, atom_url, render_atom
from .jsonfeed import (
    jsonfeed_archive_url,
    jsonfeed_current_url,
    jsonfeed_url,
    parse_jsonfeed,
    render_jsonfeed,
)
from .models import Post
from .scrape import REQUEST_DELAY, discover, fetch_post, fetch_sitemap_lastmods, fetch_text

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

ROOT = Path(__file__).parent.parent
DOCS_PATH = ROOT / "docs"
CURRENT_JSON_PATH = DOCS_PATH / "current.json"
FEED_JSON_PATH = DOCS_PATH / "feed.json"
ATOM_PATH = DOCS_PATH / "atom.xml"

# The run saved everything, but some fetched posts had no body. The workflow
# deploys anyway, then fails, so a broken parser is noticed (and emailed).
EXIT_MISSING_BODIES = 3


def load_state() -> dict[str, Post]:
    """Rebuild the corpus from the published JSON Feed documents.

    Closed years are committed, so they always come from the working tree.
    The current year is rebuilt every run and therefore isn't committed; it is
    recovered from the local file (restored by actions/cache), falling back to
    the copy already deployed to Pages. Both can miss on a first run, in which
    case the scrape refills it.
    """
    posts: dict[str, Post] = {}

    for path in sorted(DOCS_PATH.glob("archive-*.json")):
        archived = parse_jsonfeed(path.read_text())
        logger.info("Loaded %d post(s) from %s", len(archived), path.name)
        posts.update(archived)

    posts.update(_load_current_year())
    return posts


def _load_current_year() -> dict[str, Post]:
    if CURRENT_JSON_PATH.exists():
        current = parse_jsonfeed(CURRENT_JSON_PATH.read_text())
        logger.info("Loaded %d current-year post(s) from %s", len(current), CURRENT_JSON_PATH.name)
        return current

    url = jsonfeed_current_url()
    logger.info("No local %s; trying the deployed copy at %s", CURRENT_JSON_PATH.name, url)
    text = fetch_text(url)
    if text:
        try:
            current = parse_jsonfeed(text)
        except json.JSONDecodeError, KeyError, TypeError:
            logger.warning("Deployed %s could not be parsed; ignoring it", CURRENT_JSON_PATH.name)
        else:
            logger.info("Recovered %d current-year post(s) from Pages", len(current))
            return current

    logger.warning("No current-year state recovered; it will be re-scraped")
    return {}


def save_documents(posts: dict[str, Post]) -> None:
    """Write every published document: JSON state plus RFC 5005 Atom feeds."""
    part = partition(posts)
    DOCS_PATH.mkdir(parents=True, exist_ok=True)

    CURRENT_JSON_PATH.write_text(render_jsonfeed(part.current, feed_url=jsonfeed_current_url()))
    logger.info("Wrote %s (%d items)", CURRENT_JSON_PATH.name, len(part.current))
    FEED_JSON_PATH.write_text(render_jsonfeed(part.subscription, feed_url=jsonfeed_url()))
    logger.info("Wrote %s (%d items)", FEED_JSON_PATH.name, len(part.subscription))

    for year in part.archive_years:
        path = DOCS_PATH / f"archive-{year}.json"
        rendered = render_jsonfeed(part.archives[year], feed_url=jsonfeed_archive_url(year))
        # Closed years live in git. The workflow commits what changes here: a
        # year that just closed, or a post a --backfill or --refresh touched.
        if not path.exists() or path.read_text() != rendered:
            logger.warning(
                "%s changed. If this isn't the workflow, commit it, or the change is lost.",
                path.name,
            )
        path.write_text(rendered)
        logger.info("Wrote %s (%d items)", path.name, len(part.archives[year]))

    entries = dict(part.archives)
    if part.current:
        entries[current_year()] = part.current
    years = sorted(entries)
    ATOM_PATH.write_text(
        render_atom(
            part.subscription,
            self_url=atom_url(),
            prev_archive_url=atom_archive_url(years[-1]) if years else None,
        )
    )
    logger.info("Wrote %s (%d entries)", ATOM_PATH.name, len(part.subscription))

    for i, year in enumerate(years):
        path = DOCS_PATH / f"archive-{year}.xml"
        path.write_text(
            render_atom(
                entries[year],
                self_url=atom_archive_url(year),
                archive=True,
                current_url=atom_url(),
                prev_archive_url=atom_archive_url(years[i - 1]) if i else None,
                # The newest archive has no next-archive: the document that
                # follows it is the subscription feed, which is not an archive.
                # rel="current" already points there from every archive.
                next_archive_url=atom_archive_url(years[i + 1]) if i + 1 < len(years) else None,
            )
        )
        logger.info("Wrote %s (%d entries)", path.name, len(entries[year]))


def _parse_stored_date(pub_date: str | None) -> datetime | None:
    if not pub_date:
        return None
    try:
        dt = datetime.fromisoformat(pub_date)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def enrich_pub_dates(posts: dict[str, Post], lastmods: dict[str, datetime]) -> int:
    """Upgrade a post's date-only pub_date to a precise time when the
    sitemap's lastmod for it falls on the same UTC day as the page's own
    Date field. Once a post is upgraded it's marked pub_date_precise and
    never re-evaluated, so a later unrelated edit (which bumps lastmod to a
    different day) can't erase a precise time already locked in.

    Returns the number of posts upgraded.
    """
    updated = 0
    for slug, post in posts.items():
        if post.get("pub_date_precise"):
            continue
        lastmod = lastmods.get(slug)
        if lastmod is None:
            continue
        pub_date = _parse_stored_date(post.get("pub_date"))
        if pub_date is None:
            continue
        if lastmod.date() == pub_date.date():
            post["pub_date"] = lastmod.replace(microsecond=0).isoformat()
            post["pub_date_precise"] = True
            updated += 1
    return updated


def stamp_discovery_times(fetched: dict[str, Post], now: datetime) -> int:
    """Give a newly discovered post the time we first saw it instead of
    midnight UTC, when that falls on the page's own Date (in UTC). fetch_post()
    only has a date, and midnight UTC renders as the previous evening in US
    time zones. The discovery time trails the real publish time, usually by
    minutes (the Worker polls every 10), and never precedes it.

    Unlike enrich_pub_dates this does not set pub_date_precise, so a same-day
    sitemap lastmod can still replace it with the real time. The timestamp is
    captured once into state, so rendering stays independent of the clock.

    Returns the number of posts stamped.
    """
    stamped = 0
    for post in fetched.values():
        pub_date = _parse_stored_date(post.get("pub_date"))
        if pub_date is None or pub_date != pub_date.replace(hour=0, minute=0, second=0):
            continue
        if now.date() == pub_date.date():
            post["pub_date"] = now.astimezone(UTC).replace(microsecond=0).isoformat()
            stamped += 1
    return stamped


def _preserve_pub_times(posts: dict[str, Post], refetched: dict[str, Post]) -> None:
    """A re-fetched post has no pub_date_precise flag and a midnight-UTC
    pub_date, since fetch_post() only reads the page's Date field. Without
    this, --refresh would silently erase every precise timestamp
    enrich_pub_dates previously locked in, and every discovery time
    stamp_discovery_times recorded. A discovery time is kept only while the
    page's Date still agrees with it.
    """
    for slug, post in refetched.items():
        old = posts.get(slug)
        if not old:
            continue
        if old.get("pub_date_precise"):
            post["pub_date"] = old["pub_date"]
            post["pub_date_precise"] = True
            continue
        if post.get("pub_date_precise"):
            # The page itself gave a real time (some off-site hosts do); that
            # beats a discovery time.
            continue
        old_date = _parse_stored_date(old.get("pub_date"))
        new_date = _parse_stored_date(post.get("pub_date"))
        if old_date and new_date and old_date.date() == new_date.date():
            post["pub_date"] = old["pub_date"]


def fetch_new_posts(
    new_slugs: list[tuple[str, str]], delay: float = REQUEST_DELAY
) -> dict[str, Post]:
    """Fetch each (slug, url) pair; posts that fail are logged and left out."""
    fetched: dict[str, Post] = {}
    for i, (slug, url) in enumerate(new_slugs):
        logger.info("Fetching post %d/%d: %s", i + 1, len(new_slugs), slug)
        post = fetch_post(slug, url)
        if post:
            fetched[slug] = post
        if i < len(new_slugs) - 1:
            time.sleep(delay)
    return fetched


def check_bodies(posts: dict[str, Post], fetched: dict[str, Post]) -> list[str]:
    """Return the slugs in `fetched` that came back with no body.

    An empty body almost always means the site's markup changed under the
    parser, which used to go unnoticed for weeks. A new post is still kept, so
    its title and summary go out; a refetch that would erase a stored body is
    dropped from `fetched` instead, keeping the stored copy.
    """
    missing = []
    for slug, post in list(fetched.items()):
        if post["html_body"]:
            continue
        missing.append(slug)
        if posts.get(slug, {}).get("html_body"):
            logger.error("No body for %s; keeping the stored copy", slug)
            del fetched[slug]
        else:
            logger.error("No body for %s; saving it without one", slug)
    return missing


def main() -> None:
    parser = argparse.ArgumentParser(description="Update the feeds")
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Fetch every page of the claude.com listings, plus anthropic.com's sitemap",
    )
    parser.add_argument(
        "--refresh",
        nargs="*",
        metavar="SLUG",
        help="Re-fetch already-known posts too, overwriting their stored data: the given "
        "slugs, or every post if none are given (use after a scraper change)",
    )
    parser.add_argument(
        "--remove",
        nargs="+",
        default=[],
        metavar="SLUG",
        help="Delete these posts from the stored corpus (for pages that aren't posts)",
    )
    args = parser.parse_args()

    posts = load_state()
    logger.info("Loaded %d known posts", len(posts))
    for slug in args.remove:
        if posts.pop(slug, None) is None:
            logger.warning("Can't remove unknown slug %r", slug)
        else:
            logger.info("Removed %s", slug)

    listing = discover(backfill=args.backfill)

    if args.refresh is not None:
        # A listed post is fetched from where the listing points now; anything
        # else from its stored URL (old claude.com/blog URLs redirect).
        urls = {slug: post["url"] for slug, post in posts.items()} | dict(listing)
        targets = set(args.refresh) or set(urls)
        for slug in sorted(targets - set(urls)):
            logger.warning("Can't refresh unknown slug %r", slug)
        new_slugs = [(s, u) for s, u in urls.items() if s in targets or s not in posts]
        logger.info("Refreshing %d post(s), including any newly discovered", len(new_slugs))
    else:
        new_slugs = [(slug, url) for slug, url in listing if slug not in posts]
        logger.info("New posts to fetch: %d", len(new_slugs))

    missing_bodies: list[str] = []
    if new_slugs:
        fetched = fetch_new_posts(new_slugs)
        missing_bodies = check_bodies(posts, fetched)
        stamp_discovery_times(
            {slug: post for slug, post in fetched.items() if slug not in posts},
            datetime.now(UTC),
        )
        _preserve_pub_times(posts, fetched)
        posts.update(fetched)
    else:
        logger.info("No new posts found.")

    lastmods = fetch_sitemap_lastmods()
    enriched = enrich_pub_dates(posts, lastmods) if lastmods else 0
    if enriched:
        logger.info("Enriched %d post(s) with precise publish times from sitemap", enriched)

    # Documents are written unconditionally: they are both the published feeds
    # and the persisted state, so a run that found nothing new still has to
    # reproduce them (the working tree may have started empty).
    save_documents(posts)
    logger.info("Saved %d total posts", len(posts))
    if missing_bodies:
        logger.error(
            "%d post(s) had no body; fix the parser, then refresh: %s",
            len(missing_bodies),
            " ".join(missing_bodies),
        )
        sys.exit(EXIT_MISSING_BODIES)


if __name__ == "__main__":
    main()
