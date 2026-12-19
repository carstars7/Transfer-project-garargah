"""Orchestrate: read Eitaa posts → send them to Bale → persist state.

Delivery covers every content type both sides support:

* text (Bale Markdown: ``*bold*``, ``_italic_``, ``[label](url)``)
* photo, video, animation (GIF), audio, voice, sticker, document
* albums (several photo/video posts sharing one ``grouped_id``) → ``sendMediaGroup``
* location / venue, contact, poll (rendered as a formatted text message)
* forwards (source label) and replies (``reply_to_message_id`` when the
  replied-to Eitaa post was forwarded before)

When an Eitaa post is edited or deleted after it was forwarded, the change is
propagated with Bale's ``editMessageText`` / ``editMessageCaption`` /
``deleteMessage`` (Bale message ids are stored in the state file).
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from .bale import BaleClient, BaleError, MAX_ALBUM_CAPTION_CHARS, MAX_CAPTION_CHARS, split_text
from .config import ChannelPair, Settings
from .eitaa import EitaaClient, MediaItem, Post, build_eitaa_client
from .state import State

log = logging.getLogger("eitaa2bale")

# Media kinds that are uploaded as a file and can carry a caption.
UPLOAD_KINDS = ("photo", "video", "animation", "audio", "voice", "sticker", "document")
# Kinds Bale accepts inside a sendMediaGroup album.
ALBUM_KINDS = ("photo", "video")
# Kinds sent by a dedicated, caption-less method followed by a text message.
SPECIAL_KINDS = ("location", "contact")
# Kinds whose Bale message is a plain text message (edited with editMessageText).
TEXT_EDIT_KINDS = ("text", "poll")
# Kinds whose Bale message carries a caption (edited with editMessageCaption).
CAPTION_EDIT_KINDS = (*UPLOAD_KINDS, "album")


def format_post_text(post: Post, settings: Settings) -> str:
    """Plain text that becomes the Bale message/caption (before Markdown escaping)."""
    parts: List[str] = []
    if post.forwarded_from:
        parts.append(post.forwarded_from)
    if post.text:
        parts.append(post.text)
    if settings.attach_source_link and post.url:
        parts.append(post.url)
    return "\n\n".join(p for p in parts if p).strip()


def media_signature(post: Post) -> str:
    """Hash of the attachment part of a post (what cannot be edited in place)."""
    rows: List[List[str]] = []
    for item in post.media:
        rows.append([
            item.kind,
            item.filename or "",
            item.title or "",
            str(item.duration or ""),
            item.mime or "",
            str(item.latitude if item.latitude is not None else ""),
            str(item.longitude if item.longitude is not None else ""),
            item.phone or "",
            item.first_name or "",
            item.last_name or "",
            json.dumps(item.poll or {}, sort_keys=True, ensure_ascii=False) if item.poll else "",
        ])
    blob = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def post_fingerprint(post: Post, settings: Settings) -> str:
    """Stable hash of everything that ends up in the forwarded Bale message(s)."""
    blob = json.dumps([
        format_post_text(post, settings),
        str(post.reply_to or ""),
        post.unsupported,
        media_signature(post),
    ], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def poll_text(item: MediaItem) -> str:
    """Render a poll as readable text (Bale has no native poll message)."""
    poll = item.poll or {}
    question = str(poll.get("question") or "").strip()
    options = [str(o) for o in poll.get("options") or [] if str(o).strip()]
    lines = ["📊 " + question] if question else []
    lines.extend("▫️ " + option for option in options)
    return "\n".join(lines)


def message_ids(result: Any) -> List[int]:
    """Extract Bale message ids from any send result (dict or list of them)."""
    ids: List[int] = []
    if isinstance(result, dict):
        value = result.get("message_id")
        if isinstance(value, int):
            ids.append(value)
    elif isinstance(result, list):
        for entry in result:
            ids.extend(message_ids(entry))
    return ids


class Syncer:
    def __init__(self, settings: Settings, state: State,
                 eitaa: Optional[EitaaClient] = None, bale: Optional[BaleClient] = None) -> None:
        self.settings = settings
        self.state = state
        self.eitaa = eitaa or build_eitaa_client(settings)
        self.bale = bale or (None if settings.dry_run else BaleClient(settings.bale_token))
        self.stats = {"sent": 0, "skipped": 0, "failed": 0, "pairs": 0,
                      "edited": 0, "deleted": 0}

    # ------------------------------------------------------------------
    def run(self) -> dict:
        for pair in self.settings.channels:
            self.stats["pairs"] += 1
            try:
                self._sync_pair(pair)
            except Exception as exc:  # one broken channel must not stop the rest
                log.error("Pair %s → %s failed: %s", pair.eitaa, pair.bale, exc)
                self.stats["failed"] += 1
        return self.stats

    # ------------------------------------------------------------------
    def _sync_pair(self, pair: ChannelPair) -> None:
        entry = self.state.channel(pair.eitaa, pair.bale)

        # Manual one-off: "send the newest N posts" (used for the first test)
        if self.settings.send_latest:
            self._send_latest(pair, entry, int(self.settings.send_latest))
            return

        posts = self.eitaa.fetch_latest(pair.eitaa, limit_pages=self.settings.max_pages,
                                        stop_at_id=self._stop_at_id(entry))
        if not posts:
            log.info("[%s] no posts found in the channel", pair.eitaa)
            return
        newest = max(p.id for p in posts)

        if not entry.get("initialized"):
            self._initial_sync(pair, entry, posts)
            return

        last_seen = int(entry.get("last_seen_id", 0))
        by_id = {p.id: p for p in posts}
        pending: List[Post] = []
        for post in posts:
            if post.is_service:
                # "message pinned", join notifications, … — never forwarded
                if not self.state.is_done(entry, post.id) and post.id > last_seen:
                    self.state.mark_skipped(entry, post.id, "service message")
                continue
            if post.id > last_seen:
                # never seen before → new post
                if self.state.should_retry(entry, post.id, self.settings.max_attempts):
                    pending.append(post)
                else:
                    log.warning("[%s] post %s exceeded %d attempts, skipping",
                                pair.eitaa, post.id, self.settings.max_attempts)
                    self.state.mark_skipped(entry, post.id, "max attempts exceeded")
            else:
                # old post: retry explicit failures, and look for edits
                record = entry["processed"].get(str(post.id))
                if (record and record.get("status") == "failed"
                        and self.state.should_retry(entry, post.id, self.settings.max_attempts)):
                    pending.append(post)
                elif record and record.get("status") == "ok":
                    self._check_edit(pair, entry, post, record)

        # posts that disappeared from Eitaa → delete them on Bale too
        self._check_deletes(pair, entry, posts, by_id)

        if not pending:
            log.info("[%s] nothing new (newest post id=%s)", pair.eitaa, newest)
            self.state.set_baseline(entry, newest)
            if self.state.dirty:
                self.state.save()
            return

        log.info("[%s] %d new post(s) to forward", pair.eitaa, len(pending))
        self._deliver_group(pair, entry, pending)
        self.state.save()

    def _stop_at_id(self, entry: dict) -> Optional[int]:
        """Oldest post id the next read must cover (None = read the newest page).

        Normally that is the last forwarded post; if an older post still has
        retries left (status ``failed``), reading continues down to it so the
        retry can actually happen.  With edit/delete propagation enabled the
        read also reaches ``edit_window`` posts further down so recent edits
        and deletions can be detected.
        """
        if not entry.get("initialized"):
            return None
        stop_at = int(entry.get("last_seen_id", 0))
        if self.settings.propagate_edits or self.settings.propagate_deletes:
            stop_at = max(0, stop_at - max(0, int(self.settings.edit_window)))
        for key, record in (entry.get("processed") or {}).items():
            try:
                post_id = int(key)
            except (TypeError, ValueError):
                continue
            if record.get("status") != "failed":
                continue
            if self.state.should_retry(entry, post_id, self.settings.max_attempts):
                stop_at = min(stop_at, post_id - 1)
        return max(stop_at, 0)

    # ------------------------------------------------------------------
    def _initial_sync(self, pair: ChannelPair, entry: dict, posts: List[Post]) -> None:
        newest = max(p.id for p in posts)
        mode = (self.settings.initial_sync or "skip").strip().lower()
        if mode.startswith("latest:"):
            try:
                count = max(1, int(mode.split(":", 1)[1]))
            except ValueError:
                count = 1
            targets = posts[-count:]
        elif mode == "all":
            targets = [p for p in posts if not p.is_service]
        else:
            targets = []
        targets = [p for p in targets if not p.is_service]
        log.info("[%s] first run (mode=%s): baseline id=%s, sending %d post(s)",
                 pair.eitaa, mode, newest, len(targets))
        self._deliver_group(pair, entry, targets)
        entry["initialized"] = True
        self.state.set_baseline(entry, newest)
        self.state.save()

    # ------------------------------------------------------------------
    def _send_latest(self, pair: ChannelPair, entry: dict, count: int) -> None:
        posts = self.eitaa.fetch_latest(pair.eitaa, limit_pages=self.settings.max_pages)
        if not posts:
            log.info("[%s] SEND_LATEST=%s but the channel has no posts", pair.eitaa, count)
            return
        targets = posts[-count:]
        log.info("[%s] SEND_LATEST=%s → sending post(s) %s",
                 pair.eitaa, count, ", ".join(str(p.id) for p in targets))
        for post in targets:
            if post.is_service:
                continue
            self._deliver(pair, entry, post, force=True)
        entry["initialized"] = True
        self.state.set_baseline(entry, max(p.id for p in posts))
        self.state.save()

    # ------------------------------------------------------------------
    def _deliver_group(self, pair: ChannelPair, entry: dict, posts: List[Post]) -> None:
        """Deliver posts in ascending id order, batching albums together."""
        albums: Dict[int, List[Post]] = {}
        for post in posts:
            if post.grouped_id:
                albums.setdefault(post.grouped_id, []).append(post)
        handled: set[int] = set()
        ordered = sorted(posts, key=lambda p: p.id)
        for post in ordered:
            if post.id in handled:
                continue
            group = albums.get(post.grouped_id or 0) or []
            if (post.grouped_id and len(group) > 1
                    and all(p.id not in handled for p in group)
                    and all(self._album_ready(p) for p in group)):
                for member in group:
                    handled.add(member.id)
                self._deliver_album(pair, entry, sorted(group, key=lambda p: p.id))
                continue
            handled.add(post.id)
            self._deliver(pair, entry, post)

    @staticmethod
    def _album_ready(post: Post) -> bool:
        """An album member must carry exactly one photo/video attachment."""
        if post.is_service:
            return False
        if len(post.media) != 1:
            return False
        return post.media[0].kind in ALBUM_KINDS

    # ------------------------------------------------------------------
    def _deliver_album(self, pair: ChannelPair, entry: dict, posts: List[Post]) -> None:
        if self.settings.dry_run:
            for post in posts:
                if not self.state.is_done(entry, post.id):
                    log.info("[%s] DRY-RUN album post %s: kind=%s", pair.eitaa, post.id,
                             post.media[0].kind if post.media else "-")
                    self.stats["skipped"] += 1
            return
        try:
            payloads: List[Tuple[Post, bytes, str, str]] = []
            for post in posts:
                item = post.media[0]
                loaded = self._load_media(item)
                if loaded is None:
                    raise RuntimeError(f"album item #{post.id} could not be downloaded")
                data, filename, kind = loaded
                if kind not in ALBUM_KINDS:
                    raise RuntimeError(f"album item #{post.id} is not a photo/video")
                payloads.append((post, data, filename, kind))
            chat_id = pair.bale
            texts = [format_post_text(post, self.settings) for post in posts]
            first_index = next((i for i, t in enumerate(texts) if t), None)
            first_text = texts[first_index] if first_index is not None else ""
            caption = first_text[:MAX_ALBUM_CAPTION_CHARS] if first_text else None
            remainder_parts: List[str] = []
            if len(first_text) > MAX_ALBUM_CAPTION_CHARS:
                remainder_parts.append(first_text[MAX_ALBUM_CAPTION_CHARS:].strip())
            extra_parts = [t for i, t in enumerate(texts) if t and i != first_index]
            reply_to = self._bale_reply_target(entry, posts[0])
            items = []
            for index, (post, data, filename, kind) in enumerate(payloads):
                item = post.media[0]
                entry_item: Dict[str, Any] = {
                    "type": kind,
                    "data": data,
                    "filename": filename,
                }
                if index == 0 and caption:
                    entry_item["caption"] = caption
                if kind == "video":
                    for key, value in (("duration", item.duration),
                                       ("width", item.width), ("height", item.height)):
                        if value:
                            entry_item[key] = int(value)
                items.append(entry_item)
            extra: Dict[str, Any] = {}
            if reply_to:
                extra["reply_to_message_id"] = reply_to
            result = self.bale.send_media_group(chat_id, items, **extra)
            album_ids = message_ids(result)
        except Exception as exc:
            log.warning("[%s] album send failed (%s), sending items one by one",
                        pair.eitaa, exc)
            for post in posts:
                self._deliver(pair, entry, post, force=True)
            return

        follow_ids: List[int] = []
        rest = [*remainder_parts, *extra_parts]
        follow_text = "\n\n".join(x for x in rest if x).strip()
        if follow_text and self.bale is not None:
            try:
                follow_ids = self._send_text_chunks(chat_id, follow_text)
            except Exception as exc:
                log.warning("[%s] album follow-up text failed: %s", pair.eitaa, exc)
        for index, post in enumerate(posts):
            ids = [album_ids[index]] if index < len(album_ids) else []
            self.state.mark(entry, post.id, "ok",
                            bale_ids=ids,
                            bale_primary=ids[0] if ids else None,
                            kind="album",
                            fingerprint=post_fingerprint(post, self.settings),
                            media_sig=media_signature(post))
            if index == 0 and follow_ids:
                record = entry["processed"][str(post.id)]
                record["text_ids"] = follow_ids
                record["bale_ids"] = [*ids, *follow_ids]
            self.stats["sent"] += 1
        self.state.save()
        log.info("[%s] album of %d post(s) forwarded", pair.eitaa, len(posts))

    # ------------------------------------------------------------------
    def _deliver(self, pair: ChannelPair, entry: dict, post: Post, force: bool = False) -> bool:
        if not force and self.state.is_done(entry, post.id):
            self.stats["skipped"] += 1
            return True
        if post.is_service and not force:
            # pinned/join notices are not channel posts; skip before trying to send
            self.state.mark_skipped(entry, post.id, "service message")
            self.stats["skipped"] += 1
            return True
        text = format_post_text(post, self.settings)
        if self.settings.dry_run:
            log.info("[%s] DRY-RUN post %s: text=%d chars, media=%s, skipped-service=%s",
                     pair.eitaa, post.id, len(text),
                     [(m.kind, bool(m.url or m.data or m.ref)) for m in post.media],
                     post.is_service)
            self.stats["skipped"] += 1
            return True
        try:
            result = self._send_to_bale(pair, post, text,
                                        reply_to=self._bale_reply_target(entry, post))
        except Exception as exc:
            log.error("[%s] post %s failed: %s", pair.eitaa, post.id, exc)
            self.state.mark(entry, post.id, "failed", error=str(exc)[:300])
            self.state.save()
            self.stats["failed"] += 1
            return False
        sent_ids = result["ids"]
        self.state.mark(entry, post.id, "ok",
                        bale_ids=sent_ids,
                        bale_primary=sent_ids[0] if sent_ids else None,
                        text_ids=result["text_ids"],
                        kind=self._post_kind(post),
                        fingerprint=post_fingerprint(post, self.settings),
                        media_sig=media_signature(post))
        self.state.save()
        self.stats["sent"] += 1
        log.info("[%s] post %s forwarded (%d Bale message(s))",
                 pair.eitaa, post.id, len(sent_ids) or 0)
        return True

    @staticmethod
    def _post_kind(post: Post) -> str:
        if not post.media:
            return "text"
        kinds = [m.kind for m in post.media]
        if len(kinds) == 1:
            return kinds[0]
        if all(k in ALBUM_KINDS for k in kinds):
            return "album"
        return "+".join(sorted(set(kinds)))

    def _bale_reply_target(self, entry: dict, post: Post) -> Optional[int]:
        """Bale message id of the Eitaa post this one replies to (if forwarded)."""
        if not post.reply_to:
            return None
        record = entry.get("processed", {}).get(str(post.reply_to))
        if not record:
            return None
        primary = record.get("bale_primary")
        if primary is None:
            ids = record.get("bale_ids") or []
            primary = ids[0] if ids else None
        return int(primary) if primary else None

    # ------------------------------------------------------------------
    def _send_to_bale(self, pair: ChannelPair, post: Post, text: str,
                      reply_to: Optional[int] = None) -> Dict[str, List[int]]:
        """Send one post. Returns ``{"ids": […], "text_ids": […]}``.

        ``text_ids`` are the Bale messages that only carry text (the long-text
        follow-up chunks), so an edit knows which ones it may replace.
        """
        assert self.bale is not None
        chat_id = pair.bale
        media = post.media
        sent_ids: List[int] = []
        text_ids: List[int] = []

        uploads = [m for m in media if m.kind in UPLOAD_KINDS]
        specials = [m for m in media if m.kind in SPECIAL_KINDS]
        polls = [m for m in media if m.kind == "poll"]

        # Documents the reader could not download (public-page reader never
        # exposes a document URL) are announced by name; a preview picture
        # stands in for a video that could not be downloaded.
        leftovers = [m for m in media if m.kind == "document" and not m.downloadable]
        note_lines: List[str] = []
        remainder_extra: List[str] = []
        if leftovers:
            names = "، ".join(m.title or m.filename for m in leftovers)
            note_lines.append(f"📎 فایل پیوست: {names}")
        if "video" in post.unsupported and post.url:
            note_lines.append(f"🎬 ویدیو: {post.url}")

        body_parts = [text] + [block for block in (poll_text(m) for m in polls) if block]
        body = "\n\n".join(p for p in body_parts if p).strip()

        pending_reply = reply_to

        # -- location / contact: dedicated methods, text follows -------------
        for item in specials:
            extra: Dict[str, Any] = {}
            if pending_reply:
                extra["reply_to_message_id"] = pending_reply
                pending_reply = None
            if item.kind == "location":
                result = self.bale.send_location(chat_id, item.latitude or 0.0,
                                                 item.longitude or 0.0, **extra)
                sent_ids.extend(message_ids(result))
                label = "\n".join(x for x in (item.title, item.filename) if x).strip()
                if label:
                    label_ids = self._send_text_chunks(chat_id, label)
                    sent_ids.extend(label_ids)
                    text_ids.extend(label_ids)
            else:
                result = self.bale.send_contact(chat_id, item.phone, item.first_name,
                                                item.last_name or None, **extra)
                sent_ids.extend(message_ids(result))

        # -- uploaded media ---------------------------------------------------
        caption = body[:MAX_CAPTION_CHARS]
        remainder_parts: List[str] = []
        if len(body) > MAX_CAPTION_CHARS:
            remainder_parts.append(body[MAX_CAPTION_CHARS:].strip())

        first_caption = True
        skipped_notes: List[str] = []
        for item in uploads:
            payload = self._load_media(item)
            if payload is None:
                if item.kind == "document":
                    skipped_notes.append(f"📎 فایل پیوست: {item.title or item.filename}")
                continue
            data, filename, kind = payload
            cap = caption if first_caption else None
            extra = {}
            if pending_reply:
                extra["reply_to_message_id"] = pending_reply
                pending_reply = None
            result = self._send_upload(chat_id, data, filename, kind, cap, item, extra)
            sent_ids.extend(message_ids(result))
            if first_caption and cap and self._bale_method(kind, filename) == "sendSticker":
                # sendSticker has no caption parameter on Bale: follow up
                cap_ids = self._send_text_chunks(chat_id, cap)
                sent_ids.extend(cap_ids)
                text_ids.extend(cap_ids)
            first_caption = False

        note_lines.extend(skipped_notes)
        if note_lines:
            footer = "\n\n".join(note_lines)
            if first_caption and not specials and len(body) + len(footer) + 2 <= MAX_CAPTION_CHARS:
                # no media was actually sent → the footer rides along in the text
                body = (body + "\n\n" + footer).strip() if body else footer
                caption = body
            else:
                remainder_extra.append(footer)

        if first_caption:
            # every media download failed (or there was no media at all)
            full = "\n\n".join(p for p in [body, *remainder_extra] if p).strip()
            if full:
                extra = {}
                if pending_reply:
                    extra["reply_to_message_id"] = pending_reply
                    pending_reply = None
                full_ids = self._send_text_chunks(chat_id, full, extra)
                sent_ids.extend(full_ids)
                text_ids.extend(full_ids)
            else:
                log.info("[%s] post %s has no text and no media, nothing sent", pair.eitaa, post.id)
            return {"ids": sent_ids, "text_ids": text_ids}

        remainder = "\n\n".join(x for x in [*remainder_parts, *remainder_extra] if x)
        if remainder:
            tail_ids = self._send_text_chunks(chat_id, remainder)
            sent_ids.extend(tail_ids)
            text_ids.extend(tail_ids)
        return {"ids": sent_ids, "text_ids": text_ids}

    def _send_text_chunks(self, chat_id: str, text: str,
                          extra: Optional[Dict[str, Any]] = None) -> List[int]:
        """Send a long text as several Bale messages, one chunk at a time.

        Splitting here (instead of letting ``BaleClient.send_message`` split
        internally) keeps the id of *every* Bale message, which edits and
        deletes need.
        """
        assert self.bale is not None
        extra = dict(extra or {})
        ids: List[int] = []
        for index, chunk in enumerate(split_text(text)):
            params = extra if index == 0 else {
                k: v for k, v in extra.items() if k != "reply_to_message_id"
            }
            ids.extend(message_ids(self.bale.send_message(chat_id, chunk, **params)))
        return ids

    # ------------------------------------------------------------------
    def _send_upload(self, chat_id: str, data: bytes, filename: str, kind: str,
                     caption: Optional[str], item: Optional[MediaItem] = None,
                     extra: Optional[Dict[str, Any]] = None) -> Any:
        """Send one uploaded attachment with the best Bale method for its kind.

        Only documented Bale parameters are sent (``reply_to_message_id`` and
        ``caption``).  When Bale rejects a specialised method (e.g. an
        unsupported audio or sticker format) the same file is resent as a
        plain document.
        """
        assert self.bale is not None
        params = {k: v for k, v in (extra or {}).items() if k == "reply_to_message_id"}
        method = self._bale_method(kind, filename)
        try:
            return self._invoke_upload(method, chat_id, data, filename, caption, params)
        except BaleError as exc:
            code = getattr(exc, "error_code", None)
            if code in (429, 403) or method == "sendDocument":
                raise
            log.warning("Bale %s rejected the file (%s); sending it as a document",
                        method, exc)
            return self.bale.send_document(chat_id, data, filename, caption, **params)

    def _invoke_upload(self, method: str, chat_id: str, data: bytes, filename: str,
                       caption: Optional[str], extra: Dict[str, Any]) -> Any:
        assert self.bale is not None
        if method == "sendPhoto":
            return self.bale.send_photo(chat_id, data, filename, caption, **extra)
        if method == "sendVideo":
            return self.bale.send_video(chat_id, data, filename, caption, **extra)
        if method == "sendAnimation":
            return self.bale.send_animation(chat_id, data, filename, caption, **extra)
        if method == "sendAudio":
            return self.bale.send_audio(chat_id, data, filename, caption, **extra)
        if method == "sendVoice":
            return self.bale.send_voice(chat_id, data, filename, caption, **extra)
        if method == "sendSticker":
            # Bale's sendSticker only takes chat_id + sticker
            return self.bale.send_sticker(chat_id, data, filename)
        return self.bale.send_document(chat_id, data, filename, caption, **extra)

    @staticmethod
    def _bale_method(kind: str, filename: str) -> str:
        """Which Bale send method fits this file."""
        if kind == "video":
            return "sendVideo"
        if kind == "animation":
            return "sendAnimation"
        if kind == "audio":
            return "sendAudio"
        if kind == "voice":
            return "sendVoice"
        if kind == "sticker":
            return "sendSticker"
        if kind == "photo":
            return "sendPhoto"
        return "sendDocument"

    # ------------------------------------------------------------------
    # Edits and deletions
    # ------------------------------------------------------------------
    def _check_edit(self, pair: ChannelPair, entry: dict, post: Post, record: dict) -> None:
        """Compare a previously forwarded post with its current Eitaa content."""
        if not self.settings.propagate_edits:
            return
        stored = record.get("fingerprint")
        current = post_fingerprint(post, self.settings)
        if not stored:
            # legacy record from before fingerprints existed: adopt the current
            # content as the baseline so future edits are detected
            record["fingerprint"] = current
            record["media_sig"] = media_signature(post)
            self.state.dirty = True
            return
        if stored == current:
            return
        if not record.get("bale_ids"):
            # forwarded before Bale message ids were recorded: the old Bale
            # message cannot be addressed, so only adopt the new content
            record["fingerprint"] = current
            record["media_sig"] = media_signature(post)
            record["edit_note"] = "no Bale message id recorded"
            self.state.dirty = True
            log.info("[%s] post %s was edited on Eitaa but no Bale message id is "
                     "recorded; skipping the update", pair.eitaa, post.id)
            return
        log.info("[%s] post %s was edited on Eitaa → updating Bale", pair.eitaa, post.id)
        if self.settings.dry_run:
            self.stats["edited"] += 1
            return
        try:
            ok = self._apply_edit(pair, entry, post, record)
        except Exception as exc:
            log.error("[%s] edit of post %s failed: %s", pair.eitaa, post.id, exc)
            record["edit_error"] = str(exc)[:200]
            self.stats["failed"] += 1
            self.state.dirty = True
            return
        if ok:
            self.stats["edited"] += 1
            record["fingerprint"] = current
            record["media_sig"] = media_signature(post)
            record["edited_count"] = int(record.get("edited_count") or 0) + 1
            record.pop("edit_error", None)
            self.state.dirty = True
            log.info("[%s] post %s edit propagated", pair.eitaa, post.id)
        else:
            # the edit could not be applied in place → replace the message(s)
            self._delete_bale_messages(pair, record, reason="replaced by edit")
            self._deliver(pair, entry, post, force=True)

    def _apply_edit(self, pair: ChannelPair, entry: dict, post: Post, record: dict) -> bool:
        """Apply an edit in place with Bale's edit methods.

        Returns ``True`` when the existing Bale message(s) were updated, and
        ``False`` when the post has to be replaced (attachment changed, or the
        new text no longer fits the message it belongs to).
        """
        assert self.bale is not None
        chat_id = pair.bale
        ids = [int(i) for i in (record.get("bale_ids") or []) if isinstance(i, int)]
        if not ids:
            return False
        if record.get("media_sig") != media_signature(post):
            # attachments cannot be edited on Bale → replace the message
            return False
        text = format_post_text(post, self.settings)
        text_ids = [int(i) for i in (record.get("text_ids") or []) if isinstance(i, int)]
        kind = record.get("kind") or "text"
        if kind in SPECIAL_KINDS or kind not in (*TEXT_EDIT_KINDS, *CAPTION_EDIT_KINDS):
            return False  # location / contact / mixed posts are replaced, not edited
        if kind in TEXT_EDIT_KINDS and post.media and not all(m.kind == "poll" for m in post.media):
            return False
        has_media = kind not in TEXT_EDIT_KINDS

        if has_media:
            if not text:
                return False  # editMessageCaption needs text; replace instead
            if len(text) > MAX_CAPTION_CHARS:
                return False
            self.bale.edit_message_caption(chat_id, ids[0], text)
            # old text follow-ups (long-text tail / sticker caption) are stale
            for stale in text_ids:
                if stale != ids[0]:
                    self._delete_single(chat_id, stale)
            record["bale_ids"] = [i for i in ids if i not in text_ids or i == ids[0]]
            record["text_ids"] = []
            return True

        parts = split_text(text) if text else []
        if not parts:
            return False
        self.bale.edit_message_text(chat_id, ids[0], parts[0])
        for stale in ids[1:]:
            self._delete_single(chat_id, stale)
        new_ids: List[int] = []
        if len(parts) > 1:
            new_ids = self._send_text_chunks(chat_id, "\n\n".join(parts[1:]))
        record["bale_ids"] = [ids[0], *new_ids]
        record["bale_primary"] = ids[0]
        record["text_ids"] = new_ids
        return True

    def _check_deletes(self, pair: ChannelPair, entry: dict, posts: List[Post],
                       by_id: Dict[int, Post]) -> None:
        """Delete Bale messages of Eitaa posts that no longer exist."""
        if not self.settings.propagate_deletes:
            return
        floor = getattr(self.eitaa, "last_fetch_coverage", None)
        if floor is None:
            return
        last_seen = int(entry.get("last_seen_id", 0))
        if last_seen <= 0:
            return
        missing: List[int] = []
        for key, record in (entry.get("processed") or {}).items():
            try:
                post_id = int(key)
            except (TypeError, ValueError):
                continue
            if post_id < floor or post_id > last_seen:
                continue
            if record.get("status") != "ok":
                continue
            if post_id in by_id:
                continue
            missing.append(post_id)
        if missing:
            missing = self._confirm_missing(pair, missing)
        for post_id in sorted(missing):
            record = entry["processed"][str(post_id)]
            log.info("[%s] post %s was deleted on Eitaa → removing it on Bale",
                     pair.eitaa, post_id)
            if self.settings.dry_run:
                self.stats["deleted"] += 1
                continue
            ids = [int(i) for i in (record.get("bale_ids") or []) if isinstance(i, int)]
            if not ids:
                self.state.mark(entry, post_id, "deleted",
                                reason="no bale message id recorded")
                self.stats["deleted"] += 1
                continue
            removed, errors = self._delete_bale_messages(pair, record, reason="deleted on Eitaa")
            self.state.mark(entry, post_id, "deleted",
                            delete_error=("; ".join(errors)[:200] if errors else None))
            if removed or errors:
                self.stats["deleted"] += 1

    def _confirm_missing(self, pair: ChannelPair, candidates: List[int]) -> List[int]:
        """Double-check candidate deletions against the Eitaa reader.

        A post missing from the paged history is normally deleted, but it can
        also be hidden by paging.  When the reader implements ``existing_ids``
        the candidates are looked up directly; only ids the server no longer
        knows are removed (a failed lookup deletes nothing).
        """
        checker = getattr(self.eitaa, "existing_ids", None)
        if not callable(checker):
            return candidates
        try:
            alive = checker(pair.eitaa, candidates)
        except Exception as exc:
            log.warning("[%s] could not verify deleted posts (%s); keeping them",
                        pair.eitaa, exc)
            return []
        if alive is None:
            log.warning("[%s] could not verify deleted posts; keeping them", pair.eitaa)
            return []
        confirmed = [i for i in candidates if i not in alive]
        for post_id in candidates:
            if post_id in alive:
                log.info("[%s] post %s is still on Eitaa (hidden from the read window)",
                         pair.eitaa, post_id)
        return confirmed

    def _delete_bale_messages(self, pair: ChannelPair, record: dict,
                              reason: str = "") -> Tuple[int, List[str]]:
        assert self.bale is not None
        ids = [int(i) for i in (record.get("bale_ids") or []) if isinstance(i, int)]
        removed = 0
        errors: List[str] = []
        for message_id in ids:
            try:
                self.bale.delete_message(pair.bale, message_id)
                removed += 1
            except BaleError as exc:
                # e.g. Bale only allows deleting messages younger than 48 h
                text = str(exc)
                if "not found" in text.lower() or "not exist" in text.lower():
                    removed += 1
                else:
                    errors.append(text[:120])
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(str(exc)[:120])
        if errors:
            log.warning("[%s] could not delete %d Bale message(s): %s",
                        pair.eitaa, len(errors), "; ".join(errors))
        return removed, errors

    def _delete_single(self, chat_id: str, message_id: int) -> None:
        if self.bale is None:
            return
        try:
            self.bale.delete_message(chat_id, message_id)
        except Exception as exc:
            log.warning("could not delete stale Bale message %s: %s", message_id, exc)

    # ------------------------------------------------------------------
    def _load_media(self, item: MediaItem) -> Optional[tuple[bytes, str, str]]:
        """Fetch media bytes, enforcing the upload size limit.

        Returns ``(data, filename, kind)``.  ``kind`` is usually
        ``item.kind``, except when a failed video download falls back to its
        preview picture (then it is ``"photo"`` so Bale gets a real image).
        """
        limit = self.settings.max_upload_bytes
        if item.data is not None:
            if len(item.data) > limit:
                log.warning("inline media too large, skipped (%d bytes)", len(item.data))
                return None
            return item.data, item.filename or "file.bin", item.kind
        if not item.downloadable:
            return None
        if item.ref is not None:
            try:
                data = self.eitaa.download_ref(item.ref, max_bytes=limit)
            except Exception as exc:
                thumb = self._load_thumb(item, limit, exc)
                if thumb is not None:
                    return thumb
                log.warning("media download failed: %s", exc)
                return None
            return data, item.filename or "file.bin", item.kind
        if not item.url:
            return None
        try:
            data = self.eitaa.download(item.url, max_bytes=limit)
        except Exception as exc:
            # For failed video downloads try the preview picture as fallback.
            if item.kind == "video" and item.thumb_url:
                log.warning("video download failed (%s), trying preview image", exc)
                try:
                    thumb = self.eitaa.download(item.thumb_url, max_bytes=limit)
                    return thumb, "video_preview.jpg", "photo"
                except Exception as exc2:
                    log.warning("preview download failed too: %s", exc2)
            log.warning("media download failed: %s", exc)
            return None
        return data, item.filename or "file.bin", item.kind

    def _load_thumb(self, item: MediaItem, limit: int,
                    original_error: Exception) -> Optional[tuple[bytes, str, str]]:
        """Fallback picture for a failed video download (account reader)."""
        if item.kind != "video":
            return None
        thumb_ref = item.thumb_ref
        if not thumb_ref:
            return None
        log.warning("video download failed (%s), trying preview image", original_error)
        try:
            thumb = self.eitaa.download_ref(thumb_ref, max_bytes=limit)
        except Exception as exc2:
            log.warning("preview download failed too: %s", exc2)
            return None
        return thumb, "video_preview.jpg", "photo"
