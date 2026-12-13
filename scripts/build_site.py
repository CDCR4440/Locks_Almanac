#!/usr/bin/env python3
"""Build a static embed page from the Colofornia Dreaming Substack.

Posts are downloaded directly from Substack (no rss2json or other
third-party proxy). The RSS feed is preferred. If Cloudflare challenges
that host, the script reads Substack's archive JSON, then the same posts
from the public profile API on substack.com, then opens the URL in Chrome
when Playwright is installed. If Substack cannot be reached at all and a
previous page is already in site/, the build keeps that page and exits
successfully.
Output is a self-contained HTML page meant to be iframed: no scripts, no
frame-busting, styling in the page itself.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

FEED_URL = "https://coloforniadreaming.substack.com/feed"
# Substack rejects ?offset=0 with HTTP 400, and the body is {"posts": [...]}
# rather than a bare list. Limit is enough for the latest page of posts.
ARCHIVE_URL = "https://coloforniadreaming.substack.com/api/v1/archive?sort=new&limit=12"
# GitHub's servers are shown a Cloudflare challenge on the publication host.
# The same posts are public on substack.com itself. 562145392 is the
# Colofornia Dreaming profile id from https://substack.com/@coloforniadreaming.
PROFILE_POSTS_URL = (
    "https://substack.com/api/v1/profile/posts?profile_user_id=562145392&limit=12"
)
SUBSCRIBE_EMBED_URL = "https://coloforniadreaming.substack.com/embed"
PUBLICATION_URL = "https://coloforniadreaming.substack.com"
DEFAULT_TITLE = "Colofornia Dreaming"
PAGE_URL = "https://cdcr4440.github.io/Locks_Almanac/"
PAGE_TITLE = "Lock's Almanac — Latest essays from Colofornia Dreaming"
PAGE_DESCRIPTION = (
    "Lock's Almanac: latest Colofornia Dreaming essays on the Republic, "
    "the Constitution, and the right to keep and bear arms, with a Substack subscribe form."
)
# Wiki share card (1200x630), already published at coloforniadreaming.info.
SHARE_IMAGE_URL = "https://coloforniadreaming.info/assets/images/social-card.png"
MAX_POSTS = 10
# Substack sits behind Cloudflare. A browser User-Agent is still a direct fetch.
# GitHub-hosted runners often also need a browser TLS fingerprint (curl_cffi).
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
ROOT = Path(__file__).resolve().parents[1]
SITE_DIR = ROOT / "site"
TAG_RE = re.compile(r"<[^>]+>")
FRAME_BUST_RE = re.compile(r"top\.location|parent\.location|frameElement|framebust", re.I)


@dataclass(frozen=True)
class Post:
    title: str
    url: str
    published: datetime | None
    summary: str


@dataclass(frozen=True)
class Feed:
    title: str
    posts: list[Post]


def _looks_like_feed(body: bytes) -> bool:
    head = body.lstrip(b"\xef\xbb\xbf \t\r\n")[:200].lower()
    if head.startswith(b"<!doctype") or head.startswith(b"<html"):
        return False
    return head.startswith(b"<?xml") or head.startswith(b"<rss") or head.startswith(b"<feed")


def _looks_like_json(body: bytes) -> bool:
    head = body.lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"["):
        return True
    if not head.startswith(b"{"):
        return False
    return head[1:].lstrip().startswith(b'"')


def _acceptable(body: bytes) -> bool:
    return _looks_like_feed(body) or _looks_like_json(body)


def _usable(body: bytes) -> bool:
    """True only when the bytes actually parse as RSS or JSON."""
    cleaned = body.lstrip(b"\xef\xbb\xbf \t\r\n")
    if _looks_like_feed(cleaned):
        try:
            ET.fromstring(cleaned)
        except ET.ParseError:
            return False
        return True
    if _looks_like_json(cleaned):
        try:
            json.loads(cleaned)
        except json.JSONDecodeError:
            return False
        return True
    return False


def _snippet(body: bytes) -> str:
    return body[:160].decode("utf-8", "replace").replace("\n", " ")


def _posts_payload(body: bytes) -> bool:
    """True when the body is an RSS feed with items, or Substack's post JSON.

    A Cloudflare "Just a moment..." page is HTML. Challenge endpoints also
    return small JSON objects. Neither of those is a post list.
    """
    cleaned = body.lstrip(b"\xef\xbb\xbf \t\r\n")
    if _looks_like_feed(cleaned):
        try:
            root = ET.fromstring(cleaned)
        except ET.ParseError:
            return False
        return any(element.tag.rsplit("}", 1)[-1] == "item" for element in root.iter())
    if not _looks_like_json(cleaned):
        return False
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        return False
    posts = data.get("posts") if isinstance(data, dict) else data
    if not isinstance(posts, list):
        return False
    return any(isinstance(item, dict) and str(item.get("title") or "").strip() for item in posts)


def fetch_with_urllib(url: str) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "application/rss+xml, application/xml, text/xml, application/json;q=0.9, */*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = _snippet(exc.read())
        raise RuntimeError(f"python HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"python request failed: {exc}") from exc
    if not _acceptable(body):
        raise RuntimeError(f"python response was not a feed: {_snippet(body)}")
    return body


def fetch_with_curl(url: str) -> bytes:
    """Direct download with curl. Used when Python's HTTP client is rejected."""
    if shutil.which("curl") is None:
        raise RuntimeError("curl is not installed")
    result = subprocess.run(
        [
            "curl",
            "-sS",
            "-L",
            "--compressed",
            "--max-time",
            "40",
            "-A",
            BROWSER_UA,
            "-H",
            "Accept: application/rss+xml, application/xml, text/xml, application/json;q=0.9, */*;q=0.8",
            "-H",
            "Accept-Language: en-US,en;q=0.9",
            "-w",
            "\n%{http_code}",
            url,
        ],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", "replace")[:200]
        raise RuntimeError(f"curl failed ({result.returncode}): {err}")
    raw = result.stdout
    if b"\n" not in raw:
        raise RuntimeError("curl returned no status code")
    body, _, status = raw.rpartition(b"\n")
    code = status.decode("ascii", "replace").strip()
    if code != "200" or not _acceptable(body):
        raise RuntimeError(f"curl HTTP {code}: {_snippet(body)}")
    return body


def fetch_with_curl_cffi(url: str) -> bytes:
    """Direct download with a browser TLS fingerprint. Optional dependency.

    Leave the impersonated browser's own headers in place so the TLS
    fingerprint and the header set stay consistent.
    """
    try:
        from curl_cffi import requests as curl_requests
    except ImportError as exc:
        raise RuntimeError("curl_cffi is not installed") from exc

    profiles = ("chrome152", "firefox155")
    errors: list[str] = []
    for profile in profiles:
        try:
            response = curl_requests.get(url, impersonate=profile, timeout=40)
        except Exception as exc:
            errors.append(f"{profile}: {exc}")
            continue
        body = response.content or b""
        if response.status_code == 200 and _acceptable(body):
            return body
        errors.append(f"{profile} HTTP {response.status_code}: {_snippet(body)}")
    raise RuntimeError("curl_cffi " + "; ".join(errors))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, name: str) -> str:
    for child in element:
        if _local(child.tag) == name and child.text:
            return child.text.strip()
    return ""


