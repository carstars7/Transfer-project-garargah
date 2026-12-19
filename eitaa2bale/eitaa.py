"""Read a public Eitaa channel page and turn every post into a plain object.

Eitaa has no public "read channel" bot API, so (like other Eitaa→X bridges) we
read the server-rendered public web page ``https://eitaa.com/<channel>``.
The HTML structure below was verified against live pages:

* every post is  ``<div class="etme_widget_message ... js-widget_message" data-post="user/ID">``
* text          ``<div class="etme_widget_message_text js-message_text">…</div>``
* photo         ``<a class="etme_widget_message_photo_wrap" style="background-image:url('/download_…?token=…')">``
* album         several photo/video anchors inside ``.etme_widget_message_grouped_wrap``
* video         ``<a class="etme_widget_message_video_player">`` with ``<video src="/download_…">``
                (large videos are marked ``not_supported`` and only expose a thumbnail)
* document      ``<a class="etme_widget_message_document_wrap">`` (public page has no file URL)
* sticker       ``<i class="etme_widget_message_sticker" style="background-image:url('data:image/…;base64,…')">``
"""

from __future__ import annotations

import base64
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse

from .htmldom import Node, parse_html

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_BASE = "https://eitaa.com"


@dataclass
class MediaItem:
    # photo | video | animation | audio | voice | sticker | document |
    # location | contact | poll
    kind: str
    url: Optional[str] = None           # absolute download URL when known
    data: Optional[bytes] = None        # inline bytes (stickers)
    filename: str = ""                  # suggestion for upload
    title: str = ""                     # document title / audio title
    duration: Optional[int] = None      # seconds (videos/audio/voice)
    thumb_url: Optional[str] = None     # preview picture when available
    downloadable: bool = False          # whether ``url``/``data``/``ref`` can be fetched
    mime: str = ""                      # content type when the source knows it
    width: Optional[int] = None
    height: Optional[int] = None
    performer: str = ""                 # audio performer
    round_video: bool = False           # Eitaa "video note" (circle video)
    # Special payloads (location / contact / poll)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    phone: str = ""
    first_name: str = ""
    last_name: str = ""
    poll: Optional[dict] = None         # {"question": str, "options": [str, ...]}
    # Opaque handles used by readers that download through an API instead of
    # HTTP (the signed-in account reader stores an upload.getFile location
    # here).  Page-scraped media never sets them.
    ref: Optional[dict] = None
    thumb_ref: Optional[dict] = None    # preview picture for a video/document


@dataclass
class Post:
    channel: str
    id: int
    text: str = ""
    html_text: str = ""
    published_at: str = ""
    url: str = ""
    forwarded_from: str = ""
    reply_to: Optional[int] = None
    is_service: bool = False
    media: List[MediaItem] = field(default_factory=list)
    unsupported: List[str] = field(default_factory=list)  # human labels for unknown media
    edit_date: int = 0                  # unix time of the last edit (0 = never edited)
    grouped_id: Optional[int] = None    # album id
    album_ids: List[int] = field(default_factory=list)  # every post id in the album


# --------------------------------------------------------------------------
# HTTP helpers (standard library only)
# --------------------------------------------------------------------------

def http_get(url: str, *, timeout: int = 40, max_bytes: Optional[int] = None,
             accept_language: str = "fa-IR,fa;q=0.9,en;q=0.8") -> tuple[int, Dict[str, str], bytes]:
    """GET a URL with a browser-like header set. Returns (status, headers, body)."""
    last_error: Optional[Exception] = None
    for attempt in range(3):
        req = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": accept_language,
            "Accept-Encoding": "identity",
            "Connection": "close",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read() if max_bytes is None else resp.read(max_bytes)
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body
        except urllib.error.HTTPError as exc:
            body = exc.read() if max_bytes is None else exc.read(max_bytes)
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, body
        except Exception as exc:  # network hiccup / TLS reset: retry briefly
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last_error!r}")


