"""Orchestrate: read Eitaa posts → send them to Bale → persist state."""

from __future__ import annotations

import logging
from typing import List, Optional

from .bale import BaleClient, MAX_CAPTION_CHARS
from .config import ChannelPair, Settings
from .eitaa import EitaaClient, MediaItem, Post, build_eitaa_client
from .state import State

log = logging.getLogger("eitaa2bale")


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


class Syncer:
    def __init__(self, settings: Settings, state: State,
                 eitaa: Optional[EitaaClient] = None, bale: Optional[BaleClient] = None) -> None:
        self.settings = settings
        self.state = state
        self.eitaa = eitaa or build_eitaa_client(settings)
        self.bale = bale or (None if settings.dry_run else BaleClient(settings.bale_token))
        self.stats = {"sent": 0, "skipped": 0, "failed": 0, "pairs": 0}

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
        pending: List[Post] = []
        for post in posts:
            if post.is_service:
                # "message pinned", join notifications, … — never forwarded
                if not self.state.is_done(entry, post.id):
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
                # old post: only retry explicit failures from earlier runs
                record = entry["processed"].get(str(post.id))
                if (record and record.get("status") == "failed"
                        and self.state.should_retry(entry, post.id, self.settings.max_attempts)):
                    pending.append(post)

        if not pending:
            log.info("[%s] nothing new (newest post id=%s)", pair.eitaa, newest)
            self.state.set_baseline(entry, newest)
            return

        log.info("[%s] %d new post(s) to forward", pair.eitaa, len(pending))
        for post in pending:
            self._deliver(pair, entry, post)

    def _stop_at_id(self, entry: dict) -> Optional[int]:
        """Oldest post id the next read must cover (None = read the newest page).

        Normally that is the last forwarded post; if an older post still has
        retries left (status ``failed``), reading continues down to it so the
        retry can actually happen.
        """
        if not entry.get("initialized"):
            return None
        stop_at = int(entry.get("last_seen_id", 0))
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
        for post in targets:
            self._deliver(pair, entry, post)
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
                     [(m.kind, bool(m.url or m.data)) for m in post.media],
                     post.is_service)
            self.stats["skipped"] += 1
            return True
        try:
            self._send_to_bale(pair, post, text)
        except Exception as exc:
            log.error("[%s] post %s failed: %s", pair.eitaa, post.id, exc)
            self.state.mark(entry, post.id, "failed", error=str(exc)[:300])
            self.state.save()
            self.stats["failed"] += 1
            return False
        self.state.mark(entry, post.id, "ok")
        self.state.save()
        self.stats["sent"] += 1
        log.info("[%s] post %s forwarded", pair.eitaa, post.id)
        return True

    # ------------------------------------------------------------------
    def _send_to_bale(self, pair: ChannelPair, post: Post, text: str) -> None:
        assert self.bale is not None
        chat_id = pair.bale
        media = post.media
        usable = [m for m in media if m.kind in ("photo", "video", "sticker", "document")]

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

        if not usable:
            full = "\n\n".join(p for p in [text, *note_lines] if p).strip()
            if full:
                self.bale.send_message(chat_id, full)
            else:
                log.info("[%s] post %s has no text and no media, nothing sent", pair.eitaa, post.id)
            return

        # caption length budget: everything that cannot fit goes as a follow-up message
        caption = text[:MAX_CAPTION_CHARS]
        remainder_parts: List[str] = []
        if len(text) > MAX_CAPTION_CHARS:
            remainder_parts.append(text[MAX_CAPTION_CHARS:].strip())

        first_caption = True
        skipped_notes: List[str] = []
        for item in usable:
            payload = self._load_media(item)
            if payload is None:
                if item.kind == "document":
                    skipped_notes.append(f"📎 فایل پیوست: {item.title or item.filename}")
                continue
            data, filename, kind = payload
            cap = caption if first_caption else None
            method = self._bale_method(kind, filename)
            if method == "sendDocument":
                self.bale.send_document(chat_id, data, filename, cap)
            elif method == "sendVideo":
                self.bale.send_video(chat_id, data, filename, cap)
            else:
                self.bale.send_photo(chat_id, data, filename, cap)
            first_caption = False

        note_lines.extend(skipped_notes)
        if note_lines:
            footer = "\n\n".join(note_lines)
            if first_caption and len(text) + len(footer) + 2 <= MAX_CAPTION_CHARS:
                # no media was actually sent → the footer rides along in the text
                text = (text + "\n\n" + footer).strip() if text else footer
                caption = text
            else:
                remainder_extra.append(footer)

        if first_caption:
            # every media download failed → do not lose the text (or the notes)
            full = "\n\n".join(p for p in [text, *remainder_extra] if p).strip()
            if full:
                self.bale.send_message(chat_id, full)
            return

        remainder = "\n\n".join(x for x in [*remainder_parts, *remainder_extra] if x)
        if remainder:
            self.bale.send_message(chat_id, remainder)

    @staticmethod
    def _bale_method(kind: str, filename: str) -> str:
        """Which Bale send method fits this file (photos must be real images)."""
        lower = (filename or "").lower()
        if kind == "video":
            return "sendVideo"
        if kind == "sticker":
            # Bale's sendPhoto only accepts real images; a sticker is usually
            # .webp (or .tgs/.webm for animated ones), which goes as a file.
            if lower.endswith((".jpg", ".jpeg", ".png")):
                return "sendPhoto"
            return "sendDocument"
        if kind == "photo":
            return "sendPhoto"
        return "sendDocument"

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
