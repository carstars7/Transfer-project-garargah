"""Orchestrate: read Eitaa posts → send to Bale and optional Rubika → persist state.

Delivery covers every content type both destinations can represent:

* text (Bale Markdown; readable plain text on Rubika)
* photo, video, animation (GIF), audio, voice, sticker, document
* albums (Bale ``sendMediaGroup``; individual files on Rubika, whose v3 API has
  no media-group method)
* location / venue, contact, poll (rendered as readable text)
* forwards (source label) and replies (destination message id when the
  replied-to Eitaa post was successfully forwarded there before)

Edits, deletions, and the active source pin are propagated independently to
each configured destination; per-destination message ids/pin state/statuses are
kept in the state file.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from .bale import BaleClient, BaleError, MAX_ALBUM_CAPTION_CHARS, MAX_CAPTION_CHARS, split_text
from .config import ChannelPair, Settings
from .eitaa import EitaaClient, MediaItem, Post, build_eitaa_client
from .rubika import (
    MAX_FILE_BYTES as MAX_RUBIKA_FILE_BYTES,
    MAX_TEXT_CHARS as MAX_RUBIKA_TEXT_CHARS,
    RubikaClient,
    RubikaError,
)
from .state import State

log = logging.getLogger("eitaa2bale")
_PIN_STATE_UNAVAILABLE = object()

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
                 eitaa: Optional[EitaaClient] = None, bale: Optional[BaleClient] = None,
                 rubika: Optional[RubikaClient] = None) -> None:
        self.settings = settings
        self.state = state
        self.eitaa = eitaa or build_eitaa_client(settings)
        self.bale = bale or (None if settings.dry_run else BaleClient(
            settings.bale_token, api_base=settings.bale_api_base
        ))
        self.rubika = rubika or (None if settings.dry_run or not settings.rubika_token else RubikaClient(
            settings.rubika_token, api_base=settings.rubika_api_base
        ))
        self.stats = {"sent": 0, "rubika_sent": 0, "rubika_failed": 0,
                      "skipped": 0, "failed": 0, "pairs": 0,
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
        entry = self.state.channel(pair.eitaa, pair.bale, pair.rubika)
        pinned_post_id = self._read_pinned_message_id(pair)

        # Manual one-off: "send the newest N posts" (used for the first test)
        if self.settings.send_latest:
            self._send_latest(pair, entry, int(self.settings.send_latest))
            self._sync_pin_state(pair, entry, pinned_post_id)
            if self.state.dirty:
                self.state.save()
            return

        posts = self.eitaa.fetch_latest(pair.eitaa, limit_pages=self.settings.max_pages,
                                        stop_at_id=self._stop_at_id(
                                            entry, rubika_enabled=bool(pair.rubika and self.rubika)
                                        ))
        if not posts:
            log.info("[%s] no posts found in the channel", pair.eitaa)
            self._sync_pin_state(pair, entry, pinned_post_id)
            if self.state.dirty:
                self.state.save()
            return
        newest = max(p.id for p in posts)
        by_id = {p.id: p for p in posts}

        if not entry.get("initialized"):
            self._initial_sync(pair, entry, posts)
            self._sync_pin_state(pair, entry, pinned_post_id, by_id)
            if self.state.dirty:
                self.state.save()
            return

        last_seen = int(entry.get("last_seen_id", 0))
        pending: List[Post] = []
        pending_edit_checks: List[Post] = []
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
                # Old posts can need work on either destination independently.
                record = entry["processed"].get(str(post.id))
                bale_retry = bool(
                    record and record.get("status") == "failed"
                    and self.state.should_retry(entry, post.id, self.settings.max_attempts)
                )
                if bale_retry:
                    pending.append(post)
                    # _deliver_group will also retry a failed Rubika send. Check
                    # for edits after that attempt so one destination's retry
                    # cannot suppress an edit on the other.
                    pending_edit_checks.append(post)
                elif record:
                    self._retry_rubika(pair, entry, post, record)
                    self._check_edit(pair, entry, post, record)

        # posts that disappeared from Eitaa → delete them on Bale too
        self._check_deletes(pair, entry, posts, by_id)

        if not pending:
            log.info("[%s] nothing new (newest post id=%s)", pair.eitaa, newest)
            self.state.set_baseline(entry, newest)
            self._sync_pin_state(pair, entry, pinned_post_id, by_id)
            if self.state.dirty:
                self.state.save()
            return

        log.info("[%s] %d new post(s) to forward", pair.eitaa, len(pending))
        self._deliver_group(pair, entry, pending)
        for post in pending_edit_checks:
            record = entry["processed"].get(str(post.id))
            if record:
                self._check_edit(pair, entry, post, record)
        self._sync_pin_state(pair, entry, pinned_post_id, by_id)
        self.state.save()

    def _read_pinned_message_id(self, pair: ChannelPair) -> Any:
        """Read source pin state, distinguishing no pin from an unreadable state."""
        if not self.settings.propagate_pins:
            return _PIN_STATE_UNAVAILABLE
        getter = getattr(self.eitaa, "get_pinned_message_id", None)
        if not callable(getter):
            return _PIN_STATE_UNAVAILABLE
        try:
            value = getter(pair.eitaa)
        except NotImplementedError:
            # The public-page fallback cannot reliably identify the active pin.
            return _PIN_STATE_UNAVAILABLE
        except Exception as exc:
            log.warning("[%s] could not read Eitaa pin state; keeping destination pins: %s",
                        pair.eitaa, exc)
            return _PIN_STATE_UNAVAILABLE
        if value in (None, "", 0, "0"):
            return None
        try:
            post_id = int(value)
        except (TypeError, ValueError):
            log.warning("[%s] Eitaa returned an invalid pinned message id; keeping destination pins",
                        pair.eitaa)
            return _PIN_STATE_UNAVAILABLE
        return post_id if post_id > 0 else None

    def _sync_pin_state(self, pair: ChannelPair, entry: dict, source_post_id: Any,
                        posts_by_id: Optional[Dict[int, Post]] = None) -> None:
        """Mirror only Eitaa pin changes observed after pin-sync activation.

        The first successful read is a baseline: any existing source/destination
        pins are left alone. Later pin changes are managed by the bridge, and
        only those bridge-managed pins may be replaced or removed.
        """
        if source_post_id is _PIN_STATE_UNAVAILABLE or not self.settings.propagate_pins:
            return
        if self.settings.dry_run:
            log.info("[%s] DRY-RUN would mirror new pin state (source post %s)",
                     pair.eitaa, source_post_id if source_post_id is not None else "none")
            return

        pin_sync = entry.get("pin_sync")
        if not isinstance(pin_sync, dict):
            pin_sync = {}
        if not pin_sync.get("state_initialized"):
            # Do not adopt or change a pin that predates the bridge. Clear any
            # stale local bookkeeping without making an API call.
            pin_sync.pop("bale", None)
            pin_sync.pop("rubika", None)
            pin_sync["state_initialized"] = True
            pin_sync["source_last_seen_id"] = source_post_id
            pin_sync["active_source_id"] = None
            entry["pin_sync"] = pin_sync
            self.state.dirty = True
            log.info("[%s] pin-sync baseline saved; existing pins are untouched", pair.eitaa)
            return

        last_seen = pin_sync.get("source_last_seen_id")
        if last_seen not in (None, ""):
            try:
                last_seen = int(last_seen)
            except (TypeError, ValueError):
                last_seen = None
        if source_post_id != last_seen:
            pin_sync["source_last_seen_id"] = source_post_id
            pin_sync["active_source_id"] = source_post_id
            self.state.dirty = True
            if source_post_id is not None:
                log.info("[%s] new Eitaa pin detected: post %s", pair.eitaa, source_post_id)
            else:
                log.info("[%s] Eitaa pin removed", pair.eitaa)

        active_source_id = pin_sync.get("active_source_id")
        if active_source_id not in (None, ""):
            try:
                active_source_id = int(active_source_id)
            except (TypeError, ValueError):
                active_source_id = None

        if active_source_id is not None:
            if self._pin_post_destinations_needed(pair, entry, active_source_id):
                post = (posts_by_id or {}).get(active_source_id)
                if post is None:
                    fetch_post = getattr(self.eitaa, "fetch_post", None)
                    if callable(fetch_post):
                        try:
                            post = fetch_post(pair.eitaa, active_source_id)
                        except Exception as exc:
                            log.warning("[%s] could not fetch newly pinned Eitaa post %s: %s",
                                        pair.eitaa, active_source_id, exc)
                if post is None or post.is_service:
                    log.warning("[%s] newly pinned Eitaa post %s is not available for forwarding",
                                pair.eitaa, active_source_id)
                else:
                    destinations = self._pin_post_destinations_needed(
                        pair, entry, active_source_id
                    )
                    if destinations:
                        self._deliver(pair, entry, post, destinations=destinations)

        managed_pin_exists = any(
            isinstance(pin_sync.get(destination), dict)
            and (pin_sync[destination].get("message_id") not in (None, "")
                 or pin_sync[destination].get("cleanup_message_ids"))
            for destination in ("bale", "rubika")
        )
        if active_source_id is None and not managed_pin_exists:
            return

        self._sync_pin_destination("bale", pair, entry, active_source_id)
        if pair.rubika and self.rubika is not None:
            self._sync_pin_destination("rubika", pair, entry, active_source_id)

    def _pin_post_destinations_needed(self, pair: ChannelPair, entry: dict,
                                      source_post_id: int) -> set[str]:
        record = (entry.get("processed") or {}).get(str(source_post_id))
        if not record:
            needed = {"bale"}
            if pair.rubika and self.rubika is not None:
                needed.add("rubika")
            return needed

        needed: set[str] = set()
        if (record.get("status") not in ("ok", "skipped")
                and self.state.should_retry(entry, source_post_id, self.settings.max_attempts)):
            needed.add("bale")
        if pair.rubika and self.rubika is not None:
            rubika_status = record.get("rubika_status")
            rubika_attempts = int(record.get("rubika_attempts", 0) or 0)
            if (rubika_status not in ("ok", "skipped")
                    and rubika_attempts < self.settings.max_attempts):
                needed.add("rubika")
        return needed

    @staticmethod
    def _pin_destination_message_id(entry: dict, source_post_id: int,
                                    destination: str) -> Any:
        record = (entry.get("processed") or {}).get(str(source_post_id))
        if not record:
            return None
        if destination == "bale":
            if record.get("status") != "ok":
                return None
            value = record.get("bale_primary")
            if value is None:
                ids = record.get("bale_ids") or []
                value = ids[0] if ids else None
            try:
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None
        if record.get("rubika_status") != "ok":
            return None
        value = record.get("rubika_primary")
        if value is None:
            ids = record.get("rubika_ids") or []
            value = ids[0] if ids else None
        return str(value) if value not in (None, "") else None

    @staticmethod
    def _same_message_id(left: Any, right: Any) -> bool:
        return left not in (None, "") and right not in (None, "") and str(left) == str(right)

    @staticmethod
    def _already_pinned_error(exc: Exception) -> bool:
        text = str(exc).lower().replace("_", " ")
        return "already pinned" in text or "message is pinned" in text

    @staticmethod
    def _already_unpinned_error(exc: Exception) -> bool:
        text = str(exc).lower().replace("_", " ")
        return any(token in text for token in (
            "not pinned", "already unpinned", "message not found", "message does not exist",
            "message not exist", "message to unpin not found",
        ))

    def _pin_destination_message(self, destination: str, pair: ChannelPair,
                                 message_id: Any) -> None:
        if destination == "bale":
            if self.bale is None:
                raise BaleError("Bale client is not configured")
            self.bale.pin_chat_message(pair.bale, int(message_id), disable_notification=True)
            return
        if self.rubika is None:
            raise RubikaError("Rubika client is not configured")
        self.rubika.pin_chat_message(pair.rubika, str(message_id), disable_notification=True)

    def _unpin_destination_message(self, destination: str, pair: ChannelPair,
                                   message_id: Any) -> None:
        if destination == "bale":
            if self.bale is None:
                raise BaleError("Bale client is not configured")
            self.bale.unpin_chat_message(pair.bale, int(message_id))
            return
        if self.rubika is None:
            raise RubikaError("Rubika client is not configured")
        self.rubika.unpin_chat_message(pair.rubika, str(message_id))

    def _sync_pin_destination(self, destination: str, pair: ChannelPair, entry: dict,
                              source_post_id: Optional[int]) -> None:
        if destination == "bale" and self.bale is None:
            return
        if destination == "rubika" and self.rubika is None:
            return

        pin_sync = entry.get("pin_sync")
        if not isinstance(pin_sync, dict):
            pin_sync = {}
        destination_state = pin_sync.get(destination)
        if not isinstance(destination_state, dict):
            destination_state = {}
        changed = False
        current_message_id = destination_state.get("message_id")
        current_source_id = destination_state.get("source_post_id")

        # Retry cleanup from a previous pin replacement without affecting the
        # currently pinned message.
        cleanup = destination_state.get("cleanup_message_ids") or []
        pending_cleanup: List[Any] = []
        seen_cleanup: set[str] = set()
        for old_id in cleanup:
            key = str(old_id)
            if not key or key in seen_cleanup or self._same_message_id(old_id, current_message_id):
                continue
            seen_cleanup.add(key)
            try:
                self._unpin_destination_message(destination, pair, old_id)
            except Exception as exc:
                if not self._already_unpinned_error(exc):
                    pending_cleanup.append(old_id)
                    log.warning("[%s] could not remove stale %s pin %s: %s",
                                pair.eitaa, destination, old_id, exc)
            else:
                changed = True
        if pending_cleanup:
            if destination_state.get("cleanup_message_ids") != pending_cleanup:
                destination_state["cleanup_message_ids"] = pending_cleanup
                changed = True
        elif "cleanup_message_ids" in destination_state:
            destination_state.pop("cleanup_message_ids", None)
            changed = True

        if source_post_id is None:
            if current_message_id not in (None, ""):
                try:
                    self._unpin_destination_message(destination, pair, current_message_id)
                except Exception as exc:
                    if not self._already_unpinned_error(exc):
                        log.warning("[%s] could not unpin %s message %s: %s",
                                    pair.eitaa, destination, current_message_id, exc)
                        self._store_pin_destination_state(
                            entry, destination, destination_state, changed=True
                        )
                        return
                log.info("[%s] unpinned source message on %s", pair.eitaa, destination)
                destination_state.pop("source_post_id", None)
                destination_state.pop("message_id", None)
                changed = True
            self._store_pin_destination_state(entry, destination, destination_state, changed)
            return

        target_message_id = self._pin_destination_message_id(entry, source_post_id, destination)
        if target_message_id is None:
            log.warning("[%s] source post %s is not yet sent to %s; pin will retry",
                        pair.eitaa, source_post_id, destination)
            self._store_pin_destination_state(entry, destination, destination_state, changed)
            return

        if (self._same_message_id(current_message_id, target_message_id)
                and str(current_source_id) == str(source_post_id)):
            self._store_pin_destination_state(entry, destination, destination_state, changed)
            return
        if self._same_message_id(current_message_id, target_message_id):
            destination_state["source_post_id"] = int(source_post_id)
            destination_state["message_id"] = target_message_id
            self._store_pin_destination_state(entry, destination, destination_state, changed=True)
            return

        try:
            self._pin_destination_message(destination, pair, target_message_id)
        except Exception as exc:
            if not self._already_pinned_error(exc):
                log.warning("[%s] could not pin source post %s on %s: %s",
                            pair.eitaa, source_post_id, destination, exc)
                self._store_pin_destination_state(entry, destination, destination_state, changed)
                return

        old_message_id = current_message_id
        destination_state["source_post_id"] = int(source_post_id)
        destination_state["message_id"] = target_message_id
        changed = True
        if old_message_id not in (None, "") and not self._same_message_id(old_message_id, target_message_id):
            try:
                self._unpin_destination_message(destination, pair, old_message_id)
            except Exception as exc:
                if not self._already_unpinned_error(exc):
                    cleanup = destination_state.get("cleanup_message_ids") or []
                    if not any(self._same_message_id(old_message_id, item) for item in cleanup):
                        cleanup.append(old_message_id)
                    destination_state["cleanup_message_ids"] = cleanup
                    log.warning("[%s] new %s pin is set; old pin %s will retry cleanup: %s",
                                pair.eitaa, destination, old_message_id, exc)
            else:
                log.info("[%s] replaced previous %s pin", pair.eitaa, destination)
        log.info("[%s] pinned Eitaa post %s on %s", pair.eitaa, source_post_id, destination)
        self._store_pin_destination_state(entry, destination, destination_state, changed)

    def _store_pin_destination_state(self, entry: dict, destination: str,
                                     destination_state: dict, changed: bool) -> None:
        if not changed:
            return
        pin_sync = entry.setdefault("pin_sync", {})
        if not isinstance(pin_sync, dict):
            pin_sync = {}
            entry["pin_sync"] = pin_sync
        if destination_state.get("message_id") not in (None, "") or destination_state.get("cleanup_message_ids"):
            pin_sync[destination] = destination_state
        else:
            pin_sync.pop(destination, None)
        if not pin_sync:
            entry.pop("pin_sync", None)
        self.state.dirty = True

    def _stop_at_id(self, entry: dict, rubika_enabled: bool = True) -> Optional[int]:
        """Oldest post id the next read must cover (None = read the newest page).

        Normally that is the last forwarded post; if an older post still has
        retries left on either destination (or a Rubika delete is pending),
        reading continues down to it so that work can happen. With edit/delete
        propagation enabled the read also reaches ``edit_window`` posts further
        down so recent edits and deletions can be detected.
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
            bale_retry = (
                record.get("status") == "failed"
                and self.state.should_retry(entry, post_id, self.settings.max_attempts)
            )
            rubika_retry = (
                rubika_enabled
                and record.get("rubika_status") == "failed"
                and int(record.get("rubika_attempts", 0) or 0) < self.settings.max_attempts
            )
            rubika_delete_retry = (
                rubika_enabled and self.settings.propagate_deletes
                and record.get("rubika_status") == "delete_failed"
            )
            if bale_retry or rubika_retry or rubika_delete_retry:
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
            reply_to = next((target for member in posts
                             if (target := self._bale_reply_target(entry, member))), None)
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
        if pair.rubika and self.rubika is not None:
            # Rubika has no album endpoint in Bot API v3, so each member is
            # delivered as an individual file/message after Bale's real album.
            for post in posts:
                self._deliver_rubika(pair, entry, post)
        self.state.save()
        log.info("[%s] album of %d post(s) forwarded", pair.eitaa, len(posts))

    # ------------------------------------------------------------------
    def _deliver(self, pair: ChannelPair, entry: dict, post: Post, force: bool = False,
                 destinations: Optional[set[str]] = None) -> bool:
        targets = destinations or {"bale", "rubika"}
        record = entry.get("processed", {}).get(str(post.id)) or {}
        bale_done = "bale" not in targets or record.get("status") == "ok"
        rubika_done = ("rubika" not in targets or not pair.rubika or self.rubika is None
                       or record.get("rubika_status") in ("ok", "skipped"))
        if not force and bale_done and rubika_done:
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

        all_ok = True
        if "bale" in targets and (force or not bale_done):
            try:
                result = self._send_to_bale(
                    pair, post, text, reply_to=self._bale_reply_target(entry, post)
                )
            except Exception as exc:
                log.error("[%s] post %s failed on Bale: %s", pair.eitaa, post.id, exc)
                self.state.mark(entry, post.id, "failed", error=str(exc)[:300])
                self.stats["failed"] += 1
                all_ok = False
            else:
                sent_ids = result["ids"]
                self.state.mark(entry, post.id, "ok",
                                bale_ids=sent_ids,
                                bale_primary=sent_ids[0] if sent_ids else None,
                                text_ids=result["text_ids"],
                                kind=self._post_kind(post),
                                fingerprint=post_fingerprint(post, self.settings),
                                media_sig=media_signature(post))
                self.stats["sent"] += 1
                log.info("[%s] post %s forwarded to Bale (%d message(s))",
                         pair.eitaa, post.id, len(sent_ids) or 0)

        if ("rubika" in targets and pair.rubika and self.rubika is not None
                and (force or record.get("rubika_status") not in ("ok", "skipped"))):
            if not self._deliver_rubika(pair, entry, post, force=force):
                all_ok = False

        self.state.save()
        return all_ok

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
        """Bale id of the replied-to post, only if that post was sent successfully."""
        if not post.reply_to:
            return None
        record = entry.get("processed", {}).get(str(post.reply_to))
        if not record or record.get("status") != "ok":
            return None
        primary = record.get("bale_primary")
        if primary is None:
            ids = record.get("bale_ids") or []
            primary = ids[0] if ids else None
        try:
            value = int(primary)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def _rubika_reply_target(self, entry: dict, post: Post) -> Optional[str]:
        """Rubika id of the replied-to post, only if Rubika received that post."""
        if not post.reply_to:
            return None
        record = entry.get("processed", {}).get(str(post.reply_to))
        if not record or record.get("rubika_status") != "ok":
            return None
        primary = record.get("rubika_primary")
        if primary is None:
            ids = record.get("rubika_ids") or []
            primary = ids[0] if ids else None
        return str(primary) if primary not in (None, "") else None

    @staticmethod
    def _rubika_plain_text(text: str) -> str:
        """Convert the Bale Markdown subset into readable plain Rubika text."""
        import re

        rendered = re.sub(
            r"(?<!\\)\[([^\]]+)\]\(([^)]+)\)",
            lambda match: f"{match.group(1)} ({match.group(2)})",
            text or "",
        )
        rendered = re.sub(r"(?<!\\)\*([^*\n]+)\*", r"\1", rendered)
        rendered = re.sub(r"(?<!\\)_([^_\n]+)_", r"\1", rendered)
        return re.sub(r"\\([\\*_`\[\]])", r"\1", rendered)

    @staticmethod
    def _rubika_result_id(result: Any) -> Optional[str]:
        if isinstance(result, dict):
            value = result.get("message_id")
            if value is not None and str(value):
                return str(value)
        return None

    def _rubika_send_text_chunks(self, chat_id: str, text: str,
                                 reply_to: Optional[str] = None) -> List[str]:
        if self.rubika is None:
            raise RubikaError("Rubika client is not configured")
        ids: List[str] = []
        for index, chunk in enumerate(split_text(text, MAX_RUBIKA_TEXT_CHARS)):
            extra = {"reply_to_message_id": reply_to} if index == 0 and reply_to else {}
            message_id = self._rubika_result_id(self.rubika.send_message(chat_id, chunk, **extra))
            if message_id:
                ids.append(message_id)
        return ids

    @staticmethod
    def _rubika_file_type(item: MediaItem, kind: str, filename: str, data: bytes) -> str:
        """Map a source attachment to Rubika's documented FileTypeEnum."""
        lower = (filename or item.filename or "").lower()
        mime = (item.mime or "").lower()
        if kind in ("photo", "sticker"):
            # Rubika Image supports common image formats up to 10 MiB; larger
            # images can still be delivered as a generic file (50 MiB ceiling).
            return "Image" if len(data) <= 10 * 1024 * 1024 else "File"
        if kind == "video":
            return "Video" if lower.endswith(".mp4") or mime == "video/mp4" else "File"
        if kind == "animation":
            return "Gif" if lower.endswith(".mp4") or mime == "video/mp4" else "File"
        if kind == "audio":
            return "Music" if lower.endswith(".mp3") or mime == "audio/mpeg" else "File"
        if kind == "voice":
            # Rubika's documented Voice type is MP3-only; other voice codecs
            # are preserved as ordinary downloadable files instead.
            return "Voice" if lower.endswith(".mp3") or mime == "audio/mpeg" else "File"
        return "File"

    def _send_to_rubika(self, pair: ChannelPair, post: Post, text: str,
                        reply_to: Optional[str] = None) -> Dict[str, List[str]]:
        """Send one source post to Rubika, keeping all returned message ids."""
        if self.rubika is None:
            raise RubikaError("Rubika client is not configured")
        chat_id = pair.rubika
        sent_ids: List[str] = []
        text_ids: List[str] = []
        pending_reply = reply_to
        body_parts = [self._rubika_plain_text(text)]

        uploads = [item for item in post.media if item.kind in UPLOAD_KINDS]
        specials = [item for item in post.media if item.kind in SPECIAL_KINDS]
        polls = [item for item in post.media if item.kind == "poll"]
        body_parts.extend(poll_text(item) for item in polls if poll_text(item))
        for item in uploads:
            if item.kind == "document" and not item.downloadable:
                body_parts.append(f"📎 فایل پیوست: {item.title or item.filename or 'سند'}")
        for item in specials:
            if item.kind == "location":
                label = "\n".join(part for part in (item.title, item.filename) if part).strip()
                if label:
                    body_parts.append(label)
        body = "\n\n".join(part for part in body_parts if part).strip()

        # Location/contact have native methods and accept reply_to_message_id.
        for item in specials:
            extra = {"reply_to_message_id": pending_reply} if pending_reply else {}
            if item.kind == "location":
                result = self.rubika.send_location(
                    chat_id, item.latitude or 0.0, item.longitude or 0.0, **extra
                )
            else:
                result = self.rubika.send_contact(
                    chat_id, item.first_name or "Contact", item.phone,
                    item.last_name or None, **extra
                )
            message_id = self._rubika_result_id(result)
            if message_id:
                sent_ids.append(message_id)
            pending_reply = None

        body_chunks = split_text(body, MAX_RUBIKA_TEXT_CHARS) if body else []
        caption = body_chunks[0] if body_chunks else None
        remainder_chunks = body_chunks[1:]
        first_upload = True
        fallback_notes: List[str] = []
        for item in uploads:
            payload = self._load_media(item)
            if payload is None:
                label = item.title or item.filename or item.kind
                if item.kind == "document" and item.downloadable:
                    fallback_notes.append(f"📎 فایل پیوست: {label}")
                elif item.kind != "document":
                    fallback_notes.append(f"📎 رسانهٔ پیوست‌شده قابل دریافت نبود: {label}")
                continue
            data, filename, kind = payload
            if len(data) > MAX_RUBIKA_FILE_BYTES:
                fallback_notes.append(f"📎 فایل از سقف روبیکا بزرگ‌تر است: {item.title or filename}")
                continue
            file_type = self._rubika_file_type(item, kind, filename, data)
            result = self.rubika.send_file(
                chat_id, data, filename, file_type,
                text=caption if first_upload else None,
                reply_to_message_id=pending_reply,
            )
            message_id = self._rubika_result_id(result)
            if message_id:
                sent_ids.append(message_id)
            pending_reply = None
            first_upload = False

        # If every attachment failed to download, retain the original text in a
        # normal message. Otherwise only the text beyond the first file caption
        # is sent separately.
        if not uploads or first_upload:
            if body_chunks:
                chunks = body_chunks
            else:
                chunks = []
            if chunks:
                new_ids = self._rubika_send_text_chunks(chat_id, "\n\n".join(chunks), pending_reply)
                sent_ids.extend(new_ids)
                text_ids.extend(new_ids)
        elif remainder_chunks:
            new_ids = self._rubika_send_text_chunks(chat_id, "\n\n".join(remainder_chunks))
            sent_ids.extend(new_ids)
            text_ids.extend(new_ids)

        if fallback_notes:
            note_ids = self._rubika_send_text_chunks(chat_id, "\n".join(fallback_notes))
            sent_ids.extend(note_ids)
            text_ids.extend(note_ids)
        if post.unsupported:
            note = "محتوای پشتیبانی‌نشده در ایتا: " + "، ".join(post.unsupported)
            note_ids = self._rubika_send_text_chunks(chat_id, note)
            sent_ids.extend(note_ids)
            text_ids.extend(note_ids)
        return {"ids": sent_ids, "text_ids": text_ids}

    def _deliver_rubika(self, pair: ChannelPair, entry: dict, post: Post,
                        force: bool = False) -> bool:
        """Deliver to Rubika independently of Bale so a partial failure never duplicates Bale."""
        record = entry.setdefault("processed", {}).setdefault(str(post.id), {"attempts": 0})
        status = record.get("rubika_status")
        attempts = int(record.get("rubika_attempts", 0) or 0)
        if not force and status in ("ok", "skipped"):
            return True
        if not force and status == "failed" and attempts >= self.settings.max_attempts:
            record["rubika_status"] = "skipped"
            record["rubika_error"] = record.get("rubika_error") or "max attempts exceeded"
            self.state.dirty = True
            log.warning("[%s] Rubika post %s exceeded %d attempts; skipping",
                        pair.eitaa, post.id, self.settings.max_attempts)
            return True
        try:
            result = self._send_to_rubika(
                pair, post, format_post_text(post, self.settings),
                reply_to=self._rubika_reply_target(entry, post),
            )
        except Exception as exc:
            record["rubika_status"] = "failed"
            record["rubika_attempts"] = attempts + 1
            record["rubika_error"] = str(exc)[:300]
            self.state.dirty = True
            self.stats["rubika_failed"] += 1
            self.stats["failed"] += 1
            log.error("[%s] post %s failed on Rubika: %s", pair.eitaa, post.id, exc)
            return False

        ids = result["ids"]
        record.update({
            "rubika_status": "ok",
            "rubika_attempts": 0,
            "rubika_ids": ids,
            "rubika_primary": ids[0] if ids else None,
            "rubika_text_ids": result["text_ids"],
            "rubika_kind": self._post_kind(post),
            "rubika_fingerprint": post_fingerprint(post, self.settings),
            "rubika_media_sig": media_signature(post),
        })
        record.pop("rubika_error", None)
        self.state.dirty = True
        self.stats["rubika_sent"] += 1
        log.info("[%s] post %s forwarded to Rubika (%d message(s))",
                 pair.eitaa, post.id, len(ids))
        return True

    def _retry_rubika(self, pair: ChannelPair, entry: dict, post: Post, record: dict) -> None:
        if not pair.rubika or self.rubika is None or record.get("rubika_status") != "failed":
            return
        if int(record.get("rubika_attempts", 0) or 0) >= self.settings.max_attempts:
            record["rubika_status"] = "skipped"
            record["rubika_error"] = record.get("rubika_error") or "max attempts exceeded"
            self.state.dirty = True
            log.warning("[%s] Rubika post %s exceeded %d attempts; skipping",
                        pair.eitaa, post.id, self.settings.max_attempts)
            return
        self._deliver_rubika(pair, entry, post)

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
        current = post_fingerprint(post, self.settings)
        current_media_sig = media_signature(post)
        bale_active = record.get("status") == "ok"
        rubika_active = bool(pair.rubika and record.get("rubika_status") == "ok")
        stored = record.get("fingerprint")
        rubika_stored = record.get("rubika_fingerprint")

        # Adopt a baseline independently for each destination. In particular,
        # a Bale failure must not hide an edit to a Rubika message that already
        # succeeded (and vice versa).
        if bale_active and not stored:
            record["fingerprint"] = current
            record["media_sig"] = current_media_sig
            stored = current
            self.state.dirty = True
        if rubika_active and not rubika_stored:
            record["rubika_fingerprint"] = current
            record["rubika_media_sig"] = current_media_sig
            rubika_stored = current
            self.state.dirty = True

        bale_changed = bool(bale_active and stored and stored != current)
        rubika_changed = bool(rubika_active and rubika_stored and rubika_stored != current)
        if not bale_changed and not rubika_changed:
            return
        log.info("[%s] post %s was edited on Eitaa → updating configured destinations",
                 pair.eitaa, post.id)
        if self.settings.dry_run:
            self.stats["edited"] += 1
            return

        any_updated = False
        if bale_changed:
            if not record.get("bale_ids"):
                # The old Bale message cannot be addressed; adopt a new baseline.
                record["fingerprint"] = current
                record["media_sig"] = media_signature(post)
                record["edit_note"] = "no Bale message id recorded"
                self.state.dirty = True
            else:
                try:
                    updated = self._apply_edit(pair, entry, post, record)
                    if not updated:
                        self._delete_bale_messages(pair, record, reason="replaced by edit")
                        updated = self._deliver(
                            pair, entry, post, force=True, destinations={"bale"}
                        )
                except Exception as exc:
                    log.error("[%s] Bale edit of post %s failed: %s", pair.eitaa, post.id, exc)
                    record["edit_error"] = str(exc)[:200]
                    self.stats["failed"] += 1
                    self.state.dirty = True
                    updated = False
                if updated:
                    record["fingerprint"] = current
                    record["media_sig"] = media_signature(post)
                    record["edited_count"] = int(record.get("edited_count") or 0) + 1
                    record.pop("edit_error", None)
                    self.state.dirty = True
                    any_updated = True

        if rubika_changed:
            if not record.get("rubika_ids"):
                record["rubika_fingerprint"] = current
                record["rubika_media_sig"] = media_signature(post)
                record["rubika_edit_note"] = "no Rubika message id recorded"
                self.state.dirty = True
            else:
                try:
                    updated = self._apply_rubika_edit(pair, post, record)
                    if not updated:
                        _removed, errors = self._delete_rubika_messages(pair, record)
                        if errors:
                            raise RubikaError("could not delete the old Rubika message(s): "
                                              + "; ".join(errors))
                        updated = self._deliver(
                            pair, entry, post, force=True, destinations={"rubika"}
                        )
                    if updated:
                        record["rubika_fingerprint"] = current
                        record["rubika_media_sig"] = media_signature(post)
                        record["rubika_edited_count"] = int(record.get("rubika_edited_count") or 0) + 1
                        record.pop("rubika_edit_error", None)
                        self.state.dirty = True
                        any_updated = True
                except Exception as exc:
                    log.error("[%s] Rubika edit of post %s failed: %s", pair.eitaa, post.id, exc)
                    record["rubika_edit_error"] = str(exc)[:200]
                    self.stats["failed"] += 1
                    self.state.dirty = True

        if any_updated:
            self.stats["edited"] += 1
            log.info("[%s] post %s edit propagated", pair.eitaa, post.id)

    def _apply_rubika_edit(self, pair: ChannelPair, post: Post, record: dict) -> bool:
        """Edit a plain Rubika text message; files and special posts are replaced."""
        if self.rubika is None:
            raise RubikaError("Rubika client is not configured")
        kind = record.get("rubika_kind") or self._post_kind(post)
        if kind not in ("text", "poll"):
            return False
        if post.unsupported or (post.media and not all(item.kind == "poll" for item in post.media)):
            return False
        ids = [str(value) for value in (record.get("rubika_ids") or []) if value not in (None, "")]
        if not ids:
            return False
        text = self._rubika_plain_text(format_post_text(post, self.settings))
        poll_blocks = [poll_text(item) for item in post.media if item.kind == "poll"]
        text = "\n\n".join(part for part in [text, *poll_blocks] if part).strip()
        parts = split_text(text, MAX_RUBIKA_TEXT_CHARS) if text else []
        if not parts:
            return False
        self.rubika.edit_message_text(pair.rubika, ids[0], parts[0])
        _removed, errors = self._delete_rubika_ids(pair.rubika, ids[1:])
        if errors:
            raise RubikaError("could not remove stale Rubika text chunk(s): " + "; ".join(errors))
        new_tail: List[str] = []
        if len(parts) > 1:
            new_tail = self._rubika_send_text_chunks(pair.rubika, "\n\n".join(parts[1:]))
        record["rubika_ids"] = [ids[0], *new_tail]
        record["rubika_primary"] = ids[0]
        record["rubika_text_ids"] = new_tail
        return True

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
        """Delete destination messages for Eitaa posts that no longer exist."""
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
            if post_id < floor or post_id > last_seen or post_id in by_id:
                continue
            needs_bale = record.get("status") == "ok"
            needs_rubika = bool(pair.rubika and record.get("rubika_status") in ("ok", "delete_failed"))
            if needs_bale or needs_rubika:
                missing.append(post_id)
        if missing:
            missing = self._confirm_missing(pair, missing)
        for post_id in sorted(missing):
            record = entry["processed"][str(post_id)]
            log.info("[%s] post %s was deleted on Eitaa → removing destination messages",
                     pair.eitaa, post_id)
            if self.settings.dry_run:
                self.stats["deleted"] += 1
                continue

            removed_or_failed = False
            if record.get("status") == "ok":
                removed, errors = self._delete_bale_messages(pair, record, reason="deleted on Eitaa")
                self.state.mark(entry, post_id, "deleted",
                                delete_error=("; ".join(errors)[:200] if errors else None))
                if not errors:
                    record.pop("delete_error", None)
                removed_or_failed = bool(removed or errors)
            if pair.rubika and record.get("rubika_status") not in (None, "deleted", "skipped"):
                if (record.get("rubika_status") in ("ok", "delete_failed")
                        and record.get("rubika_ids")):
                    removed, errors = self._delete_rubika_messages(pair, record)
                    record["rubika_status"] = "delete_failed" if errors else "deleted"
                    if errors:
                        record["rubika_delete_error"] = "; ".join(errors)[:200]
                    else:
                        record.pop("rubika_delete_error", None)
                    removed_or_failed = bool(removed or errors) or removed_or_failed
                else:
                    # The source disappeared before a Rubika message was sent.
                    record["rubika_status"] = "deleted"
                self.state.dirty = True
            if removed_or_failed:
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

    def _delete_rubika_ids(self, chat_id: str, message_ids: List[str]) -> Tuple[int, List[str]]:
        if self.rubika is None:
            return 0, ["Rubika client is not configured"]
        removed = 0
        errors: List[str] = []
        for message_id in message_ids:
            try:
                self.rubika.delete_message(chat_id, str(message_id))
                removed += 1
            except RubikaError as exc:
                text = str(exc)
                lowered = text.lower()
                if "not found" in lowered or "not exist" in lowered or "message_not_found" in lowered:
                    removed += 1
                else:
                    errors.append(text[:120])
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(str(exc)[:120])
        if errors:
            log.warning("could not delete %d Rubika message(s): %s", len(errors), "; ".join(errors))
        return removed, errors

    def _delete_rubika_messages(self, pair: ChannelPair, record: dict) -> Tuple[int, List[str]]:
        ids = [str(value) for value in (record.get("rubika_ids") or []) if value not in (None, "")]
        return self._delete_rubika_ids(pair.rubika, ids)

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