class EitaaClient:
    def __init__(self, base_url: str = DEFAULT_BASE, timeout: int = 40) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.timeout = timeout
        # Lowest post id the last ``fetch_latest`` call guarantees to cover:
        # every existing post with an id >= this floor was returned, so a
        # missing post in that range was deleted from the Eitaa channel.
        self.last_fetch_coverage: Optional[int] = None

    # -- page fetching ---------------------------------------------------
    def channel_url(self, channel: str, before: Optional[int] = None) -> str:
        url = urljoin(self.base_url, channel.lstrip("@/"))
        if before is not None:
            url += f"?before={before}"
        return url

    def fetch_channel_html(self, channel: str, before: Optional[int] = None) -> str:
        status, _headers, body = http_get(self.channel_url(channel, before), timeout=self.timeout)
        if status == 404:
            raise LookupError(f"Eitaa channel not found: {channel}")
        if status >= 400:
            raise RuntimeError(f"Eitaa returned HTTP {status} for {channel}")
        return body.decode("utf-8", "replace")

    def fetch_latest(self, channel: str, limit_pages: int = 6,
                     stop_at_id: Optional[int] = None) -> List[Post]:
        """Return posts from the channel page, newest page first, in ascending id order.

        Walks backwards with ``?before=<oldest id>`` until the page no longer
        contains new posts (used to catch up when several posts were published
        between two cron runs).  When ``stop_at_id`` is given, paging stops as
        soon as a post with that id or older has been seen (that is the last
        post already forwarded, recorded in the state file).
        """
        pages: List[List[Post]] = []
        seen: set[int] = set()
        before: Optional[int] = None
        floor: Optional[int] = None
        for _ in range(max(1, limit_pages)):
            html = self.fetch_channel_html(channel, before=before)
            posts = parse_channel_page(html, channel, base_url=self.base_url)
            if not posts:
                break
            fresh = [p for p in posts if p.id not in seen]
            if not fresh:
                break
            for p in fresh:
                seen.add(p.id)
            pages.append(fresh)
            oldest = min(p.id for p in posts)
            floor = oldest
            if stop_at_id is not None and oldest <= stop_at_id:
                break
            if before is not None and oldest >= before:
                break  # server ignored the paging parameter
            before = oldest
            if oldest <= 1:
                break
            time.sleep(0.3)  # be polite to eitaa.com
        self.last_fetch_coverage = floor
        all_posts = [p for page in pages for p in page]
        all_posts.sort(key=lambda p: p.id)
        return all_posts

    # -- media download --------------------------------------------------
    def download(self, url: str, max_bytes: int) -> bytes:
        status, headers, body = http_get(url, timeout=self.timeout, max_bytes=max_bytes + 1)
        if status not in (200, 206):
            raise RuntimeError(f"download failed HTTP {status}: {url[:80]}…")
        if len(body) > max_bytes:
            raise ValueError(f"file larger than limit ({max_bytes} bytes): {url[:80]}…")
        return body

    # -- optional reader hooks -------------------------------------------
    def download_ref(self, ref: dict, max_bytes: int) -> bytes:
        """Download a media reference returned by a non-HTTP reader."""
        raise RuntimeError("this Eitaa reader cannot download referenced media")

    def close(self) -> None:
        """Release resources (no-op for the public-page reader)."""


# --------------------------------------------------------------------------
# HTML parsing
# --------------------------------------------------------------------------

_BG_URL_RE = re.compile(r"background-image\s*:\s*url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", re.I)
_DATA_URI_RE = re.compile(r"^data:([\w/+.-]+)?;base64,(.*)$", re.I | re.S)
_DURATION_RE = re.compile(r"(\d+):(\d{1,2})(?::(\d{1,2}))?")


def _style_url(style: str) -> str:
    match = _BG_URL_RE.search(style or "")
    return match.group(1).strip() if match else ""


def _abs_url(base: str, url: str) -> str:
    if not url:
        return ""
    if url.startswith("data:"):
        return url
    return urljoin(base, url)