def _safe_http_url(url: str) -> str | None:
    cleaned = url.strip()
    if cleaned.startswith("https://") or cleaned.startswith("http://"):
        return cleaned
    return None


def _plain_text(value: str) -> str:
    text = TAG_RE.sub(" ", value)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _truncate(text: str, limit: int = 160) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(".,;:")
    if not cut:
        cut = text[:limit].rstrip()
    return cut + "…"


def parse_pub_date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_feed(xml_bytes: bytes) -> Feed:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise RuntimeError(f"Substack feed was not valid RSS: {exc}") from exc

    channel = next((child for child in root if _local(child.tag) == "channel"), None)
    if channel is None:
        raise RuntimeError("Substack feed has no channel")

    title = _plain_text(_child_text(channel, "title")) or DEFAULT_TITLE
    posts: list[Post] = []
    for item in channel:
        if _local(item.tag) != "item":
            continue
        item_title = _plain_text(_child_text(item, "title"))
        url = _safe_http_url(_child_text(item, "link"))
        if not item_title or url is None:
            continue
        posts.append(
            Post(
                title=item_title,
                url=url,
                published=parse_pub_date(_child_text(item, "pubDate")),
                summary=_truncate(_plain_text(_child_text(item, "description"))),
            )
        )
    return Feed(title=title, posts=select_posts(posts))


