"""Discover and scrape posts from Anthropic's sites.

Five indexes are read (see `discover`): claude.com's product-announcements
and best-practices listings, claude.dev's post index, and anthropic.com's news
and research pages. Every post is keyed by the last segment of its URL, its slug.

The blog lived at claude.com/blog (Webflow) until October 2026, when it moved
to claude.com/resources/articles (Next.js). Old /blog/<slug> URLs 308-redirect
to the same slug under the new path, so slugs, and the tag: ids built from
them, carry over unchanged. Several old claude.com/blog posts moved to
claude.dev or anthropic.com; keying on the last segment keeps their entry ids.
The same goes for anthropic.com/engineering, folded into /research in October
2026: /engineering/<slug> 308-redirects to /research/<slug>.
"""

import html
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from .models import Post

BASE_URL = "https://claude.com/resources/articles"
# The articles listing filtered to one category each. Their cards link to
# articles under BASE_URL, and to posts on claude.dev and anthropic.com.
LISTING_URLS = (
    "https://claude.com/resources/product-announcements",
    "https://claude.com/resources/best-practices",
)
CLAUDE_DEV_INDEX_URL = "https://claude.dev/posts.json"
ANTHROPIC_URL = "https://www.anthropic.com"
# anthropic.com index pages, with the `articleType` of the posts they list.
# Each page's embedded Next.js data carries its newest ~60-80 posts, of both
# types; older research posts are only in the sitemap, read on a backfill.
ANTHROPIC_INDEXES = {"news": "news", "research": "research"}
ANTHROPIC_SITEMAP_URL = f"{ANTHROPIC_URL}/sitemap.xml"
# Index entries that redirect to one of these aren't posts (an old engineering
# "post" that is now a docs page, a research one now an Academy tutorial), or
# are pages the parsers can't read (a research feature with its own layout,
# found only in the sitemap). Matched on the URL after redirects, so they're
# still requested once per run, but skipped quietly.
SKIPPED_URL_PREFIXES = (
    "https://code.claude.com/docs/",
    "https://academy.claude.com/",
    f"{ANTHROPIC_URL}/research/discovering-vulnerabilities-with-claude",
)
SITEMAP_URL = "https://claude.com/sitemap.xml"
PAGINATION_PARAM = "page"
REQUEST_DELAY = 1.0
USER_AGENT = "claude-blog-rss/1.0 (+https://github.com/dave-atx/anthropic-rss)"

_SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}

# A link to an on-site article, anywhere on the listing page.
_ARTICLE_HREF = re.compile(r"^(?:https://claude\.com)?/resources/articles/([^/?#]+)/?$")
# An off-site post on a host we have a parser for. Only matched on listing
# cards, since the nav and footer link to anthropic.com pages too.
_EXTERNAL_HREF = re.compile(
    r"^https://(?:claude\.dev/blog|(?:www\.)?anthropic\.com)/(?:[^/?#]+/)*([^/?#]+)/?$"
)

# Listing cards on these hosts aren't posts (webinar recordings); skipped
# without the warning other unsupported hosts get.
_IGNORED_CARD_HOSTS = ("anthropic.ondemand.goldcast.io",)

logger = logging.getLogger(__name__)


def _session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    adapter = requests.adapters.HTTPAdapter(
        max_retries=requests.adapters.Retry(
            total=3, backoff_factor=1, status_forcelist=[500, 502, 503, 504]
        )
    )
    s.mount("https://", adapter)
    return s


_shared_session: requests.Session | None = None


def get_session() -> requests.Session:
    global _shared_session
    if _shared_session is None:
        _shared_session = _session()
    return _shared_session


def list_slugs(listing: str = LISTING_URLS[0], page: int = 1) -> list[tuple[str, str]]:
    """Return [(slug, url), ...] from a listing page, deduped, in page order.

    Raises if the page has no on-site article links at all: the listing always
    has some, so an empty result means the markup or URL scheme moved and the
    run can't be trusted.
    """
    url = listing if page == 1 else f"{listing}?{PAGINATION_PARAM}={page}"
    resp = get_session().get(url, timeout=30)
    resp.raise_for_status()
    results = parse_listing(resp.text)
    if not any(post_url.startswith(f"{BASE_URL}/") for _slug, post_url in results):
        raise RuntimeError(f"{url} yielded no article slugs; has the markup changed?")
    return results


_LISTING_CARD = re.compile(r"^ResourceCard-module-scss-module__[\w-]+__card$")


