"""Unit tests for the signed-in Eitaa account reader (no network).

The eitaa-cli library is an optional dependency, so the client is replaced by
a small fake that returns the same decoded TL dictionaries the real client
produces (``messages.Messages`` / ``upload.File``).
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from eitaa2bale.config import ChannelPair, Settings, load_settings
from eitaa2bale.eitaa import build_eitaa_client
from eitaa2bale.account_login import EitaaSessionMissing, normalize_session_document
from eitaa2bale.eitaa_account import (
    AccountEitaaClient,
    _EntityMaps,
    _largest_photo_size,
    post_from_tl_message,
    render_tl_text,
)

try:  # the real library is only needed for eitaa-cli's TL shapes in a few tests
    import eitaa_cli  # noqa: F401
    HAVE_EITAA_CLI = True
except Exception:  # pragma: no cover - optional dependency
    HAVE_EITAA_CLI = False

TF = (Path(__file__).parent / "fixtures" / "channel_page.html").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# TL message helpers
# --------------------------------------------------------------------------

def tl_text_message(msg_id=10, text="سلام دنیا", **extra):
    message = {
        "_": "message",
        "id": msg_id,
        "date": 1766000000,
        "message": text,
        "peer_id": {"_": "peerChannel", "channel_id": 555},
    }
    message.update(extra)
    return message


def tl_photo(photo_id=77, sizes=None):
    return {
        "_": "messageMediaPhoto",
        "photo": {
            "_": "photo",
            "id": photo_id,
            "access_hash": 1234,
            "file_reference": b"ref-photo",
            "date": 1766000000,
            "sizes": sizes if sizes is not None else [
                {"_": "photoStrippedSize", "type": "i", "bytes": b"tiny"},
                {"_": "photoSize", "type": "m", "w": 320, "h": 240, "size": 12000},
                {"_": "photoSizeProgressive", "type": "x", "w": 800, "h": 600, "sizes": [2000, 40000]},
            ],
            "dc_id": 1,
        },
    }


def tl_document(doc_id=88, mime="application/pdf", size=5000, attributes=None, thumbs=None):
    return {
        "_": "messageMediaDocument",
        "document": {
            "_": "document",
            "id": doc_id,
            "access_hash": 4321,
            "file_reference": b"ref-doc",
            "date": 1766000000,
            "mime_type": mime,
            "size": size,
            "dc_id": 1,
            "attributes": attributes if attributes is not None else [
                {"_": "documentAttributeFilename", "file_name": "گزارش.pdf"},
            ],
            "thumbs": thumbs or [],
        },
    }


def tl_video(doc_id=99, size=900000, duration=31):
    return {
        "_": "messageMediaDocument",
        "document": {
            "_": "document",
            "id": doc_id,
            "access_hash": 999,
            "file_reference": b"ref-video",
            "date": 1766000000,
            "mime_type": "video/mp4",
            "size": size,
            "dc_id": 1,
            "attributes": [
                {"_": "documentAttributeVideo", "duration": duration, "w": 640, "h": 480},
                {"_": "documentAttributeFilename", "file_name": "clip.mp4"},
            ],
            "thumbs": [
                {"_": "photoStrippedSize", "type": "i", "bytes": b"tiny"},
                {"_": "photoSize", "type": "m", "w": 160, "h": 120, "size": 3000},
            ],
        },
    }


def tl_sticker(doc_id=55):
    return {
        "_": "messageMediaDocument",
        "document": {
            "_": "document",
            "id": doc_id,
            "access_hash": 55,
            "file_reference": b"ref-sticker",
            "date": 1766000000,
            "mime_type": "image/webp",
            "size": 8000,
            "dc_id": 1,
            "attributes": [
                {"_": "documentAttributeSticker", "alt": "😀"},
                {"_": "documentAttributeFilename", "file_name": "sticker.webp"},
            ],
            "thumbs": [],
        },
    }


# --------------------------------------------------------------------------
# Text / entities
# --------------------------------------------------------------------------

class RenderTextTests(unittest.TestCase):
    def test_plain_text_escapes_markdown_specials(self):
        self.assertEqual(render_tl_text("a_b*c"), "a\\_b\\*c")

    def test_bold_and_italic(self):
        text = "hello world"
        entities = [
            {"_": "messageEntityBold", "offset": 0, "length": 5},
            {"_": "messageEntityItalic", "offset": 6, "length": 5},
        ]
        # Bale Markdown is single-marker: *bold* and _italic_
        self.assertEqual(render_tl_text(text, entities), "*hello* _world_")

    def test_text_url_becomes_markdown_link(self):
        text = "see docs now"
        entities = [{"_": "messageEntityTextUrl", "offset": 4, "length": 4, "url": "https://e.com/a"}]
        self.assertEqual(render_tl_text(text, entities), "see [docs](https://e.com/a) now")

    def test_bare_url_label_is_not_duplicated(self):
        text = "https://e.com/a"
        entities = [{"_": "messageEntityTextUrl", "offset": 0, "length": 15, "url": "https://e.com/a"}]
        self.assertEqual(render_tl_text(text, entities), "https://e.com/a")

    def test_utf16_offsets_with_emoji(self):
        # 😀 is 2 UTF-16 units, so "bold" starts at offset 4 (after "😀 ab"? no: "😀 "=3 units)
        text = "😀 bold"
        entities = [{"_": "messageEntityBold", "offset": 3, "length": 4}]
        self.assertEqual(render_tl_text(text, entities), "😀 *bold*")

    def test_line_breaks_are_preserved(self):
        self.assertEqual(render_tl_text("one\ntwo"), "one\ntwo")

    def test_unknown_entity_is_ignored(self):
        text = "hello"
        self.assertEqual(render_tl_text(text, [{"_": "messageEntityHashtag", "offset": 0, "length": 5}]),
                         "hello")


# --------------------------------------------------------------------------
# TL media -> Post
# --------------------------------------------------------------------------

class MessageMappingTests(unittest.TestCase):
    def test_text_message(self):
        post = post_from_tl_message(tl_text_message(), "testentegal")
        assert post is not None
        self.assertEqual(post.channel, "testentegal")
        self.assertEqual(post.id, 10)
        self.assertEqual(post.text, "سلام دنیا")
        self.assertEqual(post.url, "https://eitaa.com/testentegal/10")
        self.assertEqual(post.published_at, "2025-12-17T19:33:20+00:00")
        self.assertFalse(post.is_service)
        self.assertEqual(post.media, [])

    def test_photo_picks_largest_downloadable_size(self):
        post = post_from_tl_message(
            tl_text_message(media=tl_photo()), "testentegal"
        )
        assert post is not None
        self.assertEqual(len(post.media), 1)
        item = post.media[0]
        self.assertEqual(item.kind, "photo")
        self.assertTrue(item.downloadable)
        self.assertEqual(item.filename, "photo-77.jpg")
        assert item.ref is not None
        self.assertEqual(item.ref["location"]["_"], "inputPhotoFileLocation")
        self.assertEqual(item.ref["location"]["thumb_size"], "x")
        self.assertEqual(item.ref["location"]["file_reference"], b"ref-photo")
        self.assertEqual(item.ref["size"], 40000)

    def test_progressive_photo_size_fallback(self):
        sizes = [
            {"_": "photoSize", "type": "m", "w": 320, "h": 240, "size": 12000},
            {"_": "photoCachedSize", "type": "y", "w": 800, "h": 600, "bytes": b"x"},
        ]
        self.assertEqual(_largest_photo_size({"sizes": sizes}), ("m", 12000))

    def test_document_is_downloadable_with_filename(self):
        post = post_from_tl_message(
            tl_text_message(media=tl_document()), "testentegal"
        )
        assert post is not None
        item = post.media[0]
        self.assertEqual(item.kind, "document")
        self.assertTrue(item.downloadable)
        self.assertEqual(item.filename, "گزارش.pdf")
        self.assertEqual(item.title, "گزارش.pdf")
        assert item.ref is not None
        self.assertEqual(item.ref["location"]["_"], "inputDocumentFileLocation")
        self.assertEqual(item.ref["size"], 5000)

    def test_video_has_duration_and_thumbnail_ref(self):
        post = post_from_tl_message(
            tl_text_message(media=tl_video()), "testentegal"
        )
        assert post is not None
        item = post.media[0]
        self.assertEqual(item.kind, "video")
        self.assertEqual(item.duration, 31)
        self.assertEqual(item.filename, "clip.mp4")
        assert item.thumb_ref is not None
        self.assertEqual(item.thumb_ref["location"]["thumb_size"], "m")
        self.assertEqual(item.thumb_ref["size"], 3000)

    def test_sticker(self):
        post = post_from_tl_message(
            tl_text_message(media=tl_sticker()), "testentegal"
        )
        assert post is not None
        item = post.media[0]
        self.assertEqual(item.kind, "sticker")
        self.assertEqual(item.filename, "sticker.webp")
        self.assertEqual(item.title, "")

    def test_forward_and_reply(self):
        message = tl_text_message(
            fwd_from={"from_id": {"_": "peerChannel", "channel_id": 42}, "date": 1765990000},
            reply_to={"reply_to_msg_id": 9},
        )
        maps = _EntityMaps({("channel", 42): "@otherchan"})
        post = post_from_tl_message(message, "testentegal", entities=maps)
        assert post is not None
        self.assertEqual(post.forwarded_from, "هدایت شده از @otherchan")
        self.assertEqual(post.reply_to, 9)

    def test_service_message_is_skipped_later_not_forwarded(self):
        message = {
            "_": "messageService",
            "id": 1,
            "date": 1766000000,
            "peer_id": {"_": "peerChannel", "channel_id": 555},
            "action": {"_": "messageActionPinMessage"},
        }
        post = post_from_tl_message(message, "testentegal")
        assert post is not None
        self.assertTrue(post.is_service)
        self.assertEqual(post.text, "سنجاق پیغام")
        self.assertEqual(post.media, [])

    def test_webpage_preview_is_not_media(self):
        message = tl_text_message(media={"_": "messageMediaWebPage", "webpage": {"url": "x"}})
        post = post_from_tl_message(message, "testentegal")
        assert post is not None
        self.assertEqual(post.media, [])
        self.assertEqual(post.unsupported, [])

    def test_empty_or_unknown_message_is_ignored(self):
        self.assertIsNone(post_from_tl_message({"_": "messageEmpty", "id": 0}, "chan"))
        self.assertIsNone(post_from_tl_message({"_": "message", "id": 0}, "chan"))


# --------------------------------------------------------------------------
# Session handling
# --------------------------------------------------------------------------

class SessionTests(unittest.TestCase):
    def test_flat_session_is_normalised_for_eitaa_cli(self):
        doc = normalize_session_document(
            {"token": "TOK", "imei": "abcdef1234567890__web", "phone_number": "989121234567"}, "eitaa2bale"
        )
        self.assertEqual(doc["active_profile"], "eitaa2bale")
        entry = doc["profiles"]["eitaa2bale"]
        self.assertEqual(entry["token"], "TOK")
        self.assertEqual(entry["imei"], "abcdef1234567890__web")

    def test_profiles_document_is_accepted(self):
        raw = {"active_profile": "p1", "profiles": {"p1": {"token": "T1", "imei": "I1"}}}
        doc = normalize_session_document(raw, "eitaa2bale")
        self.assertEqual(doc["profiles"]["eitaa2bale"]["token"], "T1")

    def test_missing_imei_is_generated(self):
        doc = normalize_session_document({"token": "T"}, "eitaa2bale")
        self.assertTrue(doc["profiles"]["eitaa2bale"]["imei"])
        self.assertTrue(doc["profiles"]["eitaa2bale"]["imei"].endswith("__web"))

    def test_missing_token_raises(self):
        with self.assertRaises(EitaaSessionMissing):
            normalize_session_document({"imei": "x"}, "eitaa2bale")

    def test_client_without_session_raises_helpful_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = AccountEitaaClient(os.path.join(tmp, "missing.json"))
            old = os.environ.pop("EITAA_SESSION_JSON", None)
            try:
                with self.assertRaises(EitaaSessionMissing) as ctx:
                    client._resolve_session_path()
                self.assertIn("EITAA_SESSION_JSON", str(ctx.exception))
            finally:
                if old is not None:
                    os.environ["EITAA_SESSION_JSON"] = old

    def test_session_from_env_is_materialised(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = AccountEitaaClient(os.path.join(tmp, "missing.json"))
            os.environ["EITAA_SESSION_JSON"] = json.dumps(
                {"token": "ENVTOK", "imei": "envimei__web", "phone_number": "98912"}
            )
            try:
                path = client._resolve_session_path()
                data = json.loads(Path(path).read_text(encoding="utf-8"))
                self.assertEqual(data["profiles"]["eitaa2bale"]["token"], "ENVTOK")
                self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
            finally:
                client._cleanup_temp()
                os.environ.pop("EITAA_SESSION_JSON", None)


# --------------------------------------------------------------------------
# Client behaviour with a fake async eitaa-cli client
# --------------------------------------------------------------------------

class FakeMessages:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def history(self, peer, *, limit=50, offset_id=0, **kw):
        self.calls.append((peer, limit, offset_id))
        idx = min(len(self.calls) - 1, len(self.pages) - 1)
        return self.pages[idx]


class FakeCli:
    def __init__(self, messages, files):
        self.messages = FakeMessages(messages)
        self.files = files
        self.download_calls = []
        self.closed = False

    async def invoke_object(self, method, params=None, *, kind="client", token=None):
        params = params or {}
        self.download_calls.append((method, params.get("offset"), params.get("limit"), kind))
        offset = params.get("offset", 0)
        data = self.files
        limit = params.get("limit", 0)
        chunk = data[offset:offset + limit]
        return {"_": "upload.file", "type": {"_": "storage.fileUnknown"}, "mtime": 0, "bytes": chunk}

    async def close(self):
        self.closed = True


def make_client(tmp, fake_cli):
    session_path = os.path.join(tmp, "eitaa_session.json")
    Path(session_path).write_text(
        json.dumps({"token": "TOK", "imei": "abc__web", "phone_number": "98912"}),
        encoding="utf-8",
    )
    client = AccountEitaaClient(session_path)
    created = {}

    async def fake_create():
        created["session_path"] = client._resolve_session_path()
        return fake_cli

    client._create_client = fake_create  # type: ignore[method-assign]
    return client, created


def history_response(messages, chats=None, users=None, count=None):
    return {
        "_": "messages.messages",
        "messages": messages,
        "chats": chats or [],
        "users": users or [],
        "count": count if count is not None else len(messages),
    }


class AccountClientTests(unittest.TestCase):
    def test_fetch_latest_returns_posts_ascending(self):
        page = history_response([
            tl_text_message(21, "دوم"),
            tl_text_message(20, "اول"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            client, _ = make_client(tmp, FakeCli([page], b"data"))
            posts = client.fetch_latest("testentegal", limit_pages=1)
            client.close()
        self.assertEqual([p.id for p in posts], [20, 21])
        self.assertEqual([p.text for p in posts], ["اول", "دوم"])

    def test_pagination_and_stop_at_id(self):
        page1 = history_response([tl_text_message(i) for i in range(101, 151)])
        page2 = history_response([tl_text_message(i) for i in range(51, 101)])
        page3 = history_response([tl_text_message(i) for i in range(1, 51)])
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeCli([page1, page2, page3], b"")
            client, _ = make_client(tmp, fake)
            posts = client.fetch_latest("testentegal", limit_pages=6, stop_at_id=60)
            client.close()
        self.assertEqual(fake.messages.calls[0][0], "@testentegal")
        self.assertEqual(fake.messages.calls[0][2], 0)
        self.assertEqual(fake.messages.calls[1][2], 101)
        # page 2 reaches down to 51 ≤ 60 → stop; page 3 (older than 60) is never fetched
        self.assertEqual(len(fake.messages.calls), 2)
        self.assertEqual(min(p.id for p in posts), 51)
        self.assertEqual(max(p.id for p in posts), 150)

    def test_stop_at_id_on_first_page_does_not_paginate(self):
        page = history_response([tl_text_message(i) for i in range(51, 101)])
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeCli([page], b"")
            client, _ = make_client(tmp, fake)
            posts = client.fetch_latest("testentegal", limit_pages=6, stop_at_id=50)
            client.close()
        self.assertEqual(len(fake.messages.calls), 1)
        self.assertEqual(len(posts), 50)

    def test_unknown_channel_raises_lookup_error(self):
        class FailingCli(FakeCli):
            async def history(self, peer, **kw):
                raise RuntimeError("contacts.resolveUsername: USERNAME_NOT_OCCUPIED (code 400)")

        with tempfile.TemporaryDirectory() as tmp:
            client, _ = make_client(tmp, FailingCli([], b""))
            with self.assertRaises(LookupError):
                client.fetch_latest("nosuchchan")

    def test_download_ref_chunks_upload_get_file(self):
        payload = b"x" * (512 * 1024 + 100)
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeCli([], payload)
            client, _ = make_client(tmp, fake)
            data = client.download_ref(
                {"location": {"_": "inputDocumentFileLocation", "id": 1}, "size": len(payload)},
                max_bytes=10 * 1024 * 1024,
            )
            client.close()
        self.assertEqual(data, payload)
        self.assertEqual([c[1] for c in fake.download_calls], [0, 512 * 1024])
        self.assertEqual({c[3] for c in fake.download_calls}, {"download"})

    def test_download_ref_rejects_oversize_before_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeCli([], b"")
            client, _ = make_client(tmp, fake)
            with self.assertRaises(ValueError):
                client.download_ref({"location": {"_": "x"}, "size": 100}, max_bytes=50)
            self.assertEqual(fake.download_calls, [])

    def test_client_is_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeCli([history_response([tl_text_message(1)])], b"")
            client, _ = make_client(tmp, fake)
            client.fetch_latest("testentegal", limit_pages=1)
            client.close()
            self.assertTrue(fake.closed)
            self.assertIsNone(client._loop)


# --------------------------------------------------------------------------
# Sync + config wiring
# --------------------------------------------------------------------------

class FakeBale:
    """Records every send/edit/delete call made by the Syncer."""

    def __init__(self):
        self.sent = []
        self.edits = []
        self.deletes = []
        self.fail_methods = set()

    def _record(self, method, data):
        from eitaa2bale.bale import BaleError
        self.sent.append((method, data))
        if method in self.fail_methods:
            raise BaleError(f"Bale {method} failed: unsupported", error_code=400,
                            description="unsupported")
        return {"message_id": len(self.sent)}

    def send_message(self, chat_id, text, **extra):
        return self._record("sendMessage", {"chat_id": chat_id, "text": text, **extra})

    def _file(self, method, chat_id, data, filename, caption, extra):
        return self._record(method, {"chat_id": chat_id, "filename": filename,
                                     "len": len(data), "caption": caption, **extra})

    def send_photo(self, chat_id, data, filename, caption=None, **extra):
        return self._file("sendPhoto", chat_id, data, filename, caption, extra)

    def send_video(self, chat_id, data, filename, caption=None, **extra):
        return self._file("sendVideo", chat_id, data, filename, caption, extra)

    def send_animation(self, chat_id, data, filename, caption=None, **extra):
        return self._file("sendAnimation", chat_id, data, filename, caption, extra)

    def send_audio(self, chat_id, data, filename, caption=None, **extra):
        return self._file("sendAudio", chat_id, data, filename, caption, extra)

    def send_voice(self, chat_id, data, filename, caption=None, **extra):
        return self._file("sendVoice", chat_id, data, filename, caption, extra)

    def send_document(self, chat_id, data, filename, caption=None, **extra):
        return self._file("sendDocument", chat_id, data, filename, caption, extra)

    def send_sticker(self, chat_id, data, filename, **extra):
        return self._record("sendSticker", {"chat_id": chat_id, "filename": filename,
                                            "len": len(data)})

    def send_media_group(self, chat_id, items, **extra):
        self.sent.append(("sendMediaGroup", {"chat_id": chat_id, "items": items, **extra}))
        if "sendMediaGroup" in self.fail_methods:
            from eitaa2bale.bale import BaleError
            raise BaleError("Bale sendMediaGroup failed: unsupported", error_code=400)
        start = len(self.sent) * 10
        return [{"message_id": start + i} for i in range(len(items))]

    def send_location(self, chat_id, latitude, longitude, **extra):
        return self._record("sendLocation", {"chat_id": chat_id, "latitude": latitude,
                                             "longitude": longitude, **extra})

    def send_contact(self, chat_id, phone_number, first_name, last_name=None, **extra):
        return self._record("sendContact", {"chat_id": chat_id, "phone_number": phone_number,
                                            "first_name": first_name, "last_name": last_name,
                                            **extra})

    def edit_message_text(self, chat_id, message_id, text, **extra):
        self.edits.append(("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                                "text": text}))
        return {"message_id": message_id}

    def edit_message_caption(self, chat_id, message_id, caption, **extra):
        self.edits.append(("editMessageCaption", {"chat_id": chat_id, "message_id": message_id,
                                                   "caption": caption}))
        return {"message_id": message_id}

    def delete_message(self, chat_id, message_id):
        self.deletes.append((chat_id, message_id))
        return True

    def get_me(self):
        return {"id": 1, "username": "bot"}


class AccountSyncTests(unittest.TestCase):
    def _run_deliver(self, post, files=b"PDFDATA"):
        from eitaa2bale.state import State
        from eitaa2bale.sync import Syncer

        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeCli([], files)
            client, _ = make_client(tmp, fake)
            state = State.load(os.path.join(tmp, "state.json"))
            bale = FakeBale()
            settings = Settings(
                channels=[ChannelPair("testentegal", "@testentegal")],
                bale_token="t",
            )
            syncer = Syncer(settings, state, eitaa=client, bale=bale)
            entry = state.channel("testentegal", "@testentegal")
            syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post, force=True)
            client.close()
            return bale.sent

    def test_document_is_uploaded_to_bale(self):
        post = post_from_tl_message(tl_text_message(30, "فایل", media=tl_document(size=5000)), "testentegal")
        sent = self._run_deliver(post, files=b"P" * 5000)
        self.assertEqual(sent[0][0], "sendDocument")
        self.assertEqual(sent[0][1]["filename"], "گزارش.pdf")
        self.assertEqual(sent[0][1]["len"], 5000)
        self.assertEqual(sent[0][1]["caption"], "فایل")

    def test_photo_is_uploaded_to_bale(self):
        # the largest photo size in tl_photo() is 40000 bytes
        post = post_from_tl_message(tl_text_message(31, "عکس", media=tl_photo()), "testentegal")
        sent = self._run_deliver(post, files=b"J" * 40000)
        self.assertEqual(sent[0][0], "sendPhoto")
        self.assertEqual(sent[0][1]["len"], 40000)

    def test_failed_video_download_falls_back_to_thumbnail(self):
        from eitaa2bale.state import State
        from eitaa2bale.sync import Syncer

        post = post_from_tl_message(tl_text_message(32, "ویدیو", media=tl_video()), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeCli([], b"")
            client, _ = make_client(tmp, fake)

            def flaky(ref, max_bytes):
                location = ref.get("location", {})
                if location.get("_") == "inputDocumentFileLocation" and location.get("thumb_size") == "":
                    raise RuntimeError("video too large")  # the video itself
                return b"THUMB"

            client.download_ref = flaky  # type: ignore[method-assign]
            state = State.load(os.path.join(tmp, "state.json"))
            bale = FakeBale()
            settings = Settings(channels=[ChannelPair("testentegal", "@testentegal")], bale_token="t")
            syncer = Syncer(settings, state, eitaa=client, bale=bale)
            entry = state.channel("testentegal", "@testentegal")
            syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post, force=True)
            client.close()
        self.assertEqual(bale.sent[0][0], "sendPhoto")
        self.assertEqual(bale.sent[0][1]["filename"], "video_preview.jpg")
        self.assertEqual(bale.sent[0][1]["caption"], "ویدیو")

    def test_sticker_uses_send_sticker_and_caption_follows(self):
        post = post_from_tl_message(tl_text_message(34, "استیکر", media=tl_sticker()), "testentegal")
        sent = self._run_deliver(post, files=b"R" * 8000)  # tl_sticker() says 8000 bytes
        self.assertEqual([m for m, _ in sent], ["sendSticker", "sendMessage"])
        self.assertEqual(sent[0][1]["filename"], "sticker.webp")
        # Bale's sendSticker has no caption parameter, so the text follows
        self.assertEqual(sent[1][1]["text"], "استیکر")

    def test_sticker_falls_back_to_document_when_bale_rejects_it(self):
        from eitaa2bale.state import State
        from eitaa2bale.sync import Syncer

        post = post_from_tl_message(tl_text_message(35, "", media=tl_sticker()), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            client, _ = make_client(tmp, FakeCli([], b"R" * 8000))
            state = State.load(os.path.join(tmp, "state.json"))
            bale = FakeBale()
            bale.fail_methods.add("sendSticker")
            settings = Settings(channels=[ChannelPair("testentegal", "@testentegal")], bale_token="t")
            syncer = Syncer(settings, state, eitaa=client, bale=bale)
            entry = state.channel("testentegal", "@testentegal")
            syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post, force=True)
            client.close()
        self.assertEqual([m for m, _ in bale.sent], ["sendSticker", "sendDocument"])

    def test_failed_document_download_keeps_name_note(self):
        from eitaa2bale.state import State
        from eitaa2bale.sync import Syncer

        post = post_from_tl_message(tl_text_message(33, "متن", media=tl_document()), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            client, _ = make_client(tmp, FakeCli([], b""))
            client.download_ref = lambda ref, max_bytes: (_ for _ in ()).throw(RuntimeError("nope"))  # type: ignore[method-assign]
            state = State.load(os.path.join(tmp, "state.json"))
            bale = FakeBale()
            settings = Settings(channels=[ChannelPair("testentegal", "@testentegal")], bale_token="t")
            syncer = Syncer(settings, state, eitaa=client, bale=bale)
            entry = state.channel("testentegal", "@testentegal")
            syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post, force=True)
            client.close()
        self.assertEqual(bale.sent[0][0], "sendMessage")
        self.assertIn("متن", bale.sent[0][1]["text"])
        self.assertIn("گزارش.pdf", bale.sent[0][1]["text"])
        self.assertEqual(entry["processed"]["33"]["status"], "ok")

    def test_service_message_is_not_sent(self):
        from eitaa2bale.state import State
        from eitaa2bale.sync import Syncer

        post = post_from_tl_message({
            "_": "messageService", "id": 1, "date": 1766000000,
            "action": {"_": "messageActionPinMessage"},
        }, "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            client, _ = make_client(tmp, FakeCli([], b""))
            state = State.load(os.path.join(tmp, "state.json"))
            bale = FakeBale()
            settings = Settings(channels=[ChannelPair("testentegal", "@testentegal")], bale_token="t")
            syncer = Syncer(settings, state, eitaa=client, bale=bale)
            entry = state.channel("testentegal", "@testentegal")
            ok = syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post)
            client.close()
        self.assertTrue(ok)
        self.assertEqual(bale.sent, [])
        self.assertEqual(entry["processed"]["1"]["status"], "skipped")


class PhoneInputTests(unittest.TestCase):
    def test_persian_digits_and_prefixes(self):
        from eitaa2bale.account_login import normalize_phone_input as n

        self.assertEqual(n("۰۹۱۲۱۲۳۴۵۶۷"), "989121234567")
        self.assertEqual(n("09121234567"), "989121234567")
        self.assertEqual(n("+98 912 123 4567"), "989121234567")
        self.assertEqual(n("0098 912 123 4567"), "989121234567")
        self.assertEqual(n("989121234567"), "989121234567")
        self.assertEqual(n("9121234567"), "989121234567")
        self.assertEqual(n("+49 170 1234567"), "491701234567")

    def test_too_short_is_rejected(self):
        from eitaa2bale.account_login import normalize_phone_input as n

        with self.assertRaises(ValueError):
            n("0912")
        with self.assertRaises(ValueError):
            n("")


class OtpCodeInputTests(unittest.TestCase):
    def test_digits_are_normalized(self):
        from eitaa2bale.account_login import normalize_otp_code as n

        self.assertEqual(n("12345"), "12345")
        self.assertEqual(n(" ۱۲۳۴۵ "), "12345")
        self.assertEqual(n("١٢٣٤٥"), "12345")
        self.assertEqual(n("12-34 5"), "12345")

    def test_empty_code_is_rejected(self):
        from eitaa2bale.account_login import normalize_otp_code as n

        with self.assertRaises(ValueError):
            n("")
        with self.assertRaises(ValueError):
            n("abc")


class DeviceIdHandoffTests(unittest.TestCase):
    def test_imei_is_kept_between_request_code_and_sign_in(self):
        import tempfile
        from eitaa2bale.account_login import _seed_profile_imei

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "eitaa_session.json")
            first = _seed_profile_imei(path, "eitaa2bale", "989121234567")
            self.assertTrue(first.endswith("__web"))
            self.assertEqual(len(first), 21)
            # A second call without an explicit imei reuses the stored one.
            self.assertEqual(_seed_profile_imei(path, "eitaa2bale"), first)
            # The sign-in run passes the imei from the challenge hand-off.
            handed = _seed_profile_imei(path, "eitaa2bale", "989121234567",
                                        imei="handedoverimei1__web")
            self.assertEqual(handed, "handedoverimei1__web")
            self.assertEqual(_seed_profile_imei(path, "eitaa2bale"), handed)
            written = json.loads(open(path, encoding="utf-8").read())
            self.assertEqual(written["profiles"]["eitaa2bale"]["imei"], handed)


class SessionOutputTests(unittest.TestCase):
    def test_session_json_is_printed_unmasked_between_markers(self):
        """The JSON must stay readable: an ::add-mask:: line hides it in the log."""
        import io
        import contextlib
        from eitaa2bale import account_login as al

        calls = {}

        def fake_sign_in(phone, code_hash, code, *, profile, session_file, first_name="", last_name="", imei=""):
            calls["args"] = (phone, code_hash, code, profile, first_name, imei)
            return {"token": "tok", "imei": "deviceimei1234__web", "phone_number": phone, "user": None}

        old_sign_in = al.sign_in
        old_argv = os.environ.get("EITAA_ACCOUNT_SESSION")
        os.environ["EITAA_ACCOUNT_SESSION"] = "unused-session.json"
        al.sign_in = fake_sign_in
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = al._cli_sign_in(["989121234567", "HASH", "۱۲۳۴۵", "Ali"])
        finally:
            al.sign_in = old_sign_in
            if old_argv is None:
                os.environ.pop("EITAA_ACCOUNT_SESSION", None)
            else:
                os.environ["EITAA_ACCOUNT_SESSION"] = old_argv
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertNotIn("::add-mask::", out)
        self.assertIn("--- EITAA_SESSION_JSON START ---", out)
        self.assertIn('"token": "tok"', out.replace('"token":"tok"', '"token": "tok"'))
        # Persian digits are normalized before reaching eitaa-cli.
        self.assertEqual(calls["args"][2], "12345")


class OtpHintTests(unittest.TestCase):
    def test_invalid_code_gets_a_retry_instruction(self):
        from eitaa2bale.account_login import _otp_hint

        self.assertIn("request-code", _otp_hint(RuntimeError("auth.signIn: PHONE_CODE_INVALID (code 400)")))
        self.assertIn("منقضی", _otp_hint(RuntimeError("PHONE_CODE_EXPIRED")))
        self.assertEqual(_otp_hint(RuntimeError("something else")), "")


class SettingsPathTests(unittest.TestCase):
    def test_session_file_is_a_path(self):
        try:
            from eitaa2bale.account_login import _settings
        except Exception:
            self.skipTest("eitaa-cli not installed")
        try:
            settings = _settings("p", "some-session.json", "false")
        except ImportError:
            self.skipTest("eitaa-cli not installed")
        self.assertEqual(str(settings.session_file), "some-session.json")
        self.assertFalse(settings.http2)


class EnvCleaningTests(unittest.TestCase):
    def test_empty_eitaa_variables_are_removed(self):
        from eitaa2bale.account_login import clean_eitaa_env

        os.environ["EITAA_HTTP2"] = ""
        os.environ["EITAA_ENDPOINT"] = "   "
        os.environ["EITAA_TIMEOUT"] = "45"
        try:
            clean_eitaa_env()
            self.assertNotIn("EITAA_HTTP2", os.environ)
            self.assertNotIn("EITAA_ENDPOINT", os.environ)
            self.assertEqual(os.environ.get("EITAA_TIMEOUT"), "45")
        finally:
            os.environ.pop("EITAA_HTTP2", None)
            os.environ.pop("EITAA_ENDPOINT", None)
            os.environ.pop("EITAA_TIMEOUT", None)

    def test_settings_tolerate_an_empty_http2_variable(self):
        try:
            from eitaa2bale.account_login import _settings
        except Exception:
            self.skipTest("eitaa-cli not installed")
        os.environ["EITAA_HTTP2"] = ""  # what Actions passes for an unset Variable
        try:
            try:
                settings = _settings("p", "s.json")
            except ImportError:
                self.skipTest("eitaa-cli not installed")
            self.assertTrue(settings.http2)  # default: HTTP/2 on
        finally:
            os.environ.pop("EITAA_HTTP2", None)


class ConfigWiringTests(unittest.TestCase):
    def test_default_source_is_account(self):
        settings = Settings(channels=[ChannelPair("a", "@b")], bale_token="t")
        self.assertEqual(settings.eitaa_source, "account")
        client = build_eitaa_client(settings)
        self.assertIsInstance(client, AccountEitaaClient)

    def test_page_source_returns_public_page_reader(self):
        from eitaa2bale.eitaa import EitaaClient

        settings = Settings(channels=[ChannelPair("a", "@b")], bale_token="t",
                            eitaa_source="page")
        client = build_eitaa_client(settings)
        self.assertIs(type(client), EitaaClient)

    def test_unknown_source_raises(self):
        settings = Settings(channels=[ChannelPair("a", "@b")], bale_token="t",
                            eitaa_source="ftp")
        with self.assertRaises(ValueError):
            build_eitaa_client(settings)

    def test_validate_rejects_unknown_source(self):
        settings = Settings(channels=[ChannelPair("a", "@b")], bale_token="t",
                            eitaa_source="nope")
        with self.assertRaises(ValueError):
            settings.validate()

    def test_env_overrides_source(self):
        old = os.environ.get("EITAA_SOURCE")
        os.environ["EITAA_SOURCE"] = "page"
        try:
            settings = load_settings("config.json")
            self.assertEqual(settings.eitaa_source, "page")
        finally:
            if old is None:
                os.environ.pop("EITAA_SOURCE", None)
            else:
                os.environ["EITAA_SOURCE"] = old


# --------------------------------------------------------------------------
# Expired-token handling (eitaa_updates_expire_token → eitaaRefreshToken)
# --------------------------------------------------------------------------

class _RefreshSettings:
    layer = 135
    flags = 32
    build_version = 2496
    app_version = "4.6.12 K"

    class web_profile:  # noqa: N801 - simple namespace stand-in
        @staticmethod
        def app_info(**kw):
            return {"_": "eitaaAppInfo", **kw}


class _RefreshProfile:
    def __init__(self, token="OLD"):
        self.token = token
        self.imei = "abc__web"


class FakeRefreshCli:
    """Stand-in for an eitaa-cli client whose account token has expired."""

    def __init__(self, refresh_predicate="eitaa_updates_token", token="OLD"):
        self.refresh_predicate = refresh_predicate
        self.refresh_calls = 0
        self.calls = []
        self.settings = _RefreshSettings()
        self.profile = _RefreshProfile(token)

        class _Codec:
            @staticmethod
            def encode_method(method, params=None):
                return (method + "|" + repr(params or {})).encode("utf-8")

            def decode_response(inner_self, method, raw):
                if method == "eitaaRefreshToken":
                    if self.refresh_predicate == "eitaa_updates_token":
                        return {"_": "eitaa_updates_token", "token": "NEW", "expire": 0, "date": 0}
                    return {"_": self.refresh_predicate}
                return None

        self.codec = _Codec()

        class _Transport:
            @staticmethod
            async def post(payload, **kw):
                self.refresh_calls += 1
                return b"raw"

            @staticmethod
            async def close():
                return None

        self.transport = _Transport()

    async def invoke(self, method, params=None, *, kind="client", token=None):
        # An expired token comes back as the eitaa_updates_expire_token
        # predicate for every method; the refreshed one ("NEW") works.
        self.calls.append((method, self.profile.token))
        if self.profile.token == "OLD":
            return {"_": "eitaa_updates_expire_token"}
        return {"_": "messages.messages", "messages": [], "chats": [], "users": [], "count": 0}


class TokenRefreshTests(unittest.TestCase):
    @staticmethod
    def _run(coro):
        import asyncio

        return asyncio.new_event_loop().run_until_complete(coro)

    def test_expired_token_is_refreshed_and_the_call_retried(self):
        from eitaa2bale.eitaa_account import _install_token_refresh

        fake = FakeRefreshCli()
        _install_token_refresh(fake)
        result = self._run(fake.invoke("messages.getHistory", {"peer": "x"}))
        self.assertEqual(result["_"], "messages.messages")
        self.assertEqual(fake.refresh_calls, 1)
        self.assertEqual(fake.profile.token, "NEW")
        self.assertEqual([c[1] for c in fake.calls], ["OLD", "NEW"])

    def test_non_expired_response_is_passed_through(self):
        from eitaa2bale.eitaa_account import _install_token_refresh

        fake = FakeRefreshCli(token="FRESH")
        _install_token_refresh(fake)
        result = self._run(fake.invoke("messages.getHistory", {"peer": "x"}))
        self.assertEqual(result["_"], "messages.messages")
        self.assertEqual(fake.refresh_calls, 0)
        self.assertEqual(fake.profile.token, "FRESH")

    def test_refresh_returning_no_token_leaves_the_call_alone(self):
        from eitaa2bale.eitaa_account import _install_token_refresh

        fake = FakeRefreshCli(refresh_predicate="eitaa_token_updating")
        _install_token_refresh(fake)
        result = self._run(fake.invoke("messages.getHistory", {"peer": "x"}))
        self.assertEqual(result["_"], "eitaa_updates_expire_token")
        self.assertEqual(fake.profile.token, "OLD")
        self.assertEqual(fake.refresh_calls, 2)

    def test_wrapper_is_installed_only_once(self):
        from eitaa2bale.eitaa_account import _install_token_refresh

        fake = FakeRefreshCli()
        _install_token_refresh(fake)
        first = fake.invoke
        _install_token_refresh(fake)
        self.assertIs(fake.invoke, first)


if __name__ == "__main__":
    unittest.main()