def select_posts(posts: list[Post], limit: int = MAX_POSTS) -> list[Post]:
    """Newest first. Undated items stay at the end. Cap at the latest `limit`."""

    def sort_key(post: Post) -> tuple[int, float]:
        if post.published is None:
            return (1, 0.0)
        return (0, -post.published.timestamp())

    return sorted(posts, key=sort_key)[:limit]


def parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _archive_post_list(data: object) -> list:
    """Accept the current {"posts": [...]} body and the older bare list."""
    if isinstance(data, dict):
        data = data.get("posts")
    if not isinstance(data, list):
        raise RuntimeError("Substack archive was not a list of posts")
    return data


def parse_archive(payload: bytes) -> Feed:
    """Substack's public archive. Same posts as the RSS feed, as JSON."""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Substack archive was not valid JSON: {exc}") from exc

    posts: list[Post] = []
    for item in _archive_post_list(data):
        if not isinstance(item, dict):
            continue
        item_title = _plain_text(str(item.get("title") or ""))
        url = _safe_http_url(str(item.get("canonical_url") or ""))
        if url is None:
            slug = str(item.get("slug") or "").strip()
            if slug and all(part not in slug for part in ("/", " ", "..")):
                url = f"{PUBLICATION_URL}/p/{slug}"
        if not item_title or url is None:
            continue
        summary = _truncate(_plain_text(str(item.get("subtitle") or item.get("description") or "")))
        posts.append(
            Post(
                title=item_title,
                url=url,
                published=parse_iso(str(item.get("post_date") or "")),
                summary=summary,
            )
        )
    return Feed(title=DEFAULT_TITLE, posts=select_posts(posts))


def _extract_payload(document: str) -> bytes | None:
    """Pull RSS or JSON out of a browser document, including Chrome's XML view."""
    match = re.search(r"(<\?xml[\s\S]*</rss>)", document, re.I)
    if match is None:
        match = re.search(r"(<rss[\s\S]*</rss>)", document, re.I)
    if match is not None:
        return match.group(1).encode()
    stripped = re.sub(r"<[^>]+>", " ", document)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    start_candidates = [index for index in (stripped.find("["), stripped.find("{")) if index >= 0]
    if not start_candidates:
        return None
    candidate = stripped[min(start_candidates) :].encode()
    if _acceptable(candidate):
        return candidate
    return None


def _browser_driver():
    """Prefer Patchright. It drives Chrome without Playwright's automation signals.

    Cloudflare on Substack leaves the stock Playwright build on the
    "Just a moment..." page when the request comes from GitHub's servers.
    """
    try:
        from patchright.sync_api import sync_playwright

        return sync_playwright, "patchright"
    except ImportError:
        pass
    try:
        from playwright.sync_api import sync_playwright

        return sync_playwright, "playwright"
    except ImportError:
        return None, ""


def _playwright_installed() -> bool:
    driver, _name = _browser_driver()
    return driver is not None


def _installed_chrome_version() -> str:
    binary = (
        shutil.which("google-chrome")
        or shutil.which("google-chrome-stable")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )
    if binary is None:
        return "156.0.0.0"
    try:
        out = subprocess.check_output([binary, "--version"], text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "156.0.0.0"
    match = re.search(r"(\d+\.\d+\.\d+\.\d+)", out)
    return match.group(1) if match else "156.0.0.0"


def _desktop_user_agent(version: str) -> str:
    return (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{version} Safari/537.36"
    )


def _launch_browser(playwright, headed: bool):
    """Use the machine's Chrome when it is installed, then Playwright's Chromium.

    GitHub-hosted runners ship Google Chrome. That binary can run the
    JavaScript on Cloudflare's challenge page. A bare HTTP client cannot.
    Headed mode (used when a display or Xvfb is available) does not advertise
    itself as HeadlessChrome, which Cloudflare treats as a bot.
    """
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
    ]
    errors: list[str] = []
    attempts: tuple[dict, ...] = ({"channel": "chrome"}, {})
    for extra in attempts:
        try:
            return playwright.chromium.launch(
                headless=not headed,
                args=args,
                ignore_default_args=["--enable-automation"],
                **extra,
            )
        except Exception as exc:
            label = extra.get("channel", "chromium")
            errors.append(f"{label}: {exc}")
    raise RuntimeError("could not launch a browser: " + "; ".join(errors))