def parse_listing(html_text: str) -> list[tuple[str, str]]:
    """Return [(slug, url), ...] for every post linked from a listing page.

    On-site articles are matched by href alone. Off-site posts are matched only
    on listing cards, and only on hosts `fetch_post` can parse; other off-site
    cards are logged and skipped. The same post can appear twice (featured
    carousel and grid); the first occurrence wins.
    """
    soup = BeautifulSoup(html_text, "lxml")
    seen: set[str] = set()
    results: list[tuple[str, str]] = []
    for link in soup.find_all("a", href=True):
        href = link["href"]
        if m := _ARTICLE_HREF.match(href):
            slug, url = m.group(1), f"{BASE_URL}/{m.group(1)}"
        elif not any(_LISTING_CARD.match(c) for c in link.get("class", [])):
            continue
        elif m := _EXTERNAL_HREF.match(href):
            slug, url = m.group(1), href
        else:
            if href.startswith("http") and urlsplit(href).hostname not in _IGNORED_CARD_HOSTS:
                logger.warning("Skipping listing card on an unsupported host: %s", href)
            continue
        if slug not in seen:
            seen.add(slug)
            results.append((slug, url))
    return results


def list_claude_dev() -> list[tuple[str, str]]:
    """Return [(slug, url), ...] for every published post in claude.dev's index.

    Raises if the index lists none: it holds every post, so empty means it moved.
    """
    resp = get_session().get(CLAUDE_DEV_INDEX_URL, timeout=30)
    resp.raise_for_status()
    results = parse_claude_dev_index(resp.json())
    if not results:
        raise RuntimeError(f"{CLAUDE_DEV_INDEX_URL} listed no posts; has its format changed?")
    return results


def parse_claude_dev_index(index: dict) -> list[tuple[str, str]]:
    return [
        (p["slug"], p["url"])
        for p in index.get("posts") or []
        if p.get("slug") and p.get("url") and not p.get("draft")
    ]


def list_anthropic(directory: str) -> list[tuple[str, str]]:
    """Return [(slug, url), ...] for every post on an anthropic.com index page.

    Raises if the page yields none, for the same reason `list_slugs` does.
    """
    url = f"{ANTHROPIC_URL}/{directory}"
    resp = get_session().get(url, timeout=30)
    resp.raise_for_status()
    results = parse_anthropic_index(resp.text, directory)
    if not results:
        raise RuntimeError(f"{url} yielded no posts; has the markup changed?")
    return results


def list_anthropic_sitemap(directory: str) -> list[tuple[str, str]]:
    """Return [(slug, url), ...] for every anthropic.com/<directory>/<slug> in
    its sitemap, which, unlike the index pages, lists every post.

    Only read on a backfill: the sitemap's lastmod is the last edit, so it
    can't date a post, and an index page always carries the newest ones.
    """
    resp = get_session().get(ANTHROPIC_SITEMAP_URL, timeout=30)
    resp.raise_for_status()
    results = parse_anthropic_sitemap(resp.content, directory)
    if not results:
        raise RuntimeError(f"{ANTHROPIC_SITEMAP_URL} lists no {directory} posts")
    return results


def parse_anthropic_sitemap(xml_bytes: bytes, directory: str) -> list[tuple[str, str]]:
    # Deeper paths (/research/team/<name>) are landing pages, not posts.
    prefix = f"{ANTHROPIC_URL}/{directory}/"
    results = []
    for loc_el in ET.fromstring(xml_bytes).iterfind("sm:url/sm:loc", _SITEMAP_NS):
        loc = (loc_el.text or "").strip().rstrip("/")
        slug = loc.removeprefix(prefix)
        if loc.startswith(prefix) and slug and "/" not in slug:
            results.append((slug, loc))
    return results


# A chunk of the Next.js (RSC) payload: a JSON string literal holding part of
# the stream. Chunks can split anywhere, so they're joined before parsing.
_NEXT_PUSH = re.compile(r'self\.__next_f\.push\(\[1,("[^"\\]*(?:\\.[^"\\]*)*")\]\)')
# Where an article object opens in the decoded payload.
_ARTICLE_OPENING = re.compile(r'\{"_id":"[^"\\]*","_type":"article",')


def _next_payload(html_text: str) -> str:
    return "".join(json.loads(m.group(1)) for m in _NEXT_PUSH.finditer(html_text))


