# claude-blog-rss

Scrapes five post indexes on claude.com, claude.dev and anthropic.com into one Atom + JSON Feed,
published on GitHub Pages. README.md covers what is published and how the pipeline runs; module
docstrings cover the rest. Start with `models.py` (the stored schema), then `scrape.py`.

## Commands

```bash
uv run pytest -q                       # offline
uv run ruff check . && uv run ruff format --check .
uv run update-feed                     # real run: hits the network, writes docs/
uv run update-feed --refresh SLUG...   # re-fetch these; no slugs = all, which also rewrites
                                       # every pre-October-2026 post's URL and categories
uv run update-feed --backfill          # every listing page, plus anthropic.com's sitemap
uv run update-feed --remove SLUG...    # delete pages that aren't posts
cd worker && npm run check && npm test # offline
```

`Update feeds` takes the same options as workflow inputs. The current year's posts live only in CI's
cache and on Pages, so fix those through the workflow; a local `docs/current.json` is likely stale.

`gh` resolves to the fork's parent in a fresh clone and silently reports *its* Actions history. Run
`gh repo set-default dave-atx/anthropic-rss` once.

## State

- `docs/*.json` is the only copy of the corpus. A new `Post` field with no native JSON Feed slot goes
  in the `_claude_blog_rss` extension object, and must round-trip exactly.
- Closed years come from git; the workflow commits any `archive-YYYY.json` it changes, including the
  one created when a year ends. Local runs don't, so commit those files yourself.
- The current year (`current.json`) isn't in git. It comes from the Actions cache, then Pages.
  `feed.json` and `atom.xml` are only the newest 50 posts, not state.
- Entry IDs are `tag:` URIs built from the slug (the URL's last segment). Changing either shows every
  subscriber the whole feed as new. The blog has moved twice; slugs survived.
- Rendering must be deterministic: never the wall clock. `feedgen` defaults `updated` to now unless it
  is set.

## Scraping

- Sites change markup without notice. An index that yields nothing must raise, and a post without a
  body must reach `check_bodies`; never let either pass quietly.
- CSS-module class names carry a build hash. Match them with `_module_class`, never literally.
  `minified=True` is opt-in because a bare `…_label` also matches unrelated elements.
- `class_="foo"` in BeautifulSoup already matches one token of many; don't use a regex for that.
- Bodies can span several elements. Text outside the main one (intro, footnotes, acknowledgments) has
  been silently dropped before, so when changing a parser compare old and new text on real posts.
- Feed readers strip SVG, classes and some ids, and don't run the site's scripts. Footnotes are
  rewritten to Markdown-style `fn:N`/`fnref:N` because NetNewsWire's popovers match `#fn`.
- `pub_date` is set in four places that depend on each other: `fetch_post`, `stamp_discovery_times`,
  `enrich_pub_dates` (dormant: the sitemap has no `lastmod` now) and `_preserve_pub_times`. Change one,
  check the others.
- Keep `REQUEST_DELAY` and the descriptive `USER_AGENT`. Tests use HTML fixtures, never the network.

## Worker

`worker/` only detects new slugs and dispatches the workflow. Its regex scans are deliberate: the
Workers Free plan allows 10 ms of CPU. It mirrors the index parsers in `scrape.py`, so change both
sides; `tests/fixtures/index_slugs.json` is the shared expectation, regenerated from the Python
parsers when an index fixture changes. For anthropic.com it reads rendered links only, since decoding
the page's payload would use the whole budget.

## Verifying a scraper or rendering change

Rebuild from stored state and diff. Unless the change is meant to alter output, any diff is a
regression:

```bash
before=$(mktemp -d) && cp -r docs "$before"
uv run python -c "
from claude_blog_rss.main import load_state, save_documents
save_documents(load_state())"
diff -r "$before/docs" docs
```