def _hide_headless_client_hints(page, version: str) -> None:
    """Replace the HeadlessChrome client hints. Ignore CDP mismatches."""
    major = version.split(".", 1)[0]
    user_agent = _desktop_user_agent(version)
    try:
        session = page.context.new_cdp_session(page)
        session.send(
            "Network.setUserAgentOverride",
            {
                "userAgent": user_agent,
                "acceptLanguage": "en-US,en",
                "platform": "Linux",
                "userAgentMetadata": {
                    "brands": [
                        {"brand": "Chromium", "version": major},
                        {"brand": "Google Chrome", "version": major},
                        {"brand": "Not.A/Brand", "version": "99"},
                    ],
                    "fullVersionList": [
                        {"brand": "Chromium", "version": version},
                        {"brand": "Google Chrome", "version": version},
                        {"brand": "Not.A/Brand", "version": "99.0.0.0"},
                    ],
                    "fullVersion": version,
                    "platform": "Linux",
                    "platformVersion": "6.8.0",
                    "architecture": "x86",
                    "model": "",
                    "mobile": False,
                    "bitness": "64",
                    "wow64": False,
                },
            },
        )
    except Exception as exc:
        print(f"browser client-hint override skipped: {exc}", flush=True)


def _nudge_cloudflare(page) -> None:
    """Click the Cloudflare checkbox when the challenge page shows one."""
    try:
        page.mouse.move(420, 320)
        widget = page.locator("iframe[src*='challenges.cloudflare.com']")
        if widget.count() == 0:
            return
        box = widget.first.bounding_box()
        if not box:
            return
        page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
    except Exception:
        return


def fetch_with_playwright(url: str) -> bytes:
    """Open the Substack URL in Chrome and keep the response after any challenge."""
    sync_playwright, driver_name = _browser_driver()
    if sync_playwright is None:
        raise RuntimeError("patchright is not installed")

    headed = bool(os.environ.get("DISPLAY"))
    print(
        f"Opening {url} in {'headed' if headed else 'headless'} Chrome via {driver_name}. "
        "Direct download did not return posts.",
        flush=True,
    )
    found: list[bytes] = []

    def remember(body: bytes) -> None:
        if body and _posts_payload(body):
            found.append(body.lstrip(b"\xef\xbb\xbf"))

    with sync_playwright() as playwright:
        browser = _launch_browser(playwright, headed=headed)
        try:
            context_kwargs: dict = {
                "locale": "en-US",
                "viewport": {"width": 1366, "height": 768},
            }
            # Headless Chrome's default user agent contains "HeadlessChrome".
            # Cloudflare serves the challenge page and then refuses to clear it.
            chrome_version = _installed_chrome_version()
            if not headed:
                context_kwargs["user_agent"] = _desktop_user_agent(chrome_version)
            context = browser.new_context(**context_kwargs)
            # Patchright already hides the automation flag. An extra override
            # is itself a signal, so only the stock Playwright driver needs it.
            if driver_name != "patchright":
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )
            page = context.new_page()
            if not headed:
                _hide_headless_client_hints(page, chrome_version)

            def on_response(response) -> None:
                try:
                    remember(response.body())
                except Exception:
                    return

            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            # A challenge that is going to clear does so in a few seconds.
            for attempt in range(8):
                if found:
                    return found[-1]
                extracted = _extract_payload(page.content())
                if extracted is not None and _posts_payload(extracted):
                    return extracted
                title = ""
                try:
                    title = page.title()
                except Exception:
                    title = ""
                if "moment" in title.lower() and attempt % 3 == 1:
                    _nudge_cloudflare(page)
                print(f"browser waiting: title={title!r}", flush=True)
                page.wait_for_timeout(2000)
            raise RuntimeError(
                f"browser did not return posts: title={page.title()!r} "
                f"page={_snippet(page.content().encode())}"
            )
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"browser request failed: {exc}") from exc
        finally:
            browser.close()