def _decode_data_uri(uri: str) -> tuple[Optional[bytes], str]:
    match = _DATA_URI_RE.match(uri.strip())
    if not match:
        return None, ""
    mime = (match.group(1) or "image/jpeg").lower()
    payload = re.sub(r"\s+", "", match.group(2))
    try:
        return base64.b64decode(payload + "=" * (-len(payload) % 4)), mime
    except Exception:
        return None, ""


def _parse_duration(text: str) -> Optional[int]:
    match = _DURATION_RE.search((text or "").strip())
    if not match:
        return None
    if match.group(3) is not None:  # h:mm:ss
        return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
    return int(match.group(1)) * 60 + int(match.group(2))  # m:ss


# Bale renders a small subset of Telegram's legacy Markdown: ``*bold*``,
# ``_italic_`` and ``[label](url)`` (docs.bale.ai, "قالب‌بندی متن").  Entities
# Bale has no syntax for (underline, strike, code, pre, spoiler, quote) keep
# their text without markers, so nothing is ever lost or mangled.
BALE_BOLD = ("*", "*")
BALE_ITALIC = ("_", "_")


def escape_markdown(text: str) -> str:
    """Escape the characters that would otherwise start Bale Markdown."""
    out: List[str] = []
    for ch in text or "":
        if ch in ("\\", "*", "_", "`", "["):
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


_HTML_WRAP = {
    "b": BALE_BOLD,
    "strong": BALE_BOLD,
    "i": BALE_ITALIC,
    "em": BALE_ITALIC,
}


def render_text(node: Optional[Node], base_url: str) -> str:
    """Convert an Eitaa text bubble's HTML into Bale-ready Markdown text.

    Plain text runs are escaped so stray ``*``/``_`` cannot break formatting,
    ``<b>``/``<i>`` become Bale bold/italic and ``<a href=…>`` becomes a real
    ``[label](url)`` Markdown link.  Tags Bale cannot express (``<u>``,
    ``<s>``, ``<code>``, ``<pre>``, ``<blockquote>``, spoilers) are unwrapped
    so their text survives verbatim.
    """
    if node is None:
        return ""

    def walk(current: Node) -> str:
        out: List[str] = []
        for child in current.children:
            if child.tag is None:
                out.append(escape_markdown(child.text))
                continue
            if child.tag == "br":
                out.append("\n")
                continue
            if child.tag == "a":
                label_raw = re.sub(r"\s+", " ", child.text_content()).strip()
                label = escape_markdown(label_raw)
                href = _abs_url(base_url, child.get("href"))
                if not href:
                    out.append(label)
                elif not label:
                    out.append(href)
                elif label_raw == href or (href.startswith("http") and label_raw.rstrip("/") == href.rstrip("/")):
                    out.append(href)
                else:
                    out.append(f"[{label}]({href.replace(')', '%29')})")
                continue
            inner = walk(child)
            wrap = _HTML_WRAP.get(child.tag)
            if wrap and inner.strip():
                out.append(f"{wrap[0]}{inner.strip()}{wrap[1]}")
            else:
                out.append(inner)
        return "".join(out)

    text = walk(node).replace("\u200f", "").replace("\u200e", "")
    # collapse the 3+ blank lines Eitaa markup tends to create, keep paragraphs
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_username_from_post(data_post: str) -> tuple[str, int]:
    parts = (data_post or "").strip("/").split("/")
    if len(parts) >= 2 and parts[-1].isdigit():
        return parts[0], int(parts[-1])
    return "", 0


def parse_channel_page(html: str, channel: str, base_url: str = DEFAULT_BASE) -> List[Post]:
    root = parse_html(html)
    posts: List[Post] = []
    for message in root.find_all(cls="js-widget_message"):
        data_post = message.get("data-post")
        if not data_post:
            continue
        _user, post_id = _extract_username_from_post(data_post)
        if not post_id:
            continue
        post = _parse_message(message, channel, post_id, base_url)
        if post is not None:
            posts.append(post)
    # de-duplicate by id, keep last occurrence
    dedup: Dict[int, Post] = {}
    for post in posts:
        dedup[post.id] = post
    return sorted(dedup.values(), key=lambda p: p.id)