def parse_anthropic_index(html_text: str, directory: str) -> list[tuple[str, str]]:
    """Return [(slug, url), ...] for an anthropic.com news or research page.

    Posts come from the Next.js payload embedded in the page, where each is a
    JSON object opening `{"_id":"…","_type":"article",` with `articleType` and
    `slug.current` fields; every such object is decoded whole, so a slug is
    only ever taken from its own post. Both pages carry both types, so only
    the page's own type is kept, and an article with a `linkedUrl` lives
    elsewhere (/features/…, /economic-index), not at /<directory>/<slug>.
    Links in the rendered HTML are added too, so the newest posts don't
    depend on the payload's shape alone, except topic links, which go to
    category pages at the same depth. Deduped, payload order first.

    The Worker reads only those links (the payload is too costly for its CPU
    budget); each page renders links to its newest posts.
    """
    payload = _next_payload(html_text)
    decoder = json.JSONDecoder()
    slugs: list[str] = []
    for m in _ARTICLE_OPENING.finditer(payload):
        try:
            post, _end = decoder.raw_decode(payload, m.start())
        except json.JSONDecodeError:
            continue
        if post.get("articleType") != ANTHROPIC_INDEXES[directory] or post.get("linkedUrl"):
            continue
        slug = (post.get("slug") or {}).get("current")
        if isinstance(slug, str) and slug and "/" not in slug:
            slugs.append(slug)
    href = re.compile(rf"^(?:{re.escape(ANTHROPIC_URL)})?/{directory}/([^/?#]+)/?$")
    for a in BeautifulSoup(html_text, "lxml").find_all("a", href=href):
        if not any(_TOPIC_LINK.match(c) for c in a.get("class", [])):
            slugs.append(href.match(a["href"])[1])
    return [(slug, f"{ANTHROPIC_URL}/{directory}/{slug}") for slug in dict.fromkeys(slugs)]


def discover(backfill: bool = False) -> list[tuple[str, str]]:
    """Return [(slug, url), ...] for every post the indexes list, deduped.

    The claude.com listings come first, so a post one shares with another
    index keeps the listing's URL. Only the claude.com listings paginate: page
    1 unless `backfill`. claude.dev lists every post; anthropic.com's pages
    only the newest, so a backfill adds its sitemap's research posts. Any
    index failing raises, like a listing failure, since a partial view can't
    be trusted.
    """
    found: dict[str, str] = {}
    sources = [
        *(lambda u=u: scrape_all_pages(u) if backfill else list_slugs(u) for u in LISTING_URLS),
        list_claude_dev,
        *(lambda d=d: list_anthropic(d) for d in ANTHROPIC_INDEXES),
    ]
    if backfill:
        sources.append(lambda: list_anthropic_sitemap("research"))
    for i, source in enumerate(sources):
        if i:
            time.sleep(REQUEST_DELAY)
        for slug, url in source():
            found.setdefault(slug, url)
    return list(found.items())