def load_posts(use_browser: bool = False) -> tuple[Feed, str]:
    """Prefer the RSS feed. Fall back to Substack's own archive if it is challenged."""
    sources = (
        ("rss", FEED_URL, parse_feed),
        ("archive", ARCHIVE_URL, parse_archive),
        ("profile", PROFILE_POSTS_URL, parse_archive),
    )
    # Plain clients first. Chrome is only opened when those are challenged,
    # and only if Playwright is installed (or the caller asked for it).
    rounds: list[tuple] = [
        (fetch_with_urllib, fetch_with_curl),
        (fetch_with_curl_cffi,),
    ]
    if use_browser or _playwright_installed():
        rounds.append((fetch_with_playwright,))
    errors: list[str] = []
    for fetchers in rounds:
        for label, url, parser in sources:
            try:
                body, via = fetch_bytes(url, fetchers)
                feed = parser(body)
            except RuntimeError as exc:
                errors.append(f"{label}: {exc}")
                # The publication host and substack.com sit behind the same
                # challenge. When Chrome cannot clear it, the other URLs will not either.
                if fetchers == (fetch_with_playwright,) and "Just a moment" in str(exc):
                    break
                continue
            if not feed.posts:
                errors.append(f"{label}: no posts")
                continue
            print(f"Source: {label} via {via} ({url})")
            return feed, url
    raise RuntimeError("Could not read posts from Substack. " + " | ".join(errors))


def fetch_bytes(url: str, fetchers: tuple) -> tuple[bytes, str]:
    errors: list[str] = []
    for fetcher in fetchers:
        try:
            return fetcher(url), fetcher.__name__
        except RuntimeError as exc:
            errors.append(str(exc)[:300])
    raise RuntimeError("; ".join(errors))


def format_date(when: datetime) -> str:
    return f"{when.strftime('%B')} {when.day}, {when.year}"


def render_posts(posts: list[Post]) -> str:
    if not posts:
        return '<p class="empty">No posts were found in the feed.</p>'

    items: list[str] = []
    for index, post in enumerate(posts, start=1):
        summary = f'<span class="dek">{html.escape(post.summary)}</span>' if post.summary else ""
        if post.published is not None:
            meta = (
                f'<time datetime="{post.published.strftime("%Y-%m-%d")}">'
                f"{html.escape(format_date(post.published))}</time>"
            )
        else:
            meta = "<span>Date unavailable</span>"
        items.append(
            "\n".join(
                [
                    '<li class="post">',
                    f'  <a href="{html.escape(post.url, quote=True)}" target="_blank" rel="noopener noreferrer">',
                    f'    <span class="num">{index:02d}</span>',
                    '    <span class="body">',
                    f'      <span class="title">{html.escape(post.title)}</span>',
                    f"      {summary}" if summary else "",
                    f'      <span class="meta">{meta}<span class="visually-hidden">Opens in a new tab</span></span>',
                    "    </span>",
                    "  </a>",
                    "</li>",
                ]
            )
        )
    return '<ol class="posts">\n' + "\n".join(items) + "\n</ol>"