def _parse_message(message: Node, channel: str, post_id: int, base_url: str) -> Optional[Post]:
    post = Post(channel=channel, id=post_id, is_service=message.has_class("service_message"))
    post.url = urljoin(base_url, f"{channel}/{post_id}")

    bubble = message.find(cls="etme_widget_message_bubble") or message

    # ---- text ----------------------------------------------------------
    text_node = None
    for node in bubble.find_all(cls="js-message_text"):
        # reply previews use js-message_reply_text, not js-message_text,
        # but guard anyway in case Eitaa renames classes.
        if node.has_class("js-message_reply_text"):
            continue
        text_node = node
        break
    if text_node is not None:
        author_link = text_node.find(cls="etme_widget_message_author_name")
        if post.is_service and author_link is not None:
            # A service bubble (pinned notice, join notice, …) only contains the
            # "sender" label.  The plain text (سنجاق پیغام etc.) is the human
            # readable summary; never forward the eitaa.com link itself.
            label = author_link.text_content()
            if not label.strip():
                label = text_node.text_content()
            post.text = re.sub(r"\s+", " ", label).strip()
        else:
            post.text = render_text(text_node, base_url)
        post.html_text = _inner_html(text_node)

    # ---- forwarded / reply context -------------------------------------
    fwd = bubble.find(cls="etme_widget_message_forwarded_from")
    if fwd is not None:
        post.forwarded_from = re.sub(r"\s+", " ", fwd.text_content()).strip()

    reply = bubble.find(tag="a", cls="etme_widget_message_reply")
    if reply is None:
        reply = bubble.find(cls="etme_widget_message_reply")
    if reply is not None:
        href = reply.get("href")
        if href and href.rsplit("/", 1)[-1].isdigit():
            post.reply_to = int(href.rsplit("/", 1)[-1])

    # ---- timestamp -----------------------------------------------------
    time_node = bubble.find(tag="time")
    if time_node is not None:
        post.published_at = time_node.get("datetime") or time_node.text_content().strip()

    # ---- media (document order) ----------------------------------------
    _collect_media(bubble, post, base_url)
    return post


def _inner_html(node: Node) -> str:
    # only used for debugging / tests; simple serializer
    def render(n: Node) -> str:
        if n.tag is None:
            return n.text
        attrs = "".join(f' {k}="{v}"' for k, v in n.attrs.items())
        inner = "".join(render(c) for c in n.children)
        if n.tag in ("br", "img", "hr", "meta", "link", "input", "source"):
            return f"<{n.tag}{attrs}>"
        return f"<{n.tag}{attrs}>{inner}</{n.tag}>"
    return "".join(render(c) for c in node.children)