def fetch_post(slug: str, url: str | None = None) -> Post | None:
    """Fetch and parse a single post. Returns None on failure.

    `url` defaults to the on-site article. The parser is chosen from the URL
    after redirects, so a stored claude.com/blog URL lands on the right one, and
    the post's stored `url` is that final URL.
    """
    url = url or f"{BASE_URL}/{slug}"
    try:
        resp = get_session().get(url, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.error("Failed to fetch %s: %s", url, exc)
        return None

    final_url = resp.url
    if final_url.startswith(SKIPPED_URL_PREFIXES):
        logger.info("Skipping %s: it redirects to %s, which isn't a post", url, final_url)
        return None
    parser = _parser_for(final_url)
    if parser is None:
        logger.error("No parser for %s (from %s)", final_url, url)
        return None
    # Bytes, not resp.text: claude.dev sends no charset header, and requests
    # then assumes Latin-1. Given bytes, the parser honors <meta charset>.
    post = parser(BeautifulSoup(resp.content, "lxml"), final_url)
    post["slug"] = slug
    post["html_body"] = strip_classes(post["html_body"])
    for field in ("html_body", "pub_date"):
        if not post[field]:
            logger.warning("No %s for %s; has the markup changed?", field, final_url)
    return post


_TAG = re.compile(r"<[a-zA-Z][^>]*>")
_CLASS_ATTR = re.compile(r' class="([^"]*)"')
_KEPT_CLASS = re.compile(r"footnotes?|reversefootnote|language-[\w-]+")


def strip_classes(body: str) -> str:
    """Drop the sites' CSS classes, ~15% of a feed's size and useless without
    their stylesheets. Kept: the ones `_standardize_footnotes` sets, and code
    languages. Works on the serialized body, where bs4 has escaped any `<` or
    `>` outside tags.
    """

    def kept(m: re.Match[str]) -> str:
        names = [c for c in m[1].split() if _KEPT_CLASS.fullmatch(c)]
        return f' class="{" ".join(names)}"' if names else ""

    return _TAG.sub(lambda tag: _CLASS_ATTR.sub(kept, tag[0]), body)


def _parser_for(url: str):
    parts = urlsplit(url)
    host = parts.netloc.removeprefix("www.")
    if host == "claude.com" and parts.path.startswith("/resources/articles/"):
        return _parse_claude_article
    if host == "claude.dev" and parts.path.startswith("/blog/"):
        return _parse_claude_dev
    if host == "anthropic.com":
        return _parse_anthropic
    return None


def _parse_claude_article(soup: BeautifulSoup, url: str) -> Post:
    """A claude.com/resources/articles page."""
    title_el = soup.find("h1")
    date_str = _extract_detail(soup, "Date")
    pub_date = _parse_date(date_str)
    json_ld = _extract_json_ld(soup)
    return {
        "slug": "",
        "url": url,
        "title": title_el.get_text(strip=True) if title_el else "",
        "date_str": date_str or "",
        "pub_date": pub_date.isoformat() if pub_date else "",
        "categories": _extract_detail_list(soup, "Category", "Categories"),
        "authors": _extract_authors(soup, json_ld),
        "summary": _extract_summary(json_ld),
        "image_url": _extract_image(soup, json_ld),
        "html_body": _extract_body_html(soup),
    }


def _parse_claude_dev(soup: BeautifulSoup, url: str) -> Post:
    """A claude.dev/blog post. The body is `div#body`; the category is a chip above the h1."""
    json_ld = _extract_json_ld(soup)
    body = soup.find("div", id="body")
    chip = soup.find(class_="cat-chip")
    return _external_post(
        soup,
        url,
        json_ld,
        categories=[chip.get_text(strip=True)] if chip and chip.get_text(strip=True) else [],
        bodies=[body] if body else [],
    )


def _module_class(component: str, name: str, *, minified: bool = False) -> re.Pattern[str]:
    """Match a CSS-module class token like `DetailSidebar-module-scss-module__3RcHtG__label`.

    The middle segment is a build hash that changes on redeploys, so match
    around it rather than on the whole token. It can contain `-` (`yAH-gG`).
    `component` and `name` are regexes.

    With `minified`, also match the short form anthropic.com has served since
    November 2026: `3RcHtG_label`, with a leading `_` when the hash starts with
    a digit (`_74-EFW_edge`). It has no component to check, so it is opt-in:
    on anthropic.com a sidebar pattern would match every `…_label`.
    """
    short = r"|_?[A-Za-z0-9-]{6}_" if minified else ""
    return re.compile(rf"^(?:{component}-module-scss-module__[\w-]+__{short})(?:{name})$")


# A link to a category page (/news/product), on topic chips and table rows.
# Minified (since November 2026) it is `wN10Da_link`: any `<hash>_link` token,
# since the component name is gone. Post links' tokens never end in exactly
# `_link` (`bxgyUW_title-link`, `nUeDbq_metaTitleLink`).
_TOPIC_LINK = _module_class("TopicLink", "link", minified=True)


# Since November 2026 anthropic.com serves minified class names (`PA4F1q_body`),
# which keep the hash and local name but drop the component; these patterns
# match both forms, so the component names below only matter for older pages.
_ANTHROPIC_BODY = _module_class("Body", "body", minified=True)
# `MooFootnotes…__footnotes` on launch pages; article pages now also put their
# footnotes in a `…_Footnotes` div after the body.
_ANTHROPIC_FOOTNOTES = _module_class(r"\w+", "[Ff]ootnotes", minified=True)
# Article pages: a summary above the body, and blocks after it, directly under
# <article> (acknowledgments).
_ANTHROPIC_INTRO = _module_class(r"\w+", "IntroSummaryWrap", minified=True)
_ANTHROPIC_SECTION = _module_class(r"\w+", "Section", minified=True)
_ANTHROPIC_SUBJECTS = _module_class("PostDetail", "subjects", minified=True)
# Since October 2026 the page hero holds the category link, and on a research
# post that is a paper elsewhere, the link to it ("Read the paper"). In
# November 2026 the hero's `Metadata` became a `Metalist` <dl> (Published,
# Category or Team, Topics); only the latter two hold links.
_ANTHROPIC_HERO_METADATA = _module_class("ArticleHero", "Meta(?:data|list)", minified=True)
_ANTHROPIC_HERO_ACTIONS = _module_class("Actions", "Actions", minified=True)


def _parse_anthropic(soup: BeautifulSoup, url: str) -> Post:
    """An anthropic.com news, research, or model-launch page.

    All three put the body in a `Body` CSS-module div inside <article>, which
    an intro summary, footnotes and acknowledgments can surround; all are
    taken, in page order. Testimonial cards nest their own `Body` divs, so
    only outermost ones are taken. The hero's action links
    lead the body: for a paper published elsewhere, the body is often empty
    and that link is the post.

    Categories come from the old `PostDetail` subjects list, or on the
    current pages from the hero's links: its category (a news category, or
    the research team), then its topics.
    """
    root = soup.find("article") or soup
    _standardize_footnotes(root)
    parts = [_ANTHROPIC_BODY, _ANTHROPIC_FOOTNOTES, "footnotes", _ANTHROPIC_INTRO]
    bodies = [
        el
        for el in root.find_all(class_=[*parts, _ANTHROPIC_SECTION])
        if not el.find_parent(class_=parts)
        and (el.parent is root or not any(_ANTHROPIC_SECTION.match(c) for c in el["class"]))
    ]
    if not root.find(class_=_ANTHROPIC_BODY):
        bodies = []  # the extras alone would hide a body the parser can't find
    actions = root.find(class_=_ANTHROPIC_HERO_ACTIONS)
    links = actions.find_all("a", href=True) if actions else []
    if links:
        lead = soup.new_tag("p")
        for i, a in enumerate(links):
            if i:
                lead.append(" · ")
            link = soup.new_tag("a", href=a["href"])
            link.string = a.get_text(" ", strip=True)
            lead.append(link)
        bodies.insert(0, lead)
    subjects = soup.find(class_=_ANTHROPIC_SUBJECTS)
    if subjects:
        tags = subjects.find_all("span")
    else:
        tags = [a for m in root.find_all(class_=_ANTHROPIC_HERO_METADATA) for a in m.find_all("a")]
    categories = list(dict.fromkeys(t for t in (el.get_text(strip=True) for el in tags) if t))
    # Some launch pages show the date only as hero text, with no <time>.
    eyebrow = soup.find("p", class_="eyebrow")
    return _external_post(
        soup,
        url,
        _extract_json_ld(soup),
        categories=categories,
        bodies=bodies,
        date_text=eyebrow.get_text(strip=True) if eyebrow else "",
    )


_FOOTNOTE_ID = re.compile(r"^footnote-(\d+)$")
_FOOTNOTE_HREF = re.compile(r"^#footnote-(\d+)$")


def _standardize_footnotes(root) -> None:
    """Rewrite anthropic.com's footnotes, in place, to the markup Markdown
    processors emit, which feed readers recognize:

        <sup id="fnref:1"><a class="footnote" href="#fn:1">1</a></sup>
        <div class="footnotes"><ol><li id="fn:1">… <a class="reversefootnote"
        href="#fnref:1">↩</a></li></ol></div>

    NetNewsWire shows a note in a popover only for `sup > a[href*="#fn"]`, and
    hides the back link there by its class; the site's own `#footnote-1` is
    just a jump link. Miniflux keeps ids on <li> and <sup> but not on <p>,
    where the site puts them.

    A footnotes section with no `footnote-N` ids (older launch pages) is left
    alone. So is a reference whose note is missing.
    """
    notes = {}
    for section in root.find_all(class_=_ANTHROPIC_FOOTNOTES):
        items = section.find_all(id=_FOOTNOTE_ID)
        if not items:
            continue
        ol = _FRAGMENT.new_tag("ol")
        for position, item in enumerate(items, 1):
            n = _FOOTNOTE_ID.match(item["id"])[1]
            notes[n] = _standard_note(item, n)
            if int(n) != position:
                notes[n]["value"] = n
            ol.append(notes[n])
        standard = _FRAGMENT.new_tag("div", attrs={"class": "footnotes", "role": "doc-endnotes"})
        heading = _FRAGMENT.new_tag("h2")
        heading.string = "Footnotes"
        standard.extend([heading, ol])
        section.replace_with(standard)

    ref_ids: dict[str, list[str]] = {n: [] for n in notes}

    def link(ref, sup, n: str) -> None:
        # Only a note's first reference gets the plain id; ids must be unique.
        ref_id = f"fnref:{n}:{len(ref_ids[n])}" if ref_ids[n] else f"fnref:{n}"
        ref_ids[n].append(ref_id)
        ref.attrs = {
            "class": "footnote",
            "href": f"#fn:{n}",
            "role": "doc-noteref",
            "aria-label": f"Footnote {n}",
        }
        (ref if sup.get("id") else sup)["id"] = ref_id

    for ref in root.find_all("a", href=_FOOTNOTE_HREF):
        n = _FOOTNOTE_HREF.match(ref["href"])[1]
        if n in notes:
            in_sup = ref.parent.name == "sup"
            link(ref, ref.parent if in_sup else ref.wrap(_FRAGMENT.new_tag("sup")), n)

    # The site leaves references in captions unlinked. A bare <sup>N</sup> can
    # also be an exponent, so take one only for a note nothing links to.
    for sup in root.find_all("sup"):
        n = sup.get_text(strip=True)
        if ref_ids.get(n) == [] and not sup.find("a") and not sup.find_parent(["a", "li"]):
            ref = _FRAGMENT.new_tag("a")
            ref.string = n
            sup.clear()
            sup.append(ref)
            link(ref, sup, n)

    for n, note in notes.items():
        paragraphs = note.find_all("p", recursive=False)
        for ref_id in ref_ids[n]:
            back = _FRAGMENT.new_tag(
                "a",
                attrs={
                    "class": "reversefootnote",
                    "href": f"#{ref_id}",
                    "role": "doc-backlink",
                    "aria-label": f"Back to reference {n}",
                },
            )
            back.string = "↩"
            (paragraphs[-1] if paragraphs else note).extend([" ", back])


def _standard_note(item, n: str):
    """An <li> with a footnote's content, minus its printed number and back link."""
    for back in item.find_all(attrs={"role": "doc-backlink"}):
        back.decompose()
    label = item.find(["span", "sup"])
    if label and label.get_text(strip=True).lstrip("0") == n:
        label.decompose()
    for span in item.find_all("span"):
        if not span.contents:
            span.decompose()  # held the back link
    li = _FRAGMENT.new_tag("li", id=f"fn:{n}")
    if item.name == "p":
        paragraph = _FRAGMENT.new_tag("p")
        paragraph.extend(list(item.contents))
        li.append(paragraph)
    else:
        # Launch pages: <li><div class="…_text"><p>…</p></div></li>.
        only = item.find("div", recursive=False)
        li.extend(list((only or item).contents))
    return li


def _external_post(
    soup: BeautifulSoup,
    url: str,
    json_ld: dict,
    *,
    categories: list[str],
    bodies: list,
    date_text: str = "",
) -> Post:
    """Fields every off-site host exposes the same way: JSON-LD and OpenGraph
    metadata, falling back to <time>, then `date_text`, and <h1>.

    A page that publishes a real time of day (anthropic.com news does) gets it
    as a precise pub_date. Midnight UTC is treated as date-only.
    """
    title = (
        html.unescape(json_ld.get("headline") or "").strip()
        or _meta(soup, "og:title")
        or (soup.find("h1").get_text(" ", strip=True) if soup.find("h1") else "")
    )
    time_el = soup.find("time", datetime=True)
    published = _parse_iso(
        json_ld.get("datePublished")
        or _meta(soup, "article:published_time")
        or (time_el["datetime"] if time_el else "")
    ) or _parse_date(date_text)
    post: Post = {
        "slug": "",
        "url": url,
        "title": title,
        "date_str": f"{published:%B} {published.day}, {published.year}" if published else "",
        "pub_date": published.isoformat() if published else "",
        "categories": categories,
        "authors": _extract_authors(soup, json_ld),
        "summary": _extract_summary(json_ld) or _meta(soup, "og:description"),
        "image_url": _extract_image(soup, json_ld),
        "html_body": "".join(_clean_external_body(b, url) for b in bodies),
    }
    if published and published != published.replace(hour=0, minute=0, second=0):
        post["pub_date_precise"] = True
    return post


def _meta(soup: BeautifulSoup, prop: str) -> str:
    el = soup.find("meta", attrs={"property": prop})
    return (el.get("content") or "").strip() if el else ""


def _parse_iso(value: str) -> datetime | None:
    """Parse an ISO date or datetime to UTC, whole seconds."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        logger.warning("Could not parse date: %r", value)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).replace(microsecond=0)


_HIDDEN_STYLE = re.compile(r"\s*visibility:\s*hidden;?\s*")
_URL_ATTRS = ("href", "src", "poster")


def _clean_external_body(el, base_url: str) -> str:
    """Make an off-site body safe to lift into a feed: drop interactive
    controls, swap inline SVG figures for a link, show what the site hides
    until it scrolls into view, and make relative URLs absolute (both hosts
    serve images and video from root-relative paths, which a feed reader would
    resolve against the wrong site).
    """
    for junk in el.find_all(["button", "script", "style", "noscript", "input"]):
        junk.decompose()
    _replace_svg_figures(el, base_url)
    for tag in [el, *el.find_all(True)]:
        if _HIDDEN_STYLE.fullmatch(tag.get("style") or ""):
            del tag["style"]
        for attr in _URL_ATTRS:
            if tag.get(attr) and not tag[attr].startswith("#"):
                tag[attr] = urljoin(base_url, tag[attr])
        if tag.get("srcset"):
            tag["srcset"] = ", ".join(
                " ".join([urljoin(base_url, part.split()[0]), *part.split()[1:]])
                for part in tag["srcset"].split(", ")
                if part.strip()
            )
    return str(el)


def _replace_svg_figures(el, base_url: str) -> None:
    """Replace each inline SVG chart or diagram with a link to the original.

    Feed readers sanitize SVG away (Miniflux drops the tags and keeps their
    text, leaving stray axis labels), and these charts are styled by the
    site's stylesheet, so they wouldn't render standalone anyway. A chart's
    drawing is the SVG itself, or the `role="img"` wrapper claude.dev puts
    around it; that wrapper's aria-label is a prose description of the chart,
    which is kept. Any other SVG (icons, avatars, anything inside a link, or
    hidden from screen readers without such a wrapper) is decoration and just
    removed.
    """
    host = urlsplit(base_url).netloc.removeprefix("www.")
    for svg in el.find_all("svg"):
        if svg.decomposed or el not in svg.parents:
            continue  # inside a drawing already replaced
        drawing = svg.find_parent(attrs={"role": "img", "aria-label": True})
        if drawing is None and (
            svg.get("aria-hidden") == "true"
            or svg.find_parent(attrs={"aria-hidden": "true"})
            or svg.find_parent("a")  # a link's icon, e.g. a footnote's back-arrow
        ):
            svg.decompose()
            continue
        drawing = drawing or svg
        placeholder = _FRAGMENT.new_tag("p")
        if drawing is not svg:
            description = _FRAGMENT.new_tag("em")
            description.string = drawing["aria-label"].strip()
            placeholder.append(description)
            placeholder.append(" ")
        link = _FRAGMENT.new_tag("a", href=base_url)
        link.string = f"View this chart on {host}"
        placeholder.append(link)
        drawing.replace_with(placeholder)


_FRAGMENT = BeautifulSoup("", "lxml")


def _extract_body_html(soup: BeautifulSoup) -> str:
    """Concatenate a post's article body.

    The rich-text body is a `text-rich-text--article` div. Posts seen so far
    have exactly one, but take every one in document order: the old Webflow
    site split long posts into several, and grabbing only the first silently
    truncated them.
    """
    return "".join(str(div) for div in soup.find_all("div", class_="text-rich-text--article"))


_SIDEBAR_LABEL = _module_class("DetailSidebar", "label")
_SIDEBAR_VALUE = _module_class("DetailSidebar", "value")


def _extract_detail(soup: BeautifulSoup, *labels: str) -> str:
    """Pull the text of the post sidebar item with one of the given labels."""
    for label_el in soup.find_all(class_=_SIDEBAR_LABEL):
        if label_el.get_text(strip=True) in labels:
            value_el = label_el.find_next_sibling(class_=_SIDEBAR_VALUE)
            return value_el.get_text(strip=True) if value_el else ""
    return ""


def _extract_detail_list(soup: BeautifulSoup, *labels: str) -> list[str]:
    """Pull a multi-valued sidebar item: its links' texts, else its comma-separated text."""
    for label_el in soup.find_all(class_=_SIDEBAR_LABEL):
        if label_el.get_text(strip=True) not in labels:
            continue
        value_el = label_el.find_next_sibling(class_=_SIDEBAR_VALUE)
        if value_el is None:
            return []
        links = value_el.find_all("a")
        texts = (
            [a.get_text(strip=True) for a in links]
            if links
            else value_el.get_text(strip=True).split(",")
        )
        return [t.strip() for t in texts if t.strip()]
    return []


def _extract_authors(soup: BeautifulSoup, json_ld: dict) -> list[str]:
    """Person names from JSON-LD, falling back to the sidebar's Author(s) item.

    anthropic.com credits the Organization on every post; that isn't a byline.
    """
    raw = json_ld.get("author") or []
    if isinstance(raw, dict):
        raw = [raw]
    names = [
        html.unescape(a.get("name") or "").strip()
        for a in raw
        if isinstance(a, dict) and a.get("@type") != "Organization"
    ]
    names = [n for n in names if n]
    return names or _extract_detail_list(soup, "Author", "Authors")


_ARTICLE_LD_TYPES = {"BlogPosting", "NewsArticle", "Article"}


def _extract_json_ld(soup: BeautifulSoup) -> dict:
    """Return the article JSON-LD block for a post, or {} if absent/invalid.

    It may be a top-level object or an entry in an @graph.
    """
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except json.JSONDecodeError, TypeError:
            continue
        if not isinstance(data, dict):
            continue
        for item in data.get("@graph") or [data]:
            if isinstance(item, dict) and item.get("@type") in _ARTICLE_LD_TYPES:
                return item
    return {}


def _extract_summary(json_ld: dict) -> str:
    """Short teaser for RSS <description>, from JSON-LD (HTML-entity-decoded)."""
    return html.unescape(json_ld.get("description") or "").strip()


def _extract_image(soup: BeautifulSoup, json_ld: dict) -> str:
    """Per-post image: last non-empty og:image, falling back to JSON-LD image.

    The old Webflow site emitted an empty og:image placeholder before the real
    one, so the last non-empty value is the one to use.
    """
    og_images = [
        (m.get("content") or "").strip()
        for m in soup.find_all("meta", attrs={"property": "og:image"})
    ]
    og_images = [u for u in og_images if u]
    if og_images:
        return og_images[-1]
    return (json_ld.get("image") or "").strip()


_DATE_FORMATS = ["%B %d, %Y", "%b %d, %Y"]


def _parse_date(date_str: str) -> datetime | None:
    if not date_str:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(date_str.strip(), fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    logger.warning("Could not parse date: %r", date_str)
    return None


def _parse_sitemap(xml_bytes: bytes) -> dict[str, datetime]:
    """Return {slug: lastmod} for direct article entries in a sitemap.

    Webflow bumped a page's <lastmod> on each CMS publish, which gave genuine
    time-of-day precision (unlike the dynamically-rendered Last-Modified HTTP
    header on claude.com, which just reflects when that particular response was
    cache-filled). Since the move to /resources/articles the sitemap lists
    articles without <lastmod>, so this currently finds nothing; it is kept so
    precise times come back if the site starts emitting them again.
    """
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        logger.error("Failed to parse sitemap: %s", exc)
        return {}

    prefix = f"{BASE_URL}/"
    lastmods: dict[str, datetime] = {}
    for url_el in root.findall("sm:url", _SITEMAP_NS):
        loc_el = url_el.find("sm:loc", _SITEMAP_NS)
        lastmod_el = url_el.find("sm:lastmod", _SITEMAP_NS)
        if loc_el is None or lastmod_el is None:
            continue
        loc = (loc_el.text or "").strip()
        if not loc.startswith(prefix):
            continue
        slug = loc[len(prefix) :]
        if not slug or "/" in slug:
            continue
        try:
            lastmods[slug] = datetime.fromisoformat(
                (lastmod_el.text or "").strip().replace("Z", "+00:00")
            )
        except ValueError:
            continue
    return lastmods


def fetch_sitemap_lastmods() -> dict[str, datetime]:
    """Fetch and parse claude.com/sitemap.xml. Returns {} on failure."""
    try:
        resp = get_session().get(SITEMAP_URL, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.error("Failed to fetch sitemap: %s", exc)
        return {}
    return _parse_sitemap(resp.content)


def scrape_all_pages(
    listing: str = LISTING_URLS[0], max_pages: int = 40, delay: float = REQUEST_DELAY
) -> list[tuple[str, str]]:
    """Walk a listing's pages and return unique (slug, url) pairs.

    `?page=N` is cumulative ("load more"): it renders every card up to page N,
    and past the end it keeps rendering the full list. So stop at the first
    page that adds nothing new rather than waiting for an empty one.
    """
    all_slugs: dict[str, str] = {}
    for page in range(1, max_pages + 1):
        logger.info("Fetching %s page %d", listing, page)
        before = len(all_slugs)
        for slug, url in list_slugs(listing, page):
            all_slugs.setdefault(slug, url)
        if len(all_slugs) == before:
            logger.info("Page %d added no new slugs, stopping.", page)
            break
        if page < max_pages:
            time.sleep(delay)
    return list(all_slugs.items())


def fetch_text(url: str, timeout: int = 30) -> str | None:
    """Fetch a URL as text, returning None on any failure.

    Used to recover published state from GitHub Pages when the Actions cache
    misses. A failure here is recoverable (the caller falls back to a
    re-scrape), so unlike a listing-page failure it must not crash the run.
    """
    try:
        resp = get_session().get(url, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Could not fetch %s: %s", url, exc)
        return None
    return resp.text