def render_page(feed: Feed, generated_at: datetime, source_url: str = FEED_URL) -> str:
    generated = generated_at.astimezone(timezone.utc)
    stamp = f"{format_date(generated)} at {generated.strftime('%H:%M')} UTC"
    posts_html = render_posts(feed.posts)
    title = feed.title or DEFAULT_TITLE
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(PAGE_TITLE)}</title>
  <meta name="description" content="{html.escape(PAGE_DESCRIPTION, quote=True)}">
  <meta name="referrer" content="strict-origin-when-cross-origin">
  <link rel="canonical" href="{PAGE_URL}">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="Colofornia Dreaming">
  <meta property="og:title" content="{html.escape(PAGE_TITLE, quote=True)}">
  <meta property="og:description" content="{html.escape(PAGE_DESCRIPTION, quote=True)}">
  <meta property="og:url" content="{PAGE_URL}">
  <meta property="og:image" content="{SHARE_IMAGE_URL}">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:locale" content="en_US">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:site" content="@CDCR4440">
  <meta name="twitter:title" content="{html.escape(PAGE_TITLE, quote=True)}">
  <meta name="twitter:description" content="{html.escape(PAGE_DESCRIPTION, quote=True)}">
  <meta name="twitter:image" content="{SHARE_IMAGE_URL}">
  <!-- Generated from {html.escape(source_url)}. {html.escape(stamp)}. Do not edit by hand. -->
  <style>
    :root {{
      --paper: #f3eee4;
      --ink: #1c1916;
      --muted: #5c564c;
      --line: #d8d0c3;
      --accent: #7c2d2d;
    }}
    * {{ box-sizing: border-box; }}
    html {{
      background: var(--paper);
      color: var(--ink);
      color-scheme: light;
    }}
    body {{
      margin: 0;
      font-family: Georgia, "Iowan Old Style", "Palatino Linotype", Palatino, "Times New Roman", serif;
      line-height: 1.45;
    }}
    .wrap {{
      max-width: 40rem;
      margin: 0 auto;
      padding: 1.25rem 1.15rem 1.6rem;
    }}
    header {{
      border-bottom: 1px solid var(--ink);
      padding-bottom: 0.8rem;
      margin-bottom: 0.15rem;
    }}
    .kicker {{
      margin: 0;
      font-family: system-ui, "Segoe UI", sans-serif;
      font-size: 0.72rem;
      letter-spacing: 0.16em;
      text-transform: uppercase;
      color: var(--accent);
    }}
    h1 {{
      font-weight: normal;
      font-size: 1.9rem;
      line-height: 1.15;
      margin: 0.25rem 0 0.35rem;
    }}
    .lede {{
      margin: 0;
      color: var(--muted);
      font-size: 1rem;
    }}
    .posts {{
      list-style: none;
      margin: 0;
      padding: 0;
    }}
    .post a {{
      display: grid;
      grid-template-columns: 2rem 1fr;
      gap: 0.15rem 0.7rem;
      padding: 0.85rem 0.15rem;
      border-bottom: 1px solid var(--line);
      text-decoration: none;
      color: inherit;
    }}
    .post a:hover .title,
    .post a:focus-visible .title {{
      color: var(--accent);
    }}
    .post a:focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}
    .num {{
      font-family: system-ui, "Segoe UI", sans-serif;
      font-size: 0.75rem;
      letter-spacing: 0.04em;
      color: var(--accent);
      padding-top: 0.28rem;
    }}
    .title {{
      display: block;
      font-size: 1.18rem;
      line-height: 1.25;
    }}
    .dek {{
      display: block;
      margin-top: 0.22rem;
      color: var(--muted);
      font-size: 0.95rem;
    }}
    .meta {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.35rem 0.75rem;
      margin-top: 0.35rem;
      font-family: system-ui, "Segoe UI", sans-serif;
      font-size: 0.75rem;
      letter-spacing: 0.01em;
      color: var(--muted);
    }}
    .visually-hidden {{
      position: absolute;
      width: 1px;
      height: 1px;
      padding: 0;
      margin: -1px;
      overflow: hidden;
      clip: rect(0, 0, 0, 0);
      white-space: nowrap;
      border: 0;
    }}
    .empty {{
      color: var(--muted);
    }}
    .subscribe {{
      margin-top: 1.35rem;
    }}
    .subscribe h2 {{
      font-weight: normal;
      font-size: 1.35rem;
      margin: 0 0 0.3rem;
    }}
    .subscribe p {{
      margin: 0 0 0.75rem;
      color: var(--muted);
      font-size: 0.98rem;
    }}
    .subscribe iframe {{
      display: block;
      width: 100%;
      max-width: 480px;
      height: 320px;
      border: 1px solid #EEE;
      background: #fff;
    }}
    footer {{
      margin-top: 1rem;
      font-family: system-ui, "Segoe UI", sans-serif;
      font-size: 0.75rem;
      color: var(--muted);
    }}
    footer a {{
      color: var(--accent);
    }}
  </style>
</head>
<body>
  <main class="wrap">
    <header>
      <p class="kicker">{html.escape(title)}</p>
      <h1>Latest writing</h1>
      <p class="lede">Essays on the Republic, the Constitution, and the right to keep and bear arms. Each title opens on Substack.</p>
    </header>
    {posts_html}
    <section class="subscribe" aria-label="Subscribe">
      <h2>Subscribe</h2>
      <p>New posts by email, through Substack.</p>
      <iframe src="{SUBSCRIBE_EMBED_URL}" title="Subscribe to {html.escape(title)} on Substack" width="480" height="320" style="border:1px solid #EEE; background:white;" frameborder="0" scrolling="no"></iframe>
    </section>
    <footer>
      <p>Updated {html.escape(stamp)}.
      <a href="{PUBLICATION_URL}" target="_blank" rel="noopener noreferrer">Read everything on Substack</a>.</p>
    </footer>
  </main>
