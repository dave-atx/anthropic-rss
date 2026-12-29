# claude-blog-rss

Unofficial Atom and JSON Feed mirror, with full article text, of:

- Claude product announcements ([claude.com/resources/product-announcements](https://claude.com/resources/product-announcements))
- Claude best practices ([claude.com/resources/best-practices](https://claude.com/resources/best-practices)), from November 2026
- the claude.dev blog ([claude.dev](https://claude.dev/))
- Anthropic news ([anthropic.com/news](https://www.anthropic.com/news))
- Anthropic research, which includes the former engineering blog ([anthropic.com/research](https://www.anthropic.com/research))

Posts from before October 2026 also include everything on the Claude blog (claude.com/blog, later
claude.com/resources/articles), not just product announcements.

## Subscribe

Atom 1.0:

```
https://dave-atx.github.io/anthropic-rss/atom.xml
```

JSON Feed 1.1:

```
https://dave-atx.github.io/anthropic-rss/feed.json
```

Add either URL to your feed reader (Feedly, NetNewsWire, Miniflux, …); both carry the same posts.
Atom is the safer default — JSON Feed support is less widespread.

New posts usually appear in the feeds within about 15 minutes of publication. The subscription feeds
carry the 50 most recent posts, about a month's worth.

## Full history

Every post is in a per-year archive document, the current year included, published under
[RFC 5005](https://www.rfc-editor.org/rfc/rfc5005) (Feed Paging and Archiving). `atom.xml` links to
the most recent archive with `rel="prev-archive"`; each archive links further back the same way, is
marked `<fh:archive/>`, and points at the subscription feed with `rel="current"`.

Client support for RFC 5005 is thin, so archives are also plain URLs you can fetch or subscribe to
directly:

```
https://dave-atx.github.io/anthropic-rss/archive-2025.xml     Atom
https://dave-atx.github.io/anthropic-rss/archive-2025.json    JSON Feed
```

The current year's JSON is `current.json` until the year ends.

A year is *closed* once it is past: it gets no new posts, though stored text is occasionally corrected.

## How it works

A small Cloudflare Worker (`worker/`) polls the five indexes every 10 minutes: the first page of
the product-announcements and best-practices listings, claude.dev's `posts.json`, and anthropic.com's news and
research pages. When a slug appears that it hasn't seen before, it dispatches the GitHub Actions
workflow; the workflow also runs every 6 hours on its own as a backstop. The workflow reads the
same indexes, scrapes any new posts, and rebuilds every document in `docs/`. If the result differs from the last deploy, it deploys it as a GitHub
Pages artifact via `actions/upload-pages-artifact` and `actions/deploy-pages`.

The JSON Feed documents are also the scraper's state — there is no separate database. They partition
the corpus exactly: `current.json` holds the current year, `archive-YYYY.json` holds each closed year,
and every post appears in exactly one of them. Round-tripping through JSON is lossless, including
the full `html_body`; the few fields JSON Feed has no slot for ride in the spec-sanctioned
`_claude_blog_rss` extension object.

Closed-year archives are committed, so history is durable in git and a cache miss cannot lose it.
The current year is not committed — it would be a blob of up to ~12 MB on every change — and is
recovered, in order, from `actions/cache`, the copy already deployed on Pages, or a re-scrape. When
the year ends, the workflow commits it as `archive-YYYY.json`. All rendered XML is
gitignored build output: it is regenerable, and coupled to the `feedgen` version, so committing it
would churn every file on a library bump.

## Setup (fork this repo)

1. Fork or clone
2. Create a new GitHub repo and push
3. In repo Settings → Pages, set Source = **GitHub Actions**
4. Point the feeds at your own Pages site: set the `FEED_BASE_URL` environment variable (e.g.
   `https://you.github.io/anthropic-rss`), or change `_DEFAULT_BASE_URL` in
   `claude_blog_rss/feed.py`
5. Run the initial backfill and commit the closed-year archives:

   ```
   uv sync
   uv run update-feed --backfill
   git add docs/archive-*.json && git commit -m "Initial backfill"
   git push
   ```

6. The workflow in `.github/workflows/update-feed.yml` takes it from there, every 6 hours
7. Optional, for updates within minutes: deploy the Worker. In `worker/wrangler.jsonc`, set
   `DISPATCH_REPO` to your repo and the KV namespace id to one of your own. Give the Worker a
   `GITHUB_TOKEN` secret (`npx wrangler secret put GITHUB_TOKEN`; a fine-grained token for your repo
   with Actions read/write), and the repo the secrets `CLOUDFLARE_API_TOKEN` and
   `CLOUDFLARE_ACCOUNT_ID`. `deploy-worker.yml` then deploys it when `worker/` changes on `main`

## Development

```bash
uv sync --group dev
uv run pytest
uv run ruff check .             # lint
uv run update-feed              # normal run
uv run update-feed --backfill   # also every page of the claude.com listings, and anthropic.com's sitemap
uv run update-feed --refresh    # re-fetch all known posts, overwriting stored data
```

## Disclaimer

Content © Anthropic. This is a personal convenience tool and is not affiliated with Anthropic.