def _collect_media(scope: Node, post: Post, base_url: str) -> None:
    handled: set[int] = set()
    for node in scope.iter():
        if node is scope or node.tag is None:
            continue

        # --- photo / album photo ---------------------------------------
        if node.tag == "a" and node.has_class("etme_widget_message_photo_wrap"):
            url = _abs_url(base_url, _style_url(node.get("style")))
            if url.startswith("data:"):
                data, _mime = _decode_data_uri(url)
                if data:
                    post.media.append(MediaItem(kind="photo", data=data, filename="photo.jpg",
                                                downloadable=True))
            elif url:
                post.media.append(MediaItem(kind="photo", url=url, filename="photo.jpg",
                                            downloadable=True))
            handled.add(id(node))
            continue

        # --- sticker ----------------------------------------------------
        if node.has_class("etme_widget_message_sticker") or node.has_class("js-sticker_image"):
            url = _abs_url(base_url, _style_url(node.get("style")))
            data, mime = _decode_data_uri(url) if url.startswith("data:") else (None, "")
            if data:
                ext = ".png" if "png" in mime else ".webp" if "webp" in mime else ".jpg"
                post.media.append(MediaItem(kind="sticker", data=data, filename="sticker" + ext,
                                            downloadable=True))
            elif url:
                post.media.append(MediaItem(kind="photo", url=url, filename="sticker.jpg",
                                            downloadable=True))
            handled.add(id(node))
            continue

        # --- video ------------------------------------------------------
        if node.has_class("js-message_video_player") or (
            node.tag == "a" and node.has_class("etme_widget_message_video_player")
        ):
            if id(node) in handled:
                continue
            handled.add(id(node))
            thumb_url = ""
            thumb = node.find(cls="etme_widget_message_video_thumb")
            if thumb is not None:
                raw = _style_url(thumb.get("style"))
                if not raw:
                    raw = thumb.get("src")
                thumb_url = _abs_url(base_url, raw) if raw else ""
            video_url = ""
            video_tag = node.find(tag="video")
            if video_tag is not None and video_tag.get("src"):
                video_url = _abs_url(base_url, video_tag.get("src"))
            not_supported = node.has_class("not_supported") or node.find(
                cls="message_media_not_supported") is not None
            duration_node = node.find(cls="message_video_duration")
            duration = _parse_duration(duration_node.text_content()) if duration_node is not None else None
            if video_url and not not_supported:
                post.media.append(MediaItem(
                    kind="video", url=video_url, filename="video.mp4", duration=duration,
                    thumb_url=thumb_url or None, downloadable=True,
                ))
            elif thumb_url:
                # Large / browser-unsupported video: keep the preview picture so
                # the Bale post still shows something, plus a link to the original.
                data, _mime = _decode_data_uri(thumb_url) if thumb_url.startswith("data:") else (None, "")
                post.media.append(MediaItem(
                    kind="photo", url=None if data else thumb_url, data=data,
                    filename="video_preview.jpg", downloadable=bool(data or thumb_url),
                    title="video-preview",
                ))
                post.unsupported.append("video")
            else:
                post.unsupported.append("video")
            continue

        # --- document ---------------------------------------------------
        if node.tag == "a" and node.has_class("etme_widget_message_document_wrap"):
            handled.add(id(node))
            title_node = node.find(cls="etme_widget_message_document_title")
            title = title_node.text_content().strip() if title_node is not None else "document"
            post.media.append(MediaItem(kind="document", title=title, filename=title,
                                        downloadable=False))
            continue

        # --- audio / voice / unknown extras -----------------------------
        for cls, label in (
            ("etme_widget_message_audio_wrap", "audio"),
            ("etme_widget_message_voice", "voice"),
            ("etme_widget_message_poll", "poll"),
            ("etme_widget_message_location", "location"),
            ("etme_widget_message_contact", "contact"),
        ):
            if node.has_class(cls):
                handled.add(id(node))
                post.unsupported.append(label)


# --------------------------------------------------------------------------
# Reader selection
# --------------------------------------------------------------------------

def build_eitaa_client(settings) -> "EitaaClient":
    """Create the Eitaa reader selected by ``settings.eitaa_source``.

    ``"account"`` (default) reads the channel through a signed-in Eitaa
    account session (see :mod:`eitaa2bale.eitaa_account`); ``"page"`` is the
    legacy public-page scraper and only kept as an emergency fallback.
    """
    source = (getattr(settings, "eitaa_source", "") or "account").strip().lower()
    if source == "page":
        return EitaaClient(base_url=settings.eitaa_base)
    if source == "account":
        from .eitaa_account import AccountEitaaClient
        return AccountEitaaClient(
            settings.eitaa_account_session,
            base_url=settings.eitaa_base,
            profile=getattr(settings, "eitaa_account_profile", "eitaa2bale"),
        )
    raise ValueError(f"unknown Eitaa source {source!r} (use 'account' or 'page')")