</body>
</html>
"""


def assert_embeddable(page: str, feed: Feed) -> None:
    """Fail the build if the page is missing posts, the subscribe embed, or is unsafe to frame."""
    if "<!DOCTYPE html>" not in page:
        raise RuntimeError("Generated page is missing a doctype")
    if SUBSCRIBE_EMBED_URL not in page:
        raise RuntimeError("Generated page is missing the Substack subscribe embed")
    if FRAME_BUST_RE.search(page):
        raise RuntimeError("Generated page contains frame-busting code")
    if "<script" in page.lower():
        raise RuntimeError("Generated page must not include scripts")
    for post in feed.posts:
        if html.escape(post.title) not in page:
            raise RuntimeError(f"Generated page is missing post: {post.title}")
        if html.escape(post.url, quote=True) not in page:
            raise RuntimeError(f"Generated page is missing link: {post.url}")
    if not feed.posts:
        raise RuntimeError("Feed did not contain any posts")


def write_site(page: str, site_dir: Path) -> None:
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / ".nojekyll").write_text("", encoding="utf-8")
    (site_dir / "index.html").write_text(page, encoding="utf-8")
    # Same document at /embed.html so either address can be iframed.
    (site_dir / "embed.html").write_text(page, encoding="utf-8")


def build(feed: Feed, generated_at: datetime, site_dir: Path, source_url: str) -> None:
    page = render_page(feed, generated_at, source_url)
    assert_embeddable(page, feed)
    write_site(page, site_dir)


def explain_fallback(site_dir: Path) -> str | None:
    """Return a one-line warning when a previous build can still be published."""
    index = site_dir / "index.html"
    embed = site_dir / "embed.html"
    if not index.is_file() or not embed.is_file():
        return None
    text = index.read_text(encoding="utf-8", errors="replace")
    if 'class="post"' not in text or "substack.com" not in text:
        return None
    return (
        "Substack could not be reached. Left the saved pages in "
        f"{site_dir} unchanged. The build will publish that last good copy."
    )


def _short_reason(exc: BaseException) -> str:
    """One sentence for the log. Leave Cloudflare's HTML out of it."""
    text = " ".join(str(exc).split())
    if "Just a moment" in text:
        return (
            'Cloudflare answered with a browser check ("Just a moment...") '
            "and it did not clear."
        )
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 240:
        text = text[:240].rstrip() + "…"
    return text


def _github_warning(message: str) -> None:
    one_line = " ".join(message.split())
    print(f"warning: {one_line}", flush=True)
    # Actions turns this into a yellow annotation. The step itself stays green.
    print(f"::warning::{one_line}", flush=True)


