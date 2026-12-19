"""Read an Eitaa channel through a signed-in Eitaa account (self account).

Instead of scraping the public page ``eitaa.com/<channel>``, this reader uses
the unofficial ``eitaa-cli`` library (https://github.com/MokhtariF1/eitaa-cli),
which speaks the same TL-over-HTTPS protocol as the Eitaa web client:

* ``messages.getHistory`` returns the channel's posts (text, entities, media,
  forward/reply headers, service notices);
* ``upload.getFile`` downloads photos, videos, stickers and documents — the
  public page never exposes a download URL for documents.

Authentication is an account token obtained **once** by an OTP login (see
:mod:`eitaa2bale.account_login` and the ``account-login.yml`` workflow).  The
session JSON (phone number + token + imei) is stored as the GitHub secret
``EITAA_SESSION_JSON``; it is equivalent to being logged in to that Eitaa
account, so use a dedicated / spare phone number, never your personal main
account.

``eitaa-cli`` is an optional dependency: it is imported lazily so the unit
tests and the ``page`` fallback keep working with the standard library only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from .account_login import EitaaSessionMissing, clean_eitaa_env, normalize_session_document
from .eitaa import DEFAULT_BASE, EitaaClient, MediaItem, Post, escape_markdown

log = logging.getLogger("eitaa2bale")

DEFAULT_SESSION_FILE = "eitaa_session.json"
DEFAULT_PROFILE = "eitaa2bale"
PAGE_SIZE = 50                # messages per messages.getHistory call
DOWNLOAD_CHUNK = 512 * 1024   # upload.getFile chunk size used by eitaa-cli



# --------------------------------------------------------------------------
# TL message -> Post
# --------------------------------------------------------------------------

@dataclass
class _EntityMaps:
    """Names of the peers mentioned in a messages.Messages response."""

    titles: Dict[Tuple[str, int], str]

    @classmethod
    def from_response(cls, response: Dict[str, Any]) -> "_EntityMaps":
        titles: Dict[Tuple[str, int], str] = {}
        for chat in response.get("chats") or []:
            if not isinstance(chat, dict):
                continue
            name = chat.get("title") or chat.get("username") or ""
            kind = "channel" if chat.get("_") in ("channel", "channelForbidden") else "chat"
            if chat.get("id") is not None and name:
                titles[(kind, int(chat["id"]))] = str(name)
                if chat.get("username"):
                    titles[(kind, int(chat["id"]))] = "@" + str(chat["username"])
        for user in response.get("users") or []:
            if not isinstance(user, dict):
                continue
            name = " ".join(
                p for p in (user.get("first_name"), user.get("last_name")) if p
            ) or user.get("username") or ""
            if user.get("id") is not None and name:
                titles[("user", int(user["id"]))] = str(name)
        return cls(titles)

    def peer_title(self, peer: Any) -> str:
        if not isinstance(peer, dict):
            return ""
        if peer.get("_") == "peerChannel":
            return self.titles.get(("channel", int(peer.get("channel_id") or 0)), "")
        if peer.get("_") == "peerChat":
            return self.titles.get(("chat", int(peer.get("chat_id") or 0)), "")
        if peer.get("_") == "peerUser":
            return self.titles.get(("user", int(peer.get("user_id") or 0)), "")
        return ""


_SERVICE_LABELS = {
    "messageActionPinMessage": "سنجاق پیغام",
    "messageActionChannelCreate": "ساخت کانال",
    "messageActionChatCreate": "ایجاد گفتگو",
    "messageActionChatEditTitle": "تغییر نام گفتگو",
    "messageActionChatEditPhoto": "تغییر عکس گفتگو",
    "messageActionChatDeletePhoto": "حذف عکس گفتگو",
    "messageActionChatAddUser": "افزودن عضو",
    "messageActionChatDeleteUser": "حذف عضو",
    "messageActionChatJoinedByLink": "عضویت با لینک دعوت",
    "messageActionHistoryClear": "پاک شدن تاریخچه",
    "messageActionSetMessagesTTL": "تنظیم مدت نگهداری پیام‌ها",
}


def _utf16_positions(text: str) -> List[int]:
    """Map every Python string index to a UTF-16 code-unit offset.

    TL message entities use UTF-16 offsets (so an emoji counts as two).
    """
    positions: List[int] = []
    units = 0
    for ch in text:
        positions.append(units)
        units += 2 if ord(ch) > 0xFFFF else 1
    positions.append(units)
    return positions


def _utf16_to_index(positions: List[int], offset: int) -> int:
    for index, value in enumerate(positions):
        if value >= offset:
            return index
    return len(positions) - 1


# Bale's message formatting (docs.bale.ai, "قالب‌بندی متن") only understands
# ``*bold*``, ``_italic_`` and ``[label](url)``.  Every other Eitaa/TL entity
# (underline, strike, code, pre, spoiler, blockquote, mention, hashtag, …) is
# rendered as plain text: its characters are kept (escaped) but no marker is
# added, because Bale would print an unsupported marker literally.
_WRAP = {
    "messageEntityBold": ("*", "*"),
    "messageEntityItalic": ("_", "_"),
}

def render_tl_text(text: str, entities: Optional[List[Dict[str, Any]]] = None) -> str:
    """Turn a TL message text + entities into Bale-ready Markdown.

    Plain runs are escaped (so stray ``*``/``_`` do not break formatting),
    ``messageEntityBold``/``messageEntityItalic`` become ``*…*``/``_…_`` and
    ``messageEntityTextUrl`` becomes a real ``[label](url)`` link, mirroring
    what the public-page reader produces from HTML.  Entities Bale has no
    syntax for are dropped so the text itself always survives.
    """
    raw = text or ""
    positions = _utf16_positions(raw)

    spans: List[Tuple[int, int, str, Dict[str, Any]]] = []
    for entity in entities or []:
        if not isinstance(entity, dict):
            continue
        kind = str(entity.get("_") or "")
        offset = entity.get("offset")
        length = entity.get("length")
        if not isinstance(offset, int) or not isinstance(length, int) or length <= 0:
            continue
        start = _utf16_to_index(positions, offset)
        end = _utf16_to_index(positions, offset + length)
        if end <= start or end > len(raw):
            continue
        if kind not in _WRAP and kind != "messageEntityTextUrl":
            continue
        spans.append((start, end, kind, entity))

    # build a tree: nested spans become children, partial overlaps are dropped
    spans.sort(key=lambda item: (item[0], -item[1]))
    roots: List[Dict[str, Any]] = []
    stack: List[Dict[str, Any]] = []
    for start, end, kind, entity in spans:
        node = {"start": start, "end": end, "kind": kind, "entity": entity, "children": []}
        while stack and stack[-1]["end"] <= start:
            stack.pop()
        if stack:
            parent = stack[-1]
            if end > parent["end"]:
                continue  # partially overlapping entity: ignore it
            parent["children"].append(node)
        else:
            roots.append(node)
        stack.append(node)

    def render_range(start: int, end: int, nodes: List[Dict[str, Any]]) -> str:
        out: List[str] = []
        cursor = start
        for node in nodes:
            if node["start"] > cursor:
                out.append(escape_markdown(raw[cursor:node["start"]]))
            inner = render_range(node["start"], node["end"], node["children"])
            out.append(_wrap_node(node, inner))
            cursor = node["end"]
        if cursor < end:
            out.append(escape_markdown(raw[cursor:end]))
        return "".join(out)

    result = render_range(0, len(raw), roots)
    result = result.replace("\u200f", "").replace("\u200e", "")
    return result.strip()


def _wrap_node(node: Dict[str, Any], inner: str) -> str:
    kind = node["kind"]
    if kind == "messageEntityTextUrl":
        url = str(node["entity"].get("url") or "")
        label_plain = inner.replace("\\", "")
        if not url:
            return inner
        safe_url = url.replace(")", "%29")
        if not label_plain or label_plain == url or label_plain.rstrip("/") == url.rstrip("/"):
            return safe_url
        return f"[{inner}]({safe_url})"
    wrap = _WRAP.get(kind)
    if not wrap:
        return inner
    opening, closing = wrap
    return f"{opening}{inner}{closing}"


def _iso_time(value: Any) -> str:
    try:
        stamp = int(value)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()


def _largest_photo_size(photo: Dict[str, Any]) -> Optional[Tuple[str, int]]:
    """Pick the best downloadable size of a TL ``photo``: (type, bytes)."""
    best: Optional[Tuple[str, int]] = None
    for size in photo.get("sizes") or []:
        if not isinstance(size, dict):
            continue
        kind = size.get("_")
        if kind == "photoSize":
            candidate = (str(size.get("type") or "x"), int(size.get("size") or 0))
        elif kind == "photoSizeProgressive":
            values = [int(v) for v in (size.get("sizes") or []) if isinstance(v, int)]
            candidate = (str(size.get("type") or "x"), max(values) if values else 0)
        else:
            # photoStrippedSize / photoCachedSize / photoPathSize are previews
            continue
        if candidate[1] <= 0:
            continue
        if best is None or candidate[1] > best[1]:
            best = candidate
    return best


def _file_reference(obj: Dict[str, Any]) -> bytes:
    raw = obj.get("file_reference")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return b""


def _document_attribute(document: Dict[str, Any], predicate: str) -> Optional[Dict[str, Any]]:
    for attribute in document.get("attributes") or []:
        if isinstance(attribute, dict) and attribute.get("_") == predicate:
            return attribute
    return None


def _document_filename(document: Dict[str, Any]) -> str:
    attribute = _document_attribute(document, "documentAttributeFilename")
    if attribute and attribute.get("file_name"):
        return str(attribute["file_name"])
    mime = str(document.get("mime_type") or "")
    extension = {
        "image/webp": ".webp",
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "video/mp4": ".mp4",
        "audio/ogg": ".ogg",
        "audio/mpeg": ".mp3",
        "application/pdf": ".pdf",
        "application/zip": ".zip",
    }.get(mime, "")
    return f"document-{int(document.get('id') or 0)}{extension}"


def _photo_media(photo: Dict[str, Any]) -> Optional[MediaItem]:
    best = _largest_photo_size(photo)
    if best is None:
        return None
    size_type, size_bytes = best
    identifier = int(photo.get("id") or 0)
    location = {
        "_": "inputPhotoFileLocation",
        "id": identifier,
        "access_hash": int(photo.get("access_hash") or 0),
        "file_reference": _file_reference(photo),
        "thumb_size": size_type,
    }
    return MediaItem(
        kind="photo",
        filename=f"photo-{identifier}.jpg",
        downloadable=True,
        mime="image/jpeg",
        ref={"location": location, "size": size_bytes},
    )


# Document attributes that change which Bale method is the right one.
_AUDIO_MIMES = {"audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a"}
_ANIMATION_MIMES = {"video/mp4": ".mp4", "image/gif": ".mp4"}


def _document_media(document: Dict[str, Any]) -> MediaItem:
    identifier = int(document.get("id") or 0)
    filename = _document_filename(document)
    size_bytes = int(document.get("size") or 0)
    location = {
        "_": "inputDocumentFileLocation",
        "id": identifier,
        "access_hash": int(document.get("access_hash") or 0),
        "file_reference": _file_reference(document),
        "thumb_size": "",
    }
    ref: Dict[str, Any] = {"location": location, "size": size_bytes, "mime": document.get("mime_type") or ""}

    sticker = _document_attribute(document, "documentAttributeSticker")
    video = _document_attribute(document, "documentAttributeVideo")
    audio = _document_attribute(document, "documentAttributeAudio")
    animated = _document_attribute(document, "documentAttributeAnimated")
    mime = str(document.get("mime_type") or "").lower()

    if sticker is not None:
        item = MediaItem(kind="sticker", filename=filename or "sticker.webp", downloadable=True, ref=ref, mime=mime)
    elif animated is not None:
        # Telegram-style GIF: Bale's sendAnimation wants an MP4-style file.
        name = filename if filename.lower().endswith((".mp4", ".mov", ".webm")) else "animation.mp4"
        item = MediaItem(kind="animation", filename=name, downloadable=True, ref=ref, mime=mime or "video/mp4")
    elif video is not None:
        duration = int(video.get("duration") or 0)
        item = MediaItem(
            kind="video",
            filename=filename,
            title="",
            duration=duration or None,
            width=int(video.get("w") or 0) or None,
            height=int(video.get("h") or 0) or None,
            round_video=bool(video.get("round_message")),
            downloadable=True,
            ref=ref,
            mime=mime or "video/mp4",
        )
    elif audio is not None:
        duration = int(audio.get("duration") or 0)
        if audio.get("voice"):
            name = filename if filename.lower().endswith(".ogg") else (filename or "voice.ogg")
            item = MediaItem(
                kind="voice",
                filename=name,
                duration=duration or None,
                downloadable=True,
                ref=ref,
                mime=mime or "audio/ogg",
            )
        else:
            extension = _AUDIO_MIMES.get(mime, "")
            name = filename
            if extension and not name.lower().endswith(extension):
                name = name + extension
            item = MediaItem(
                kind="audio",
                filename=name or "audio.mp3",
                title=str(audio.get("title") or ""),
                performer=str(audio.get("performer") or ""),
                duration=duration or None,
                downloadable=True,
                ref=ref,
                mime=mime or "audio/mpeg",
            )
    else:
        item = MediaItem(
            kind="document",
            filename=filename,
            title=filename,
            downloadable=True,
            ref=ref,
            mime=mime,
        )

    # a thumbnail doubles as the fallback picture when a video download fails
    thumbs = document.get("thumbs") or []
    best_thumb = None
    for thumb in thumbs:
        if isinstance(thumb, dict) and thumb.get("_") == "photoSize" and thumb.get("size"):
            if best_thumb is None or int(thumb["size"]) > int(best_thumb["size"]):
                best_thumb = thumb
    if best_thumb is not None:
        thumb_location = {
            "_": "inputDocumentFileLocation",
            "id": identifier,
            "access_hash": int(document.get("access_hash") or 0),
            "file_reference": _file_reference(document),
            "thumb_size": str(best_thumb.get("type") or "m"),
        }
        item.thumb_ref = {"location": thumb_location, "size": int(best_thumb["size"])}
    return item


def _geo_media(media: Dict[str, Any], venue: bool = False) -> Optional[MediaItem]:
    geo = media.get("geo")
    if not isinstance(geo, dict):
        return None
    latitude = geo.get("lat")
    longitude = geo.get("long")
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return None
    title = str(media.get("title") or "") if venue else ""
    address = str(media.get("address") or "") if venue else ""
    return MediaItem(
        kind="location",
        latitude=float(latitude),
        longitude=float(longitude),
        title=title,
        filename=address,
        downloadable=False,
    )


def _contact_media(media: Dict[str, Any]) -> MediaItem:
    return MediaItem(
        kind="contact",
        phone=str(media.get("phone_number") or ""),
        first_name=str(media.get("first_name") or ""),
        last_name=str(media.get("last_name") or ""),
        downloadable=False,
    )


def _poll_media(media: Dict[str, Any]) -> Optional[MediaItem]:
    poll = media.get("poll")
    if not isinstance(poll, dict):
        return None
    options: List[str] = []
    for answer in poll.get("answers") or []:
        if isinstance(answer, dict) and answer.get("text"):
            options.append(str(answer["text"]))
    return MediaItem(
        kind="poll",
        poll={"question": str(poll.get("question") or ""), "options": options},
        downloadable=False,
    )


_UNSUPPORTED_MEDIA = {
    "messageMediaDice": "dice",
    "messageMediaGame": "game",
    "messageMediaInvoice": "invoice",
    "messageMediaLiveStream": "live-stream",
}


def _collect_message_media(message: Dict[str, Any], post: Post) -> None:
    media = message.get("media")
    if not isinstance(media, dict):
        return
    predicate = str(media.get("_") or "")
    if predicate in ("messageMediaPhoto",):
        photo = media.get("photo")
        item = _photo_media(photo) if isinstance(photo, dict) else None
        if item is not None:
            post.media.append(item)
        else:
            post.unsupported.append("photo")
    elif predicate == "messageMediaDocument":
        document = media.get("document")
        if isinstance(document, dict):
            post.media.append(_document_media(document))
        else:
            post.unsupported.append("document")
    elif predicate in ("messageMediaWebPage", "messageMediaEmpty"):
        return  # link preview / no media
    elif predicate in ("messageMediaGeo", "messageMediaGeoLive"):
        item = _geo_media(media)
        if item is not None:
            post.media.append(item)
        else:
            post.unsupported.append("location")
    elif predicate == "messageMediaVenue":
        item = _geo_media(media, venue=True)
        if item is not None:
            post.media.append(item)
        else:
            post.unsupported.append("location")
    elif predicate == "messageMediaContact":
        post.media.append(_contact_media(media))
    elif predicate == "messageMediaPoll":
        item = _poll_media(media)
        if item is not None:
            post.media.append(item)
        else:
            post.unsupported.append("poll")
    elif predicate and predicate != "messageMediaUnsupported":
        post.unsupported.append(_UNSUPPORTED_MEDIA.get(predicate, "media"))


def post_from_tl_message(
    message: Dict[str, Any],
    channel: str,
    *,
    base_url: str = DEFAULT_BASE,
    entities: Optional[_EntityMaps] = None,
) -> Optional[Post]:
    """Convert one decoded TL ``Message`` (from messages.getHistory) into a Post."""
    if not isinstance(message, dict):
        return None
    predicate = str(message.get("_") or "")
    if predicate not in ("message", "messageService"):
        return None
    try:
        post_id = int(message.get("id") or 0)
    except (TypeError, ValueError):
        return None
    if post_id <= 0:
        return None

    maps = entities or _EntityMaps({})
    channel_name = channel.lstrip("@/")
    post = Post(channel=channel_name, id=post_id)
    post.url = urljoin(base_url.rstrip("/") + "/", f"{channel_name}/{post_id}")
    post.published_at = _iso_time(message.get("date"))

    if predicate == "messageService":
        post.is_service = True
        action = message.get("action")
        action_kind = str(action.get("_") or "") if isinstance(action, dict) else ""
        post.text = _SERVICE_LABELS.get(action_kind, action_kind or "پیام سرویسی")
        return post

    post.text = render_tl_text(str(message.get("message") or ""), message.get("entities"))

    try:
        post.edit_date = int(message.get("edit_date") or 0)
    except (TypeError, ValueError):
        post.edit_date = 0
    grouped = message.get("grouped_id")
    if isinstance(grouped, int) and grouped:
        post.grouped_id = grouped

    fwd = message.get("fwd_from")
    if isinstance(fwd, dict):
        source = str(fwd.get("from_name") or "") or maps.peer_title(fwd.get("from_id"))
        if source:
            post.forwarded_from = f"هدایت شده از {source}"

    reply = message.get("reply_to")
    if isinstance(reply, dict):
        reply_id = reply.get("reply_to_msg_id")
        if isinstance(reply_id, int) and reply_id > 0:
            post.reply_to = reply_id

    _collect_message_media(message, post)
    return post


# --------------------------------------------------------------------------
# Expired-token handling
# --------------------------------------------------------------------------

# Eitaa answers every RPC with this predicate once the account token has aged
# out (the web client calls ``eitaaRefreshToken`` in that case and carries on).
EXPIRED_TOKEN_PREDICATE = "eitaa_updates_expire_token"
UPDATING_TOKEN_PREDICATE = "eitaa_token_updating"


def _response_predicate(value: Any) -> str:
    return str(value.get("_") or "") if isinstance(value, dict) else ""


async def _refresh_account_token(client: Any) -> Optional[str]:
    """Ask Eitaa for a fresh account token (``eitaaRefreshToken``).

    The old (expired) token is accepted for this call, so the token saved in
    the ``EITAA_SESSION_JSON`` secret never has to change.  Returns the new
    token, or ``None`` when the response was not a token.
    """
    codec = getattr(client, "codec", None)
    settings = getattr(client, "settings", None)
    transport = getattr(client, "transport", None)
    profile = getattr(client, "profile", None)
    if codec is None or settings is None or transport is None or profile is None:
        return None
    app_info = settings.web_profile.app_info(
        build_version=settings.build_version, app_version=settings.app_version
    )
    inner = codec.encode_method("eitaaRefreshToken", {"app_info": app_info})
    outer = codec.encode_method(
        "eitaaObject",
        {
            "token": profile.token,
            "imei": profile.imei,
            "packed_data": inner,
            "layer": settings.layer,
            "flags": settings.flags,
        },
    )
    for attempt in range(2):
        raw = await transport.post(outer)
        value = codec.decode_response("eitaaRefreshToken", raw)
        predicate = _response_predicate(value)
        if predicate == "eitaa_updates_token":
            token = str(value.get("token") or "").strip()
            return token or None
        if predicate == UPDATING_TOKEN_PREDICATE and attempt == 0:
            await asyncio.sleep(1)
            continue
        return None
    return None


def _install_token_refresh(client: Any) -> None:
    """Wrap ``client.invoke`` so an expired token is refreshed transparently.

    Any RPC answered with ``eitaa_updates_expire_token`` triggers one
    ``eitaaRefreshToken`` call; the new token is kept in memory for the rest
    of this run and the original call is retried once.
    """
    original = getattr(client, "invoke", None)
    if original is None or getattr(original, "_eitaa_refresh_wrapped", False):
        return

    async def invoke_with_refresh(
        method: str, params: Any = None, *, kind: str = "client", token: Optional[str] = None
    ) -> Any:
        result = await original(method, params, kind=kind, token=token)
        if _response_predicate(result) != EXPIRED_TOKEN_PREDICATE:
            return result
        new_token = await _refresh_account_token(client)
        profile = getattr(client, "profile", None)
        if not new_token or profile is None:
            return result
        profile.token = new_token
        log.info("Eitaa account token had expired; refreshed it automatically.")
        return await original(method, params, kind=kind, token=token)

    invoke_with_refresh._eitaa_refresh_wrapped = True  # type: ignore[attr-defined]
    client.invoke = invoke_with_refresh


# --------------------------------------------------------------------------
# Synchronous wrapper around the async eitaa-cli client
# --------------------------------------------------------------------------

class AccountEitaaClient(EitaaClient):
    """Eitaa reader backed by a signed-in account session (eitaa-cli)."""

    def __init__(
        self,
        session_file: str = DEFAULT_SESSION_FILE,
        base_url: str = DEFAULT_BASE,
        profile: str = DEFAULT_PROFILE,
        timeout: int = 40,
    ) -> None:
        super().__init__(base_url=base_url, timeout=timeout)
        self.session_file = Path(session_file).expanduser()
        self.profile = profile
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._cli: Any = None
        self._temp_session: Optional[str] = None

    # -- async client lifecycle -----------------------------------------
    def _resolve_session_path(self) -> Path:
        """Return a session file in eitaa-cli's profiles format.

        The session may come from a local file (``eitaa_session.json``) or
        from the ``EITAA_SESSION_JSON`` environment variable / GitHub secret.
        Both the flat format printed by the login helper and the full
        ``{"profiles": {...}}`` document are accepted.
        """
        # Prefer the local file written by the login helper (it keeps accounts
        # separate); fall back to the one-off EITAA_SESSION_JSON secret used in
        # GitHub Actions.  If the two both exist but belong to different
        # accounts, a token error explains how to fix it.
        sources = 0
        raw: Optional[Dict[str, Any]] = None
        if self.session_file.exists() and self.session_file.stat().st_size > 0:
            sources += 1
            try:
                loaded = json.loads(self.session_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise EitaaSessionMissing(f"{self.session_file} is not valid JSON: {exc}") from exc
            if isinstance(loaded, dict):
                raw = loaded
        env_raw = (os.environ.get("EITAA_SESSION_JSON") or "").strip()
        if env_raw:
            sources += 1
            if raw is None:
                try:
                    loaded = json.loads(env_raw)
                except json.JSONDecodeError as exc:
                    raise EitaaSessionMissing(f"EITAA_SESSION_JSON is not valid JSON: {exc}") from exc
                if isinstance(loaded, dict):
                    raw = loaded
        if sources == 2 and raw is not None:
            env_token = ""
            try:
                env_token = str(normalize_session_document(
                    json.loads(env_raw), self.profile)["profiles"][self.profile]["token"])
            except Exception:
                env_token = ""
            file_token = str(raw.get("token") or (raw.get("profiles") or {}).get(self.profile, {}).get("token") or "")
            if env_token and file_token and env_token != file_token:
                log.warning(
                    "Both %s and the EITAA_SESSION_JSON secret are present but hold "
                    "different Eitaa accounts; using the local file. Delete the file "
                    "or the secret to remove this warning.",
                    self.session_file,
                )
        if not raw:
            raise EitaaSessionMissing(
                "No Eitaa account session found. Expected the file "
                f"{self.session_file} or the environment variable EITAA_SESSION_JSON. "
                "Run the account login (workflow 'Eitaa account login' or "
                "'python -m eitaa2bale.account_login') once and store the printed "
                "JSON as the GitHub secret EITAA_SESSION_JSON."
            )

        document = normalize_session_document(raw, self.profile)
        entry = document["profiles"][self.profile]
        if not entry.get("token"):
            raise EitaaSessionMissing("Eitaa session has no account token (run the login again)")

        handle, temp_name = tempfile.mkstemp(prefix="eitaa-session-", suffix=".json")
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(document))
        os.chmod(temp_name, 0o600)
        self._temp_session = temp_name
        return Path(temp_name)

    async def _create_client(self) -> Any:
        session_path = self._resolve_session_path()
        clean_eitaa_env()
        try:
            from eitaa_cli import EitaaClient as EitaaAccountClient
            from eitaa_cli.config import EitaaSettings
        except ImportError as exc:  # pragma: no cover - dependency hint
            raise RuntimeError(
                "The 'eitaa-cli' library is not installed. Install it with: "
                "python -m pip install 'eitaa-cli @ git+https://github.com/MokhtariF1/eitaa-cli.git@685a71e12d78cf58cb18074e08aad4c8e06981a0'"
            ) from exc
        # The API host comes from eitaa-cli's own endpoint list; the optional
        # EITAA_ENDPOINT environment variable overrides it (read by
        # EitaaSettings' defaults) for tests or a mirror.
        settings = EitaaSettings(
            profile=self.profile,
            session_file=session_path,
            timeout=float(self.timeout),
        )
        http2 = (os.environ.get("EITAA_HTTP2") or "").strip()
        if http2:
            settings.http2 = http2.lower() not in ("0", "false", "no", "off")
        endpoint = (os.environ.get("EITAA_ENDPOINT") or "").strip()
        if endpoint:
            settings.endpoint = endpoint
        client = await EitaaAccountClient.create(settings, require_auth=True)
        _install_token_refresh(client)
        return client

    def _ensure_client(self) -> Any:
        if self._cli is not None:
            return self._cli
        self._loop = asyncio.new_event_loop()
        try:
            self._cli = self._loop.run_until_complete(self._create_client())
        except BaseException:
            self._loop.close()
            self._loop = None
            self._cleanup_temp()
            raise
        return self._cli

    def _cleanup_temp(self) -> None:
        if self._temp_session:
            try:
                os.unlink(self._temp_session)
            except OSError:
                pass
            self._temp_session = None

    def _run(self, coroutine: Any) -> Any:
        try:
            self._ensure_client()
            assert self._loop is not None
            return self._loop.run_until_complete(coroutine)
        except BaseException:
            coroutine.close()  # avoid "coroutine was never awaited" warnings
            raise

    def close(self) -> None:
        if self._loop is not None and self._cli is not None:
            try:
                self._loop.run_until_complete(self._cli.close())
            except Exception:  # pragma: no cover - best effort shutdown
                pass
        if self._loop is not None:
            self._loop.close()
        self._loop = None
        self._cli = None
        self._cleanup_temp()

    # -- reading ---------------------------------------------------------
    def fetch_latest(self, channel: str, limit_pages: int = 6,
                     stop_at_id: Optional[int] = None) -> List[Post]:
        peer = self._peer_reference(channel)
        try:
            return self._run(self._fetch_latest_async(peer, channel, limit_pages, stop_at_id))
        except EitaaSessionMissing:
            raise
        except Exception as exc:
            if _looks_like_unknown_peer(exc):
                raise LookupError(f"Eitaa channel not found: {channel} ({exc})") from exc
            raise

    def get_pinned_message_id(self, channel: str) -> Optional[int]:
        """Read the channel's active pin from ``channels.getFullChannel``.

        ``None`` means the channel is known to have no pinned post. Errors are
        raised so the caller can distinguish an unknown pin state from an
        explicit unpin and avoid removing destination pins on a failed read.
        """
        peer = self._peer_reference(channel)
        try:
            return self._run(self._get_pinned_message_id_async(peer))
        except EitaaSessionMissing:
            raise
        except Exception as exc:
            if _looks_like_unknown_peer(exc):
                raise LookupError(f"Eitaa channel not found: {channel} ({exc})") from exc
            raise

    async def _get_pinned_message_id_async(self, peer: str) -> Optional[int]:
        client = self._ensure_client()
        peers = getattr(client, "peers", None)
        resolve = getattr(peers, "resolve", None)
        if not callable(resolve):
            raise RuntimeError("Eitaa client cannot resolve the channel for pin lookup")
        resolved = await resolve(peer)
        if not isinstance(resolved, dict) or resolved.get("_") != "inputPeerChannel":
            return None
        channel = {
            "_": "inputChannel",
            "channel_id": resolved.get("channel_id"),
            "access_hash": resolved.get("access_hash"),
        }
        response = await client.invoke("channels.getFullChannel", {"channel": channel})
        if not isinstance(response, dict) or not isinstance(response.get("full_chat"), dict):
            raise RuntimeError("Eitaa channels.getFullChannel returned no full_chat")
        value = response["full_chat"].get("pinned_msg_id")
        if value in (None, "", 0, "0"):
            return None
        try:
            message_id = int(value)
        except (TypeError, ValueError):
            raise RuntimeError("Eitaa returned an invalid pinned message id") from None
        return message_id if message_id > 0 else None

    def fetch_post(self, channel: str, message_id: int) -> Optional[Post]:
        """Fetch one source post by id, including pins older than the read window."""
        peer = self._peer_reference(channel)
        try:
            return self._run(self._fetch_post_async(peer, channel, int(message_id)))
        except EitaaSessionMissing:
            raise
        except Exception as exc:
            if _looks_like_unknown_peer(exc):
                raise LookupError(f"Eitaa channel not found: {channel} ({exc})") from exc
            raise

    async def _fetch_post_async(self, peer: str, channel: str,
                                message_id: int) -> Optional[Post]:
        client = self._ensure_client()
        peers = getattr(client, "peers", None)
        resolve = getattr(peers, "resolve", None)
        resolved = await resolve(peer) if callable(resolve) else None
        params = {"id": [{"_": "inputMessageID", "id": int(message_id)}]}
        if isinstance(resolved, dict) and resolved.get("_") == "inputPeerChannel":
            input_channel = {
                "_": "inputChannel",
                "channel_id": resolved.get("channel_id"),
                "access_hash": resolved.get("access_hash"),
            }
            response = await client.invoke("channels.getMessages", {
                "channel": input_channel, **params,
            })
        else:
            response = await client.invoke("messages.getMessages", params)
        if not isinstance(response, dict):
            return None
        maps = _EntityMaps.from_response(response)
        for message in response.get("messages") or []:
            post = post_from_tl_message(message, channel, base_url=self.base_url, entities=maps)
            if post is not None and post.id == int(message_id):
                return post
        return None

    async def _fetch_latest_async(self, peer: str, channel: str, limit_pages: int,
                                  stop_at_id: Optional[int]) -> List[Post]:
        client = self._ensure_client()
        collected: Dict[int, Post] = {}
        offset_id = 0
        for _ in range(max(1, limit_pages)):
            response = await client.messages.history(peer, limit=PAGE_SIZE, offset_id=offset_id)
            raw_messages = [
                m for m in (response.get("messages") or []) if isinstance(m, dict)
            ]
            if not raw_messages:
                break
            maps = _EntityMaps.from_response(response)
            ids: List[int] = []
            for message in raw_messages:
                predicate = str(message.get("_") or "")
                if predicate == "messageEmpty":
                    # the server did not return this id: it was deleted
                    try:
                        ids.append(int(message.get("id") or 0))
                    except (TypeError, ValueError):
                        pass
                    continue
                post = post_from_tl_message(
                    message, channel, base_url=self.base_url, entities=maps
                )
                if post is None:
                    continue
                collected.setdefault(post.id, post)
                ids.append(post.id)
            ids = [i for i in ids if i > 0]
            if not ids:
                break
            oldest = min(ids)
            if stop_at_id is not None and oldest <= stop_at_id + 1:
                break
            if len(raw_messages) < PAGE_SIZE or oldest <= 1:
                break
            offset_id = oldest
        # every existing post with an id >= the oldest one collected was
        # returned (deleted ids come back as ``messageEmpty``), so a missing
        # post inside that range was deleted on Eitaa
        self.last_fetch_coverage = min(collected) if collected else None
        return [collected[key] for key in sorted(collected)]

    # -- verification (used before deleting anything on Bale) ------------
    def existing_ids(self, channel: str, ids: List[int]) -> Optional[set[int]]:
        """Return which of ``ids`` still exist in the Eitaa channel.

        Uses ``channels.getMessages`` (falls back to ``messages.getMessages``)
        and treats ``messageEmpty`` as deleted.  Returns ``None`` when the
        lookup itself is not possible, so callers never delete on a guess.
        """
        if not ids:
            return set()
        peer = self._peer_reference(channel)
        try:
            return self._run(self._existing_ids_async(peer, list(ids)))
        except EitaaSessionMissing:
            raise
        except Exception as exc:
            if _looks_like_unknown_peer(exc):
                raise LookupError(f"Eitaa channel not found: {channel} ({exc})") from exc
            log.warning("Eitaa existence check failed (%s); not deleting anything", exc)
            return None

    async def _existing_ids_async(self, peer: str, ids: List[int]) -> Optional[set[int]]:
        client = self._ensure_client()
        resolved = None
        resolve = getattr(getattr(client, "peers", None), "resolve", None)
        if callable(resolve):
            try:
                resolved = await resolve(peer)
            except Exception:
                resolved = None
        found: set[int] = set()
        answered: set[int] = set()
        if isinstance(resolved, dict) and resolved.get("_") == "inputPeerChannel":
            channel = {
                "_": "inputChannel",
                "channel_id": resolved.get("channel_id"),
                "access_hash": resolved.get("access_hash"),
            }
            response = await client.invoke(
                "channels.getMessages",
                {"channel": channel, "id": [{"_": "inputMessageID", "id": i} for i in ids]},
            )
        else:
            response = await client.invoke(
                "messages.getMessages",
                {"id": [{"_": "inputMessageID", "id": i} for i in ids]},
            )
        if not isinstance(response, dict):
            return None
        for message in response.get("messages") or []:
            if not isinstance(message, dict):
                continue
            try:
                message_id = int(message.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if message_id <= 0:
                continue
            answered.add(message_id)
            if str(message.get("_") or "") != "messageEmpty":
                found.add(message_id)
        # Only an explicit ``messageEmpty`` means "deleted"; an id the server
        # did not mention at all is treated as still existing (never delete on
        # an ambiguous answer).
        return found | (set(ids) - answered)

    @staticmethod
    def _peer_reference(channel: str) -> str:
        if channel.startswith("@") or ":" in channel or "eitaa.com/" in channel \
                or "eitaa.ir/" in channel:
            return channel
        return f"@{channel}"

    # -- media download --------------------------------------------------
    def download_ref(self, ref: Dict[str, Any], max_bytes: int) -> bytes:
        return self._run(self._download_ref_async(ref, max_bytes))

    async def _download_ref_async(self, ref: Dict[str, Any], max_bytes: int) -> bytes:
        location = ref.get("location")
        size = int(ref.get("size") or 0)
        if not isinstance(location, dict):
            raise RuntimeError("media reference has no upload location")
        if size > max_bytes:
            raise ValueError(f"file larger than limit ({max_bytes} bytes)")
        client = self._ensure_client()
        chunks: List[bytes] = []
        offset = 0
        while True:
            if size and offset >= size:
                break
            limit = DOWNLOAD_CHUNK if not size else min(DOWNLOAD_CHUNK, size - offset)
            response = await client.invoke_object(
                "upload.getFile",
                {
                    "location": location,
                    "offset": offset,
                    "limit": limit,
                    "cdn_supported": False,
                },
                kind="download",
            )
            if not isinstance(response, dict) or response.get("_") != "upload.file":
                kind = response.get("_") if isinstance(response, dict) else type(response).__name__
                raise RuntimeError(f"unsupported download response: {kind}")
            chunk = response.get("bytes") or b""
            if not isinstance(chunk, (bytes, bytearray)) or not chunk:
                break
            chunks.append(bytes(chunk))
            offset += len(chunk)
            if offset > max_bytes:
                raise ValueError(f"file larger than limit ({max_bytes} bytes)")
            if not size and len(chunk) < limit:
                break
        data = b"".join(chunks)
        if size and len(data) < size:
            raise RuntimeError(f"download stopped at {len(data)} of {size} bytes")
        return data

    def download(self, url: str, max_bytes: int) -> bytes:
        # Media from the account reader carries an upload location (``ref``)
        # instead of a URL; only the public-page reader downloads http URLs.
        if url.startswith("http"):
            return super().download(url, max_bytes)
        raise RuntimeError("account reader cannot download a non-URL reference")

    def __enter__(self) -> "AccountEitaaClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _looks_like_unknown_peer(exc: BaseException) -> bool:
    text = str(exc).upper()
    return any(
        marker in text
        for marker in (
            "USERNAME_NOT_OCCUPIED",
            "USERNAME_INVALID",
            "PEER_ID_INVALID",
            "CHANNEL_PRIVATE",
            "CHANNEL_INVALID",
            "NO EITAA PEER FOUND",
            "RESOLVED USERNAME DID NOT INCLUDE",
            "CHAT_ID_INVALID",
        )
    )