def run_self_test() -> None:
    older = "Mon, 01 Jan 2024 00:00:00 GMT"
    newer = "Tue, 27 Oct 2026 12:00:00 GMT"
    items = []
    for number in range(12):
        items.append(
            f"""<item>
              <title><![CDATA[Post {number:02d}]]></title>
              <link>https://coloforniadreaming.substack.com/p/post-{number:02d}</link>
              <pubDate>{older if number % 2 else newer}</pubDate>
              <description>Summary {number} with extra words.</description>
            </item>"""
        )
    items.append(
        """<item>
          <title><![CDATA[A & B <script>alert(1)</script>]]></title>
          <link>https://coloforniadreaming.substack.com/p/escaped</link>
          <pubDate>Wed, 28 Oct 2026 15:04:00 GMT</pubDate>
          <description><![CDATA[<b>Bold</b> &amp; plain]]></description>
        </item>"""
    )
    items.append(
        """<item>
          <title>Skip me</title>
          <link>javascript:alert(1)</link>
          <pubDate>Wed, 28 Oct 2026 15:04:00 GMT</pubDate>
        </item>"""
    )
    xml_bytes = f"""<?xml version="1.0" encoding="UTF-8"?>
      <rss version="2.0"><channel>
        <title><![CDATA[Colofornia Dreaming]]></title>
        {''.join(items)}
      </channel></rss>""".encode()

    feed = parse_feed(xml_bytes)
    if len(feed.posts) != MAX_POSTS:
        raise AssertionError(f"expected {MAX_POSTS} posts, got {len(feed.posts)}")
    if feed.posts[0].title != "A & B alert(1)":
        raise AssertionError(f"newest post was not first: {feed.posts[0].title}")
    if any("Skip me" in post.title for post in feed.posts):
        raise AssertionError("javascript: link was not dropped")
    if feed.posts[0].summary != "Bold & plain":
        raise AssertionError(f"summary was not plain text: {feed.posts[0].summary}")

    page = render_page(feed, datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc))
    assert_embeddable(page, feed)
    if "<script>" in page.lower():
        raise AssertionError("raw script tag leaked into the page")
    if "A &amp; B alert(1)" not in page:
        raise AssertionError("title was not escaped")
    if "javascript:" in page:
        raise AssertionError("javascript URL leaked into the page")
    if 'class="post"' not in page or page.count('class="post"') != MAX_POSTS:
        raise AssertionError("post markup count mismatch")

    archive = json.dumps(
        [
            {
                "title": "Older <b>one</b>",
                "canonical_url": "https://coloforniadreaming.substack.com/p/older",
                "post_date": "2024-01-01T00:00:00.000Z",
                "subtitle": "old",
            },
            {
                "title": "Newer & fresh",
                "canonical_url": "javascript:alert(1)",
                "slug": "newer",
                "post_date": "2026-10-28T15:04:00.000Z",
                "subtitle": "<i>new</i>",
            },
        ]
    ).encode()
    archived = parse_archive(archive)
    if [post.title for post in archived.posts] != ["Newer & fresh", "Older one"]:
        raise AssertionError(f"archive order or escaping failed: {archived.posts}")
    if archived.posts[0].url != "https://coloforniadreaming.substack.com/p/newer":
        raise AssertionError(f"archive slug fallback failed: {archived.posts[0].url}")
    if archived.posts[0].summary != "new":
        raise AssertionError(f"archive summary failed: {archived.posts[0].summary}")
    wrapped_archive = json.dumps({"posts": json.loads(archive), "nextCursor": None}).encode()
    wrapped_posts = parse_archive(wrapped_archive)
    if [post.title for post in wrapped_posts.posts] != [post.title for post in archived.posts]:
        raise AssertionError("archive object shape was not accepted")
    if _posts_payload(b"<html><title>Just a moment...</title></html>"):
        raise AssertionError("Cloudflare challenge page looked like posts")
    if not _posts_payload(xml_bytes):
        raise AssertionError("RSS feed was not recognized as posts")
    if not _posts_payload(wrapped_archive):
        raise AssertionError("archive object was not recognized as posts")
    wrapped = "<html><body><pre>&lt;rss&gt;nope</pre><rss version=\"2.0\"><channel><title>T</title></channel></rss></body></html>"
    extracted = _extract_payload(wrapped)
    if extracted is None or b"<rss" not in extracted:
        raise AssertionError("could not extract RSS from a browser document")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        empty = Path(tmp) / "empty"
        empty.mkdir()
        if explain_fallback(empty) is not None:
            raise AssertionError("missing pages should not count as a saved copy")
        saved = Path(tmp) / "saved"
        saved.mkdir()
        page_text = '<ol class="posts"><li class="post"><a href="https://coloforniadreaming.substack.com/p/a">'
        (saved / "index.html").write_text(page_text, encoding="utf-8")
        (saved / "embed.html").write_text(page_text, encoding="utf-8")
        notice = explain_fallback(saved)
        if notice is None or "Substack could not be reached" not in notice or "\n" in notice:
            raise AssertionError(f"saved pages should produce a one-line notice: {notice!r}")
    reason = _short_reason(RuntimeError("HTTP 403 <title>Just a moment...</title> more html"))
    if "did not clear" not in reason or "<" in reason:
        raise AssertionError(f"challenge reason was not plain: {reason!r}")
    print("self-test ok")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Build the Substack embed page.")
    parser.add_argument("--self-test", action="store_true", help="Run parser checks without the network.")
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open Substack in Chrome if the direct download is challenged. "
        "This also happens on its own when Playwright is installed.",
    )
    parser.add_argument("--site-dir", type=Path, default=SITE_DIR, help="Directory to write the static site into.")
    args = parser.parse_args(argv)

    if args.self_test:
        run_self_test()
        return 0

    try:
        feed, source_url = load_posts(use_browser=args.browser)
    except RuntimeError as exc:
        notice = explain_fallback(args.site_dir)
        if notice is None:
            raise
        _github_warning(f"{notice} {_short_reason(exc)}")
        return 0
    build(feed, datetime.now(timezone.utc), args.site_dir, source_url)
    print(f"Wrote {args.site_dir / 'index.html'}")
    print(f"Wrote {args.site_dir / 'embed.html'}")
    print(f"Posts ({len(feed.posts)}):")
    for post in feed.posts:
        when = post.published.strftime("%Y-%m-%d") if post.published else "undated"
        print(f"- {post.title} ({when})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
