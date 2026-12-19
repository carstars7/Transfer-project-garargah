"""Tests for the Eitaa↔Bale feature parity work.

Covers: every text entity, every media type, albums, polls / locations /
contacts, Bale method selection with document fallback, reply mapping, edit
propagation (text + caption + replacement) and delete propagation.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from eitaa2bale.bale import BaleClient, BaleError, MAX_ALBUM_CAPTION_CHARS
from eitaa2bale.config import ChannelPair, Settings, load_settings
from eitaa2bale.eitaa import MediaItem, Post, parse_channel_page
from eitaa2bale.eitaa_account import post_from_tl_message, render_tl_text
from eitaa2bale.rubika import RubikaError
from eitaa2bale.state import State
from eitaa2bale.sync import Syncer, poll_text

FIXTURE = (Path(__file__).parent / "fixtures" / "channel_page.html").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def tl_message(msg_id=10, text="متن", **extra):
    message = {
        "_": "message",
        "id": msg_id,
        "date": 1766000000,
        "message": text,
        "peer_id": {"_": "peerChannel", "channel_id": 555},
    }
    message.update(extra)
    return message


def tl_document(attributes, mime="application/octet-stream", size=1000, doc_id=90, name=None):
    attrs = list(attributes)
    if name:
        attrs.append({"_": "documentAttributeFilename", "file_name": name})
    return {
        "_": "messageMediaDocument",
        "document": {
            "_": "document",
            "id": doc_id,
            "access_hash": 7,
            "file_reference": b"ref",
            "size": size,
            "mime_type": mime,
            "attributes": attrs,
            "thumbs": [{"_": "photoSize", "type": "m", "size": 200}],
        },
    }


class FakeBale:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.deletes = []
        self.pins = []
        self.unpins = []
        self.fail_methods = set()
        self.fail_pin = False
        self.fail_unpin = False
        self._next_id = 0

    def _new_id(self):
        self._next_id += 1
        return self._next_id

    def _record(self, method, data):
        self.sent.append((method, data))
        if method in self.fail_methods:
            raise BaleError(f"Bale {method} failed: unsupported", error_code=400)
        return {"message_id": self._new_id()}

    def send_message(self, chat_id, text, **extra):
        return self._record("sendMessage", {"chat_id": chat_id, "text": text, **extra})

    def _file(self, method, chat_id, data, filename, caption, extra):
        return self._record(method, {"chat_id": chat_id, "filename": filename,
                                     "len": len(data), "caption": caption, **extra})

    def send_photo(self, chat_id, data, filename="photo.jpg", caption=None, **extra):
        return self._file("sendPhoto", chat_id, data, filename, caption, extra)

    def send_video(self, chat_id, data, filename="video.mp4", caption=None, **extra):
        return self._file("sendVideo", chat_id, data, filename, caption, extra)

    def send_animation(self, chat_id, data, filename="animation.mp4", caption=None, **extra):
        return self._file("sendAnimation", chat_id, data, filename, caption, extra)

    def send_audio(self, chat_id, data, filename="audio.mp3", caption=None, **extra):
        return self._file("sendAudio", chat_id, data, filename, caption, extra)

    def send_voice(self, chat_id, data, filename="voice.ogg", caption=None, **extra):
        return self._file("sendVoice", chat_id, data, filename, caption, extra)

    def send_document(self, chat_id, data, filename="file.bin", caption=None, **extra):
        return self._file("sendDocument", chat_id, data, filename, caption, extra)

    def send_sticker(self, chat_id, data, filename="sticker.webp", **extra):
        return self._record("sendSticker", {"chat_id": chat_id, "filename": filename,
                                            "len": len(data)})

    def send_media_group(self, chat_id, items, **extra):
        self.sent.append(("sendMediaGroup", {"chat_id": chat_id, "items": items, **extra}))
        if "sendMediaGroup" in self.fail_methods:
            raise BaleError("Bale sendMediaGroup failed: unsupported", error_code=400)
        return [{"message_id": self._new_id()} for _ in items]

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

    def pin_chat_message(self, chat_id, message_id, disable_notification=True):
        self.pins.append((chat_id, int(message_id), disable_notification))
        if self.fail_pin:
            raise BaleError("Bale pinChatMessage failed: insufficient rights", error_code=400)
        return True

    def unpin_chat_message(self, chat_id, message_id):
        self.unpins.append((chat_id, int(message_id)))
        if self.fail_unpin:
            raise BaleError("Bale unpinChatMessage failed: insufficient rights", error_code=400)
        return True


class FakeRubika:
    """Rubika Bot API stand-in; ids are strings, matching the real API."""

    def __init__(self):
        self.sent = []
        self.edits = []
        self.deletes = []
        self.pins = []
        self.unpins = []
        self.fail = False
        self.fail_delete = False
        self.fail_pin = False
        self.fail_unpin = False
        self._next_id = 0

    def _new_id(self):
        self._next_id += 1
        return f"R{self._next_id}"

    def _send(self, method, data):
        self.sent.append((method, data))
        if self.fail:
            raise RubikaError("Rubika temporarily unavailable")
        return {"message_id": self._new_id()}

    def send_message(self, chat_id, text, **extra):
        return self._send("sendMessage", {"chat_id": chat_id, "text": text, **extra})

    def send_file(self, chat_id, data, filename, file_type, text=None, reply_to_message_id=None):
        fields = {"chat_id": chat_id, "filename": filename, "file_type": file_type,
                  "len": len(data), "text": text, "reply_to_message_id": reply_to_message_id}
        return self._send("sendFile", fields)

    def send_location(self, chat_id, latitude, longitude, **extra):
        return self._send("sendLocation", {"chat_id": chat_id, "latitude": latitude,
                                            "longitude": longitude, **extra})

    def send_contact(self, chat_id, first_name, phone_number, last_name=None, **extra):
        return self._send("sendContact", {"chat_id": chat_id, "first_name": first_name,
                                           "phone_number": phone_number, "last_name": last_name,
                                           **extra})

    def edit_message_text(self, chat_id, message_id, text):
        self.edits.append(("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                                "text": text}))
        return {"message_id": message_id}

    def delete_message(self, chat_id, message_id):
        self.deletes.append((chat_id, message_id))
        if self.fail_delete:
            raise RubikaError("Rubika delete temporarily unavailable")
        return True

    def pin_chat_message(self, chat_id, message_id, disable_notification=True):
        self.pins.append((chat_id, str(message_id), disable_notification))
        if self.fail_pin:
            raise RubikaError("Rubika pinChatMessage failed: insufficient rights")
        return True

    def unpin_chat_message(self, chat_id, message_id):
        self.unpins.append((chat_id, str(message_id)))
        if self.fail_unpin:
            raise RubikaError("Rubika unpinChatMessage failed: insufficient rights")
        return True


class FakeEitaa:
    """Account-reader stand-in returning the posts the test hands it."""

    def __init__(self, posts, coverage=None):
        self.posts = posts
        self.hidden_posts = {}
        self.pinned_message_id = None
        self.pin_read_error = None
        self.last_fetch_coverage = coverage if coverage is not None else (
            min(p.id for p in posts) if posts else None)
        self.blob = b"DATA"

    def fetch_latest(self, channel, limit_pages=6, stop_at_id=None):
        return sorted(self.posts, key=lambda p: p.id)

    def get_pinned_message_id(self, channel):
        if self.pin_read_error:
            raise self.pin_read_error
        return self.pinned_message_id

    def fetch_post(self, channel, message_id):
        for post in [*self.posts, *self.hidden_posts.values()]:
            if post.id == int(message_id):
                return post
        return None

    def download_ref(self, ref, max_bytes):
        return self.blob

    def download(self, url, max_bytes):
        return self.blob

    def close(self):
        pass


class SyncForTests(Syncer):
    """Syncer with a helper that forwards the given posts as a first run."""

    def _sync_pair_initial(self, pair):
        entry = self.state.channel(pair.eitaa, pair.bale)
        posts = self.eitaa.fetch_latest(pair.eitaa)
        self.settings.initial_sync = "all"
        self._initial_sync(pair, entry, posts)
        self.settings.initial_sync = "skip"


def make_syncer(tmp, posts, state=None, coverage=None, **settings_kw):
    settings = Settings(
        channels=[ChannelPair("testentegal", "@testentegal")],
        bale_token="t",
        state_path=os.path.join(tmp, "state.json"),
        **settings_kw,
    )
    if state is None:
        state = State.load(settings.state_path)
    bale = FakeBale()
    eitaa = FakeEitaa(posts, coverage)
    syncer = SyncForTests(settings, state, eitaa=eitaa, bale=bale)
    return syncer, state, bale, eitaa


def processed_entry(state, last_seen, processed=None, initialized=True):
    entry = state.channel("testentegal", "@testentegal")
    entry["last_seen_id"] = last_seen
    entry["initialized"] = initialized
    entry["processed"] = processed or {}
    return entry


class PinSyncTests(unittest.TestCase):
    def _setup(self, tmp, posts, pinned_id, *, initial_sync="skip", rubika=True):
        pair = ChannelPair("testentegal", "@testentegal", "rubika-test-chat" if rubika else "")
        settings = Settings(
            channels=[pair], bale_token="bale-token", rubika_token="rubika-token" if rubika else "",
            state_path=os.path.join(tmp, "state.json"), initial_sync=initial_sync,
        )
        state = State.load(settings.state_path)
        eitaa = FakeEitaa(posts)
        eitaa.pinned_message_id = pinned_id
        bale = FakeBale()
        rubika_client = FakeRubika() if rubika else None
        syncer = Syncer(settings, state, eitaa=eitaa, bale=bale, rubika=rubika_client)
        return syncer, state, eitaa, bale, rubika_client, pair

    def test_existing_source_pin_is_baselined_without_forwarding_or_destination_changes(self):
        existing_pin = Post("testentegal", 5, text="PIN-SYNC-OLD-01: leave this alone")
        other = Post("testentegal", 6, text="Do not backfill this unpinned post")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, _eitaa, bale, rubika, pair = self._setup(
                tmp, [existing_pin, other], 5, initial_sync="skip"
            )
            syncer.run()
            entry = state.channel(pair.eitaa, pair.bale, pair.rubika)
            syncer.run()

        self.assertEqual(bale.sent, [])
        self.assertEqual(rubika.sent, [])
        self.assertEqual(bale.pins, [])
        self.assertEqual(rubika.pins, [])
        self.assertEqual(bale.unpins, [])
        self.assertEqual(rubika.unpins, [])
        self.assertTrue(entry["pin_sync"]["state_initialized"])
        self.assertEqual(entry["pin_sync"]["source_last_seen_id"], 5)
        self.assertIsNone(entry["pin_sync"]["active_source_id"])

    def test_replacing_preexisting_source_pin_only_mirrors_the_new_pin(self):
        old_post = Post("testentegal", 5, text="PIN-SYNC-OLD-02: never backfill")
        new_post = Post("testentegal", 6, text="PIN-SYNC-NEW-02: mirror this")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, _state, eitaa, bale, rubika, pair = self._setup(
                tmp, [old_post, new_post], 5, initial_sync="skip"
            )
            syncer.run()  # the old pin becomes baseline only
            eitaa.pinned_message_id = 6
            syncer.run()  # only this later pin change is propagated

        self.assertEqual([item[1]["text"] for item in bale.sent], [new_post.text])
        self.assertEqual([item[1]["text"] for item in rubika.sent], [new_post.text])
        self.assertEqual(bale.pins, [(pair.bale, 1, True)])
        self.assertEqual(rubika.pins, [(pair.rubika, "R1", True)])
        self.assertEqual(bale.unpins, [])
        self.assertEqual(rubika.unpins, [])

    def test_pin_created_after_baseline_is_forwarded_pinned_and_then_unpinned(self):
        posts = [Post("testentegal", 1, text="اول"), Post("testentegal", 2, text="دوم")]
        with tempfile.TemporaryDirectory() as tmp:
            syncer, _state, eitaa, bale, rubika, pair = self._setup(
                tmp, posts, None, initial_sync="skip"
            )
            syncer.run()  # establishes an empty-pin baseline
            eitaa.pinned_message_id = 1
            syncer.run()
            self.assertEqual([item[1]["text"] for item in bale.sent], ["اول"])
            self.assertEqual([item[1]["text"] for item in rubika.sent], ["اول"])
            self.assertEqual(bale.pins, [(pair.bale, 1, True)])
            self.assertEqual(rubika.pins, [(pair.rubika, "R1", True)])

            # Replacing a bridge-managed pin pins the new message, then removes
            # only the previous bridge-managed pin (not any pre-existing pin).
            eitaa.pinned_message_id = 2
            syncer.run()
            self.assertEqual(bale.pins, [(pair.bale, 1, True), (pair.bale, 2, True)])
            self.assertEqual(bale.unpins, [(pair.bale, 1)])
            self.assertEqual(rubika.pins, [(pair.rubika, "R1", True), (pair.rubika, "R2", True)])
            self.assertEqual(rubika.unpins, [(pair.rubika, "R1")])

            eitaa.pinned_message_id = None
            syncer.run()

        self.assertEqual(bale.unpins, [(pair.bale, 1), (pair.bale, 2)])
        self.assertEqual(rubika.unpins, [(pair.rubika, "R1"), (pair.rubika, "R2")])

    def test_new_pin_outside_read_window_is_fetched_and_forwarded(self):
        old_post = Post("testentegal", 5, text="PIN-SYNC-OLD-01: pin after activation")
        newest = Post("testentegal", 20, text="Latest unpinned post")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, _state, eitaa, bale, rubika, pair = self._setup(
                tmp, [newest], None, initial_sync="skip"
            )
            eitaa.hidden_posts[5] = old_post
            syncer.run()  # baseline is no pin
            eitaa.pinned_message_id = 5
            syncer.run()  # this is a new pin event, even though the post is old
        self.assertEqual([item[1]["text"] for item in bale.sent], [old_post.text])
        self.assertEqual([item[1]["text"] for item in rubika.sent], [old_post.text])
        self.assertEqual(bale.pins, [(pair.bale, 1, True)])
        self.assertEqual(rubika.pins, [(pair.rubika, "R1", True)])

    def test_pin_failure_retries_and_source_read_failure_never_unpins(self):
        post = Post("testentegal", 1, text="PIN-SYNC-RETRY-01")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, _state, eitaa, bale, _rubika, pair = self._setup(
                tmp, [post], None, rubika=False
            )
            syncer.run()  # establish baseline without any historical pin
            eitaa.pinned_message_id = 1
            bale.fail_pin = True
            syncer.run()
            self.assertNotIn("bale", syncer.state.channel(pair.eitaa, pair.bale)["pin_sync"])

            bale.fail_pin = False
            syncer.run()
            self.assertEqual(bale.pins, [(pair.bale, 1, True), (pair.bale, 1, True)])

            eitaa.pin_read_error = RuntimeError("temporary Eitaa read error")
            syncer.run()
        self.assertEqual(bale.unpins, [])
        self.assertEqual(syncer.state.channel(pair.eitaa, pair.bale)["pin_sync"]["active_source_id"], 1)

    def test_pin_sync_can_be_disabled(self):
        post = Post("testentegal", 1, text="PIN-SYNC-OFF-01")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, _state, _eitaa, bale, rubika, _pair = self._setup(tmp, [post], 1)
            syncer.settings.propagate_pins = False
            syncer.run()
        self.assertEqual(bale.pins, [])
        self.assertEqual(rubika.pins, [])
        self.assertEqual(bale.sent, [])
        self.assertEqual(rubika.sent, [])


# --------------------------------------------------------------------------
# 1) Text entities -> Bale Markdown
# --------------------------------------------------------------------------

class TextEntityTests(unittest.TestCase):
    def test_bold_and_italic_use_single_bale_markers(self):
        entities = [
            {"_": "messageEntityBold", "offset": 0, "length": 5},
            {"_": "messageEntityItalic", "offset": 6, "length": 5},
        ]
        self.assertEqual(render_tl_text("hello world", entities), "*hello* _world_")

    def test_unknown_entities_keep_their_text(self):
        text = "under strike code"
        entities = [
            {"_": "messageEntityUnderline", "offset": 0, "length": 5},
            {"_": "messageEntityStrike", "offset": 6, "length": 6},
            {"_": "messageEntityCode", "offset": 13, "length": 4},
        ]
        self.assertEqual(render_tl_text(text, entities), text)

    def test_pre_block_keeps_text_without_fence(self):
        text = "x = 1\ny = 2"
        entities = [{"_": "messageEntityPre", "offset": 0, "length": len(text), "language": "py"}]
        out = render_tl_text(text, entities)
        self.assertNotIn("```", out)
        self.assertIn("x = 1", out)

    def test_spoiler_and_blockquote_are_unwrapped(self):
        text = "secret quoted"
        entities = [
            {"_": "messageEntitySpoiler", "offset": 0, "length": 6},
            {"_": "messageEntityBlockquote", "offset": 7, "length": 6},
        ]
        self.assertEqual(render_tl_text(text, entities), text)

    def test_mention_and_hashtag_are_plain(self):
        text = "@chan #tag"
        entities = [
            {"_": "messageEntityMention", "offset": 0, "length": 5},
            {"_": "messageEntityHashtag", "offset": 6, "length": 4},
        ]
        self.assertEqual(render_tl_text(text, entities), text)

    def test_nested_bold_italic(self):
        text = "both"
        entities = [
            {"_": "messageEntityBold", "offset": 0, "length": 4},
            {"_": "messageEntityItalic", "offset": 0, "length": 4},
        ]
        out = render_tl_text(text, entities)
        self.assertIn("both", out)
        self.assertEqual(out.count("*"), 2)
        self.assertEqual(out.count("_"), 2)

    def test_text_url_still_becomes_a_link(self):
        text = "see docs now"
        entities = [{"_": "messageEntityTextUrl", "offset": 4, "length": 4, "url": "https://e.com/a"}]
        self.assertEqual(render_tl_text(text, entities), "see [docs](https://e.com/a) now")

    def test_html_page_reader_bold_italic_and_underline(self):
        html = (
            '<section class="etme_channel_history">'
            '<div class="etme_widget_message js-widget_message" data-post="demochan/1">'
            '<div class="etme_widget_message_bubble">'
            '<div class="etme_widget_message_text js-message_text">'
            'a <b>bold</b> <i>it</i> <u>under</u> <a href="https://e.com/x">link</a></div>'
            '</div></div></section>'
        )
        post = parse_channel_page(html, "demochan")[0]
        self.assertIn("*bold*", post.text)
        self.assertIn("_it_", post.text)
        self.assertIn("under", post.text)
        self.assertNotIn("<u>", post.text)
        self.assertIn("[link](https://e.com/x)", post.text)


# --------------------------------------------------------------------------
# 2) Media mapping
# --------------------------------------------------------------------------

class MediaMappingTests(unittest.TestCase):
    def test_audio_document(self):
        media = tl_document(
            [{"_": "documentAttributeAudio", "duration": 200, "title": "آهنگ", "performer": "خواننده"}],
            mime="audio/mpeg", name="song.mp3",
        )
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        item = post.media[0]
        self.assertEqual(item.kind, "audio")
        self.assertEqual(item.duration, 200)
        self.assertEqual(item.title, "آهنگ")
        self.assertEqual(item.performer, "خواننده")
        self.assertEqual(item.filename, "song.mp3")

    def test_voice_document(self):
        media = tl_document(
            [{"_": "documentAttributeAudio", "voice": True, "duration": 12}],
            mime="audio/ogg",
        )
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        self.assertEqual(post.media[0].kind, "voice")

    def test_animation_document(self):
        media = tl_document([{"_": "documentAttributeAnimated"}], mime="video/mp4", name="gif.mp4")
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        self.assertEqual(post.media[0].kind, "animation")

    def test_round_video_flag(self):
        media = tl_document([
            {"_": "documentAttributeVideo", "duration": 5, "w": 240, "h": 240, "round_message": True}
        ], mime="video/mp4", name="circle.mp4")
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        item = post.media[0]
        self.assertEqual(item.kind, "video")
        self.assertTrue(item.round_video)
        self.assertEqual((item.width, item.height), (240, 240))

    def test_location_media(self):
        media = {"_": "messageMediaGeo", "geo": {"_": "geoPoint", "lat": 35.7, "long": 51.4}}
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        item = post.media[0]
        self.assertEqual(item.kind, "location")
        self.assertAlmostEqual(item.latitude, 35.7)
        self.assertAlmostEqual(item.longitude, 51.4)

    def test_venue_media(self):
        media = {"_": "messageMediaVenue", "geo": {"lat": 1.0, "long": 2.0},
                 "title": "کافه", "address": "تهران"}
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        item = post.media[0]
        self.assertEqual(item.kind, "location")
        self.assertEqual(item.title, "کافه")
        self.assertEqual(item.filename, "تهران")

    def test_contact_media(self):
        media = {"_": "messageMediaContact", "phone_number": "+98912", "first_name": "علی",
                 "last_name": "رضایی"}
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        item = post.media[0]
        self.assertEqual(item.kind, "contact")
        self.assertEqual(item.phone, "+98912")
        self.assertEqual(item.first_name, "علی")
        self.assertEqual(item.last_name, "رضایی")

    def test_poll_media(self):
        media = {"_": "messageMediaPoll", "poll": {
            "question": "کدام؟",
            "answers": [{"text": "اول"}, {"text": "دوم"}],
        }}
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        item = post.media[0]
        self.assertEqual(item.kind, "poll")
        rendered = poll_text(item)
        self.assertIn("کدام؟", rendered)
        self.assertIn("اول", rendered)
        self.assertIn("دوم", rendered)

    def test_dice_is_reported_unsupported(self):
        media = {"_": "messageMediaDice", "value": 3, "emoticon": "🎲"}
        post = post_from_tl_message(tl_message(media=media), "testentegal")
        self.assertEqual(post.media, [])
        self.assertIn("dice", post.unsupported)

    def test_edit_date_and_grouped_id_are_captured(self):
        message = tl_message(edit_date=1766000099, grouped_id=777)
        post = post_from_tl_message(message, "testentegal")
        self.assertEqual(post.edit_date, 1766000099)
        self.assertEqual(post.grouped_id, 777)


# --------------------------------------------------------------------------
# 3) Delivery routing
# --------------------------------------------------------------------------

class DeliveryRoutingTests(unittest.TestCase):
    def _deliver(self, post, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [post], **kw)
            entry = processed_entry(state, 0)
            ok = syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post, force=True)
            return ok, bale, state, entry

    def test_audio_goes_to_send_audio(self):
        post = post_from_tl_message(tl_message(1, "آهنگ", media=tl_document(
            [{"_": "documentAttributeAudio", "duration": 10}], mime="audio/mpeg", name="a.mp3")),
            "testentegal")
        ok, bale, _, _ = self._deliver(post)
        self.assertTrue(ok)
        self.assertEqual([m for m, _ in bale.sent], ["sendAudio"])
        self.assertEqual(bale.sent[0][1]["caption"], "آهنگ")

    def test_voice_goes_to_send_voice(self):
        post = post_from_tl_message(tl_message(1, "", media=tl_document(
            [{"_": "documentAttributeAudio", "voice": True}], mime="audio/ogg")), "testentegal")
        ok, bale, _, _ = self._deliver(post)
        self.assertEqual([m for m, _ in bale.sent], ["sendVoice"])

    def test_animation_goes_to_send_animation(self):
        post = post_from_tl_message(tl_message(1, "گیف", media=tl_document(
            [{"_": "documentAttributeAnimated"}], mime="video/mp4", name="g.mp4")), "testentegal")
        ok, bale, _, _ = self._deliver(post)
        self.assertEqual([m for m, _ in bale.sent], ["sendAnimation"])

    def test_unsupported_audio_falls_back_to_document(self):
        post = post_from_tl_message(tl_message(1, "", media=tl_document(
            [{"_": "documentAttributeAudio", "duration": 10}], mime="audio/mpeg", name="a.mp3")),
            "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [post])
            bale.fail_methods.add("sendAudio")
            entry = processed_entry(state, 0)
            syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post, force=True)
        self.assertEqual([m for m, _ in bale.sent], ["sendAudio", "sendDocument"])

    def test_poll_is_sent_as_text_message(self):
        media = {"_": "messageMediaPoll", "poll": {"question": "سوال؟",
                                                  "answers": [{"text": "بله"}, {"text": "خیر"}]}}
        post = post_from_tl_message(tl_message(1, "", media=media), "testentegal")
        ok, bale, _, _ = self._deliver(post)
        self.assertEqual([m for m, _ in bale.sent], ["sendMessage"])
        self.assertIn("سوال؟", bale.sent[0][1]["text"])
        self.assertIn("بله", bale.sent[0][1]["text"])

    def test_location_is_sent_with_send_location(self):
        media = {"_": "messageMediaGeo", "geo": {"lat": 35.7, "long": 51.4}}
        post = post_from_tl_message(tl_message(1, "", media=media), "testentegal")
        ok, bale, _, _ = self._deliver(post)
        self.assertEqual([m for m, _ in bale.sent], ["sendLocation"])
        self.assertAlmostEqual(bale.sent[0][1]["latitude"], 35.7)

    def test_contact_is_sent_with_send_contact(self):
        media = {"_": "messageMediaContact", "phone_number": "+98912", "first_name": "علی",
                 "last_name": ""}
        post = post_from_tl_message(tl_message(1, "", media=media), "testentegal")
        ok, bale, _, _ = self._deliver(post)
        self.assertEqual([m for m, _ in bale.sent], ["sendContact"])
        self.assertEqual(bale.sent[0][1]["phone_number"], "+98912")
        self.assertIsNone(bale.sent[0][1]["last_name"])

    def test_bale_message_id_is_recorded_in_state(self):
        post = post_from_tl_message(tl_message(1, "سلام"), "testentegal")
        ok, bale, state, entry = self._deliver(post)
        record = entry["processed"]["1"]
        self.assertEqual(record["bale_primary"], 1)
        self.assertEqual(record["bale_ids"], [1])
        self.assertIn("fingerprint", record)

    def test_reply_resolves_to_the_forwarded_bale_message(self):
        post = post_from_tl_message(tl_message(2, "پاسخ", reply_to={"reply_to_msg_id": 1}),
                                    "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [post])
            entry = processed_entry(state, 1, processed={
                "1": {"status": "ok", "attempts": 0, "bale_ids": [42], "bale_primary": 42}
            })
            syncer._deliver(ChannelPair("testentegal", "@testentegal"), entry, post, force=True)
        self.assertEqual(bale.sent[0][1]["reply_to_message_id"], 42)


class RubikaDeliveryTests(unittest.TestCase):
    def _setup(self, tmp, post):
        syncer, state, bale, eitaa = make_syncer(tmp, [post])
        syncer.rubika = FakeRubika()
        pair = ChannelPair("testentegal", "@testentegal", "rubika-destination")
        return syncer, state, bale, eitaa, pair, syncer.rubika

    def test_text_is_sent_and_rubika_string_message_id_is_saved(self):
        post = Post("testentegal", 1, text="*سلام* [وب](https://example.com)")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            entry = processed_entry(state, 0)
            self.assertTrue(syncer._deliver(pair, entry, post, force=True))
        record = entry["processed"]["1"]
        self.assertEqual(rubika.sent[0][0], "sendMessage")
        self.assertEqual(rubika.sent[0][1]["text"], "سلام وب (https://example.com)")
        self.assertEqual(record["rubika_status"], "ok")
        self.assertEqual(record["rubika_primary"], "R1")
        self.assertEqual(record["rubika_ids"], ["R1"])

    def test_reply_is_attached_on_both_destinations_when_parent_was_sent(self):
        post = post_from_tl_message(
            tl_message(2, "پاسخ", reply_to={"reply_to_msg_id": 1}), "testentegal"
        )
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            entry = processed_entry(state, 1, processed={
                "1": {"status": "ok", "attempts": 0, "bale_ids": [42], "bale_primary": 42,
                      "rubika_status": "ok", "rubika_ids": ["parent-42"],
                      "rubika_primary": "parent-42"}
            })
            syncer._deliver(pair, entry, post, force=True)
        self.assertEqual(bale.sent[0][1]["reply_to_message_id"], 42)
        self.assertEqual(rubika.sent[0][1]["reply_to_message_id"], "parent-42")

    def test_reply_to_skipped_or_unforwarded_post_is_not_mapped(self):
        post = post_from_tl_message(
            tl_message(2, "پاسخ", reply_to={"reply_to_msg_id": 1}), "testentegal"
        )
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            entry = processed_entry(state, 1, processed={
                "1": {"status": "skipped", "attempts": 0, "bale_ids": [42],
                      "bale_primary": 42, "rubika_status": "skipped",
                      "rubika_ids": ["stale-id"], "rubika_primary": "stale-id"}
            })
            syncer._deliver(pair, entry, post, force=True)
        self.assertNotIn("reply_to_message_id", bale.sent[0][1])
        self.assertNotIn("reply_to_message_id", rubika.sent[0][1])

    def test_photo_uses_rubika_image_upload(self):
        post = Post("testentegal", 1, text="عکس", media=[
            MediaItem(kind="photo", data=b"image", filename="photo.jpg", mime="image/jpeg")
        ])
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            entry = processed_entry(state, 0)
            syncer._deliver(pair, entry, post, force=True)
        self.assertEqual(rubika.sent[0][0], "sendFile")
        self.assertEqual(rubika.sent[0][1]["file_type"], "Image")
        self.assertEqual(rubika.sent[0][1]["text"], "عکس")

    def test_undownloadable_rubika_media_gets_a_text_fallback(self):
        post = Post("testentegal", 1, text="توضیح", media=[
            MediaItem("photo", filename="missing.jpg", downloadable=False)
        ])
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            entry = processed_entry(state, 0)
            syncer._deliver(pair, entry, post, force=True)
        self.assertEqual([method for method, _ in rubika.sent], ["sendMessage", "sendMessage"])
        self.assertEqual(rubika.sent[0][1]["text"], "توضیح")
        self.assertIn("missing.jpg", rubika.sent[1][1]["text"])

    def test_location_contact_and_poll_are_preserved_for_rubika(self):
        post = Post("testentegal", 1, media=[
            MediaItem("location", latitude=35.7, longitude=51.4, title="پارک"),
            MediaItem("contact", phone="TEST-000", first_name="تست"),
            MediaItem("poll", poll={"question": "انتخاب؟", "options": ["اول", "دوم"]}),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            entry = processed_entry(state, 0)
            syncer._deliver(pair, entry, post, force=True)
        self.assertEqual([method for method, _ in rubika.sent],
                         ["sendLocation", "sendContact", "sendMessage"])
        self.assertEqual(rubika.sent[0][1]["latitude"], 35.7)
        self.assertEqual(rubika.sent[1][1]["phone_number"], "TEST-000")
        self.assertIn("انتخاب؟", rubika.sent[2][1]["text"])
        self.assertIn("اول", rubika.sent[2][1]["text"])

    def test_album_members_are_sent_as_separate_rubika_files(self):
        posts = [
            Post("testentegal", 10, text="کپشن", grouped_id=9, media=[
                MediaItem("photo", data=b"one", filename="one.jpg")
            ]),
            Post("testentegal", 11, grouped_id=9, media=[
                MediaItem("video", data=b"two", filename="two.mp4", mime="video/mp4")
            ]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, posts)
            syncer.rubika = FakeRubika()
            pair = ChannelPair("testentegal", "@testentegal", "rubika-destination")
            entry = processed_entry(state, 9, processed={
                "9": {"status": "ok", "attempts": 0, "bale_ids": [90], "bale_primary": 90}
            })
            syncer._deliver_group(pair, entry, posts)
        self.assertEqual([method for method, _ in syncer.rubika.sent], ["sendFile", "sendFile"])
        self.assertEqual([call[1]["file_type"] for call in syncer.rubika.sent], ["Image", "Video"])

    def test_rubika_media_caption_edit_replaces_the_file_message(self):
        old = Post("testentegal", 5, text="کپشن اول", media=[
            MediaItem("photo", data=b"same", filename="photo.jpg")
        ])
        new = Post("testentegal", 5, text="کپشن دوم", media=[
            MediaItem("photo", data=b"same", filename="photo.jpg")
        ])
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, old)
            syncer.settings.channels = [pair]
            syncer.settings.initial_sync = "all"
            syncer.run()
            old_id = state.channel(pair.eitaa, pair.bale, pair.rubika)["processed"]["5"]["rubika_primary"]
            eitaa.posts = [new]
            syncer.run()
        self.assertIn((pair.rubika, old_id), rubika.deletes)
        self.assertEqual([method for method, _ in rubika.sent], ["sendFile", "sendFile"])
        self.assertEqual(state.channel(pair.eitaa, pair.bale, pair.rubika)
                         ["processed"]["5"]["rubika_status"], "ok")

    def test_rubika_failure_retries_without_resending_successful_bale_post(self):
        post = Post("testentegal", 1, text="سلام")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            syncer.settings.channels = [pair]
            syncer.settings.initial_sync = "all"
            rubika.fail = True
            syncer.run()
            record = state.channel(pair.eitaa, pair.bale, pair.rubika)["processed"]["1"]
            self.assertEqual(record["status"], "ok")
            self.assertEqual(record["rubika_status"], "failed")
            rubika.fail = False
            syncer.run()
        self.assertEqual(len(bale.sent), 1)
        self.assertEqual(state.channel(pair.eitaa, pair.bale, pair.rubika)
                         ["processed"]["1"]["rubika_status"], "ok")
        self.assertEqual(syncer.stats["rubika_sent"], 1)

    def test_missing_rubika_token_does_not_block_bale_delivery(self):
        post = Post("testentegal", 1, text="فقط بله")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [post], initial_sync="all")
            pair = ChannelPair("testentegal", "@testentegal", "rubika-destination")
            syncer.settings.channels = [pair]
            syncer.run()
            record = state.channel(pair.eitaa, pair.bale, pair.rubika)["processed"]["1"]
        self.assertEqual([method for method, _ in bale.sent], ["sendMessage"])
        self.assertNotIn("rubika_status", record)
        self.assertEqual(syncer.stats["failed"], 0)

    def test_missing_rubika_token_does_not_fail_album_forwarding(self):
        posts = [
            Post("testentegal", 1, grouped_id=7, media=[
                MediaItem("photo", data=b"one", filename="one.jpg")
            ]),
            Post("testentegal", 2, grouped_id=7, media=[
                MediaItem("photo", data=b"two", filename="two.jpg")
            ]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, posts, initial_sync="all")
            pair = ChannelPair("testentegal", "@testentegal", "rubika-destination")
            syncer.settings.channels = [pair]
            syncer.run()
            entry = state.channel(pair.eitaa, pair.bale, pair.rubika)
        self.assertEqual([method for method, _ in bale.sent], ["sendMediaGroup"])
        self.assertEqual(syncer.stats["rubika_failed"], 0)
        self.assertNotIn("rubika_status", entry["processed"]["1"])

    def test_rubika_delivery_succeeds_when_bale_send_fails(self):
        post = Post("testentegal", 1, text="سلام")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, post)
            bale.fail_methods.add("sendMessage")
            entry = processed_entry(state, 0)
            self.assertFalse(syncer._deliver(pair, entry, post, force=True))
        record = entry["processed"]["1"]
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["rubika_status"], "ok")
        self.assertEqual([method for method, _ in rubika.sent], ["sendMessage"])

    def test_rubika_edit_propagates_while_bale_retry_is_still_failing(self):
        old = Post("testentegal", 5, text="نسخه اول")
        new = Post("testentegal", 5, text="نسخه تازه")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, old)
            syncer.settings.channels = [pair]
            syncer.settings.initial_sync = "all"
            bale.fail_methods.add("sendMessage")
            syncer.run()
            record = state.channel(pair.eitaa, pair.bale, pair.rubika)["processed"]["5"]
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["rubika_status"], "ok")
            eitaa.posts = [new]
            syncer.run()
        self.assertEqual([method for method, _ in rubika.sent], ["sendMessage"])
        self.assertEqual(rubika.edits[-1][1]["text"], "نسخه تازه")

    def test_text_edit_is_propagated_to_rubika(self):
        old = Post("testentegal", 5, text="قدیم")
        new = Post("testentegal", 5, text="جدید")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, old)
            syncer.settings.channels = [pair]
            syncer.settings.initial_sync = "all"
            syncer.run()
            eitaa.posts = [new]
            syncer.run()
        self.assertEqual(rubika.edits[0][0], "editMessageText")
        self.assertEqual(rubika.edits[0][1]["text"], "جدید")

    def test_deleted_eitaa_post_is_removed_from_rubika(self):
        keep = Post("testentegal", 5, text="می‌ماند")
        gone = Post("testentegal", 6, text="حذف")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, keep)
            syncer.settings.channels = [pair]
            syncer.settings.initial_sync = "all"
            eitaa.posts = [keep, gone]
            eitaa.last_fetch_coverage = 5
            syncer.run()
            entry = state.channel(pair.eitaa, pair.bale, pair.rubika)
            gone_rubika_id = entry["processed"]["6"]["rubika_primary"]
            rubika.deletes.clear()
            bale.deletes.clear()
            eitaa.posts = [keep]
            eitaa.last_fetch_coverage = 5
            eitaa.existing_ids = lambda _channel, _ids: set()
            syncer.run()
        self.assertIn((pair.rubika, gone_rubika_id), rubika.deletes)
        self.assertEqual(entry["processed"]["6"]["rubika_status"], "deleted")
        self.assertEqual(entry["processed"]["6"]["status"], "deleted")

    def test_failed_rubika_delete_retries_without_redeleting_bale(self):
        keep = Post("testentegal", 5, text="می‌ماند")
        gone = Post("testentegal", 6, text="حذف")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa, pair, rubika = self._setup(tmp, keep)
            syncer.settings.channels = [pair]
            syncer.settings.initial_sync = "all"
            eitaa.posts = [keep, gone]
            eitaa.last_fetch_coverage = 5
            syncer.run()
            entry = state.channel(pair.eitaa, pair.bale, pair.rubika)
            gone_rubika_id = entry["processed"]["6"]["rubika_primary"]

            rubika.fail_delete = True
            eitaa.posts = [keep]
            eitaa.last_fetch_coverage = 5
            eitaa.existing_ids = lambda _channel, _ids: set()
            syncer.run()
            self.assertEqual(entry["processed"]["6"]["rubika_status"], "delete_failed")

            rubika.fail_delete = False
            rubika.deletes.clear()
            bale.deletes.clear()
            syncer.run()
        self.assertIn((pair.rubika, gone_rubika_id), rubika.deletes)
        self.assertEqual(bale.deletes, [])
        self.assertEqual(entry["processed"]["6"]["rubika_status"], "deleted")


# --------------------------------------------------------------------------
# 4) Albums
# --------------------------------------------------------------------------

class AlbumTests(unittest.TestCase):
    def _album_posts(self):
        photo = {"_": "messageMediaPhoto", "photo": {
            "_": "photo", "id": 1, "access_hash": 1, "file_reference": b"r",
            "sizes": [{"_": "photoSize", "type": "x", "size": 100}]}}
        video = tl_document([{"_": "documentAttributeVideo", "duration": 4, "w": 320, "h": 240}],
                            mime="video/mp4", name="v.mp4")
        return [
            post_from_tl_message(tl_message(10, "کپشن آلبوم", media=photo, grouped_id=99), "testentegal"),
            post_from_tl_message(tl_message(11, "", media=photo, grouped_id=99), "testentegal"),
            post_from_tl_message(tl_message(12, "", media=video, grouped_id=99), "testentegal"),
        ]

    def test_album_posts_go_out_as_one_media_group(self):
        posts = self._album_posts()
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, posts, initial_sync="all")
            syncer.run()
            entry = state.channel("testentegal", "@testentegal")
        methods = [m for m, _ in bale.sent]
        self.assertEqual(methods, ["sendMediaGroup"])
        items = bale.sent[0][1]["items"]
        self.assertEqual([i["type"] for i in items], ["photo", "photo", "video"])
        self.assertEqual(items[0]["caption"], "کپشن آلبوم")
        self.assertNotIn("caption", items[1])
        self.assertEqual(items[2]["duration"], 4)
        for post_id in (10, 11, 12):
            self.assertEqual(entry["processed"][str(post_id)]["status"], "ok")
            self.assertEqual(entry["processed"][str(post_id)]["kind"], "album")
        ids = {entry["processed"][str(i)]["bale_primary"] for i in (10, 11, 12)}
        self.assertEqual(len(ids), 3)

    def test_reply_on_any_album_member_is_attached_to_the_album(self):
        posts = self._album_posts()
        posts[1].reply_to = 1
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, posts)
            entry = processed_entry(state, 1, processed={
                "1": {"status": "ok", "attempts": 0, "bale_ids": [77], "bale_primary": 77}
            })
            syncer._deliver_group(ChannelPair("testentegal", "@testentegal"), entry, posts)
        self.assertEqual(bale.sent[0][1]["reply_to_message_id"], 77)

    def test_long_album_caption_is_trimmed_and_follows_as_message(self):
        posts = self._album_posts()
        posts[0].text = "x" * (MAX_ALBUM_CAPTION_CHARS + 50)
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, posts, initial_sync="all")
            syncer.run()
            entry = state.channel("testentegal", "@testentegal")
        self.assertEqual([m for m, _ in bale.sent], ["sendMediaGroup", "sendMessage"])
        self.assertEqual(len(bale.sent[0][1]["items"][0]["caption"]), MAX_ALBUM_CAPTION_CHARS)
        self.assertEqual(bale.sent[1][1]["text"], "x" * 50)
        self.assertIn("text_ids", entry["processed"]["10"])

    def test_album_falls_back_to_single_messages(self):
        posts = self._album_posts()
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, posts, initial_sync="all")
            bale.fail_methods.add("sendMediaGroup")
            syncer.run()
            entry = state.channel("testentegal", "@testentegal")
        methods = [m for m, _ in bale.sent]
        self.assertEqual(methods, ["sendMediaGroup", "sendPhoto", "sendPhoto", "sendVideo"])
        self.assertEqual(entry["processed"]["10"]["kind"], "photo")

    def test_single_photo_with_grouped_id_still_goes_as_photo(self):
        photo = {"_": "messageMediaPhoto", "photo": {
            "_": "photo", "id": 1, "access_hash": 1, "file_reference": b"r",
            "sizes": [{"_": "photoSize", "type": "x", "size": 100}]}}
        post = post_from_tl_message(tl_message(10, "تنها", media=photo, grouped_id=99), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [post], initial_sync="all")
            syncer.run()
        self.assertEqual([m for m, _ in bale.sent], ["sendPhoto"])


# --------------------------------------------------------------------------
# 5) Edits
# --------------------------------------------------------------------------

class EditTests(unittest.TestCase):
    def _state_with(self, tmp, **record):
        state = State.load(os.path.join(tmp, "state.json"))
        base = {"status": "ok", "attempts": 0, "bale_ids": [55], "bale_primary": 55,
                "kind": "text", "text_ids": []}
        base.update(record)
        entry = processed_entry(state, 5, processed={"5": base})
        return state, entry

    def test_edited_text_is_propagated_with_edit_message_text(self):
        old = post_from_tl_message(tl_message(5, "متن قدیم"), "testentegal")
        new = post_from_tl_message(tl_message(5, "متن جدید", edit_date=1766000100), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            # first run stores the fingerprint + bale id of the old version
            syncer, state, bale, eitaa = make_syncer(tmp, [old])
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            entry = state.channel("testentegal", "@testentegal")
            # second run sees the edited version
            eitaa.posts = [new]
            syncer.run()
        self.assertEqual([m for m, _ in bale.edits], ["editMessageText"])
        self.assertEqual(bale.edits[0][1]["text"], "متن جدید")
        # only the first (old) run sent a message; the edit did not resend it
        self.assertEqual([m for m, _ in bale.sent], ["sendMessage"])
        self.assertEqual(entry["processed"]["5"]["edited_count"], 1)

    def test_edited_caption_is_propagated_with_edit_message_caption(self):
        photo = {"_": "messageMediaPhoto", "photo": {
            "_": "photo", "id": 1, "access_hash": 1, "file_reference": b"r",
            "sizes": [{"_": "photoSize", "type": "x", "size": 100}]}}
        old = post_from_tl_message(tl_message(5, "کپشن قدیم", media=photo), "testentegal")
        new = post_from_tl_message(tl_message(5, "کپشن جدید", media=photo), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [old])
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            eitaa.posts = [new]
            syncer.run()
        self.assertEqual([m for m, _ in bale.edits], ["editMessageCaption"])
        self.assertEqual(bale.edits[0][1]["caption"], "کپشن جدید")
        self.assertEqual(bale.deletes, [])

    def test_edit_that_changes_media_deletes_and_resends(self):
        old = post_from_tl_message(tl_message(5, "متن"), "testentegal")
        photo = {"_": "messageMediaPhoto", "photo": {
            "_": "photo", "id": 1, "access_hash": 1, "file_reference": b"r",
            "sizes": [{"_": "photoSize", "type": "x", "size": 100}]}}
        new = post_from_tl_message(tl_message(5, "متن", media=photo), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [old])
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            old_id = state.channel("testentegal", "@testentegal")["processed"]["5"]["bale_primary"]
            bale.sent.clear()
            eitaa.posts = [new]
            syncer.run()
        self.assertEqual(bale.deletes, [("@testentegal", old_id)])
        self.assertEqual([m for m, _ in bale.sent], ["sendPhoto"])
        record = state.channel("testentegal", "@testentegal")["processed"]["5"]
        self.assertEqual(record["status"], "ok")
        self.assertNotEqual(record["bale_primary"], old_id)

    def test_long_text_is_chunked_and_every_id_is_tracked(self):
        long_post = post_from_tl_message(tl_message(5, "x" * 5000), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [long_post])
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            entry = state.channel("testentegal", "@testentegal")
            record = entry["processed"]["5"]
            self.assertEqual(len(record["bale_ids"]), 2)
            self.assertEqual(len(record["text_ids"]), 2)
            short = post_from_tl_message(tl_message(5, "کوتاه شد"), "testentegal")
            eitaa.posts = [short]
            bale.edits.clear()
            syncer.run()
        self.assertEqual([m for m, _ in bale.edits], ["editMessageText"])
        self.assertEqual(bale.edits[0][1]["text"], "کوتاه شد")
        # the stale second chunk is gone and the record now lists one message
        self.assertEqual(len(bale.deletes), 1)
        record = entry["processed"]["5"]
        self.assertEqual(len(record["bale_ids"]), 1)
        self.assertEqual(record["text_ids"], [])

    def test_long_media_caption_remainder_is_chunked_and_tracked(self):
        photo = {"_": "messageMediaPhoto", "photo": {
            "_": "photo", "id": 1, "access_hash": 1, "file_reference": b"r",
            "sizes": [{"_": "photoSize", "type": "x", "size": 100}]}}
        post = post_from_tl_message(tl_message(5, "y" * 9000, media=photo), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [post])
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            entry = state.channel("testentegal", "@testentegal")
        record = entry["processed"]["5"]
        self.assertEqual(bale.sent[0][0], "sendPhoto")
        self.assertEqual(len(bale.sent[0][1]["caption"]), 4096)
        # 9000 - 4096 = 4904 remaining → two more messages (4096 + 808)
        self.assertEqual([m for m, _ in bale.sent[1:]], ["sendMessage", "sendMessage"])
        self.assertEqual(len(record["text_ids"]), 2)
        self.assertEqual(len(record["bale_ids"]), 3)

    def test_legacy_record_without_fingerprint_is_adopted_silently(self):
        post = post_from_tl_message(tl_message(5, "متن"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [post])
            entry = processed_entry(state, 5, processed={
                "5": {"status": "ok", "attempts": 0}
            })
            syncer.run()
        self.assertEqual(bale.edits, [])
        self.assertEqual(bale.sent, [])
        self.assertIn("fingerprint", entry["processed"]["5"])

    def test_edit_propagation_can_be_disabled(self):
        old = post_from_tl_message(tl_message(5, "قدیم"), "testentegal")
        new = post_from_tl_message(tl_message(5, "جدید"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [old], propagate_edits=False)
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            eitaa.posts = [new]
            syncer.run()
        self.assertEqual(bale.edits, [])


# --------------------------------------------------------------------------
# 6) Deletes
# --------------------------------------------------------------------------

class DeletingVerificationTests(unittest.TestCase):
    """The account reader is asked before anything is deleted on Bale."""

    def _run(self, alive_ids):
        keep = post_from_tl_message(tl_message(5, "می‌ماند"), "testentegal")
        gone = post_from_tl_message(tl_message(6, "حذف"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [keep, gone])
            eitaa.existing_ids = lambda channel, ids: set(alive_ids) if alive_ids is not None else None
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            entry = state.channel("testentegal", "@testentegal")
            gone_id = entry["processed"]["6"]["bale_primary"]
            bale.deletes.clear()
            eitaa.posts = [keep]
            eitaa.last_fetch_coverage = 5
            syncer.run()
        return bale, entry, gone_id

    def test_missing_post_confirmed_by_the_reader_is_deleted(self):
        bale, entry, gone_id = self._run(alive_ids=set())
        self.assertEqual(bale.deletes, [("@testentegal", gone_id)])
        self.assertEqual(entry["processed"]["6"]["status"], "deleted")

    def test_post_still_present_is_not_deleted(self):
        bale, entry, _ = self._run(alive_ids={6})
        self.assertEqual(bale.deletes, [])
        self.assertEqual(entry["processed"]["6"]["status"], "ok")

    def test_unverifiable_lookup_deletes_nothing(self):
        bale, entry, _ = self._run(alive_ids=None)
        self.assertEqual(bale.deletes, [])
        self.assertEqual(entry["processed"]["6"]["status"], "ok")

    def test_reader_exception_deletes_nothing(self):
        keep = post_from_tl_message(tl_message(5, "می‌ماند"), "testentegal")
        gone = post_from_tl_message(tl_message(6, "حذف"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [keep, gone])
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))

            def boom(channel, ids):
                raise RuntimeError("getMessages unavailable")

            eitaa.existing_ids = boom
            eitaa.posts = [keep]
            eitaa.last_fetch_coverage = 5
            syncer.run()
        self.assertEqual(bale.deletes, [])
        self.assertEqual(state.channel("testentegal", "@testentegal")
                         ["processed"]["6"]["status"], "ok")


class DeleteTests(unittest.TestCase):
    def test_deleted_post_is_removed_from_bale(self):
        keep = post_from_tl_message(tl_message(5, "می‌ماند"), "testentegal")
        gone = post_from_tl_message(tl_message(6, "حذف می‌شود"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [keep, gone])
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            entry = state.channel("testentegal", "@testentegal")
            gone_id = entry["processed"]["6"]["bale_primary"]
            # Eitaa now returns only post 5 → post 6 was deleted
            eitaa.posts = [keep]
            eitaa.last_fetch_coverage = 5
            syncer.run()
        self.assertIn(("@testentegal", gone_id), bale.deletes)
        self.assertEqual(entry["processed"]["6"]["status"], "deleted")
        self.assertEqual(entry["processed"]["5"]["status"], "ok")

    def test_delete_propagation_can_be_disabled(self):
        keep = post_from_tl_message(tl_message(5, "می‌ماند"), "testentegal")
        gone = post_from_tl_message(tl_message(6, "حذف"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [keep, gone],
                                                      propagate_deletes=False)
            syncer._sync_pair_initial(ChannelPair("testentegal", "@testentegal"))
            eitaa.posts = [keep]
            eitaa.last_fetch_coverage = 5
            syncer.run()
        self.assertEqual(bale.deletes, [])
        self.assertEqual(state.channel("testentegal", "@testentegal")
                         ["processed"]["6"]["status"], "ok")

    def test_post_outside_the_covered_range_is_not_deleted(self):
        keep = post_from_tl_message(tl_message(5, "می‌ماند"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [keep])
            entry = state.channel("testentegal", "@testentegal")
            entry["initialized"] = True
            entry["last_seen_id"] = 10
            entry["processed"] = {"3": {"status": "ok", "attempts": 0, "bale_ids": [77]}}
            eitaa.posts = [keep]
            eitaa.last_fetch_coverage = 4  # post 3 is older than the read window
            syncer.run()
        self.assertEqual(bale.deletes, [])
        self.assertEqual(entry["processed"]["3"]["status"], "ok")

    def test_edit_window_widens_the_read_range(self):
        keep = post_from_tl_message(tl_message(50, "x"), "testentegal")
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [keep], edit_window=20)
            entry = processed_entry(state, 60)
            stop = syncer._stop_at_id(entry)
        self.assertEqual(stop, 40)

    def test_failed_rubika_delivery_extends_history_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [], edit_window=5)
            entry = processed_entry(state, 100, processed={
                "40": {"status": "ok", "attempts": 0, "rubika_status": "failed",
                       "rubika_attempts": 1},
            })
            self.assertEqual(syncer._stop_at_id(entry), 39)

    def test_edit_window_zero_without_propagation(self):
        with tempfile.TemporaryDirectory() as tmp:
            syncer, state, bale, eitaa = make_syncer(tmp, [], propagate_edits=False,
                                                      propagate_deletes=False)
            entry = processed_entry(state, 60)
            self.assertEqual(syncer._stop_at_id(entry), 60)


# --------------------------------------------------------------------------
# 6b) Account reader: deleted-post detection
# --------------------------------------------------------------------------

class AccountDeleteDetectionTests(unittest.TestCase):
    def _client(self, tmp, cli):
        from eitaa2bale.eitaa_account import AccountEitaaClient
        session_path = os.path.join(tmp, "eitaa_session.json")
        Path(session_path).write_text(json.dumps(
            {"token": "TOK", "imei": "abc__web", "phone_number": "98912"}), encoding="utf-8")
        client = AccountEitaaClient(session_path)

        async def fake_create():
            return cli

        client._create_client = fake_create  # type: ignore[method-assign]
        return client

    def test_message_empty_counts_as_deleted_and_keeps_coverage(self):
        class FakeMessagesSvc:
            def __init__(self):
                self.calls = []

            async def history(self, peer, *, limit=50, offset_id=0, **kw):
                self.calls.append(offset_id)
                return {
                    "_": "messages.messages",
                    "messages": [
                        tl_message(12, "موجود"),
                        {"_": "messageEmpty", "id": 11},
                        tl_message(10, "موجود"),
                    ],
                    "chats": [], "users": [],
                }

        class FakeMsgClient:
            def __init__(self):
                self.messages = FakeMessagesSvc()

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, FakeMsgClient())
            posts = client.fetch_latest("testentegal", limit_pages=1)
            coverage = client.last_fetch_coverage
            client.close()
        self.assertEqual([p.id for p in posts], [10, 12])
        self.assertEqual(coverage, 10)

    def test_existing_ids_uses_channels_get_messages(self):
        class FakePeers:
            async def resolve(self, peer):
                return {"_": "inputPeerChannel", "channel_id": 5, "access_hash": 9}

        class FakeCli2:
            def __init__(self):
                self.peers = FakePeers()
                self.invoked = []

            async def invoke(self, method, params=None, **kw):
                self.invoked.append((method, params))
                return {"_": "messages.messages", "messages": [
                    {"_": "message", "id": 6},
                    {"_": "messageEmpty", "id": 7},
                ], "chats": [], "users": []}

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cli = FakeCli2()
            client = self._client(tmp, cli)
            alive = client.existing_ids("testentegal", [6, 7, 8])
            client.close()
        # 6 exists, 7 is messageEmpty (deleted), 8 was not mentioned → kept
        self.assertEqual(alive, {6, 8})
        self.assertEqual(cli.invoked[0][0], "channels.getMessages")
        self.assertEqual(cli.invoked[0][1]["channel"],
                         {"_": "inputChannel", "channel_id": 5, "access_hash": 9})
        self.assertEqual([i["id"] for i in cli.invoked[0][1]["id"]], [6, 7, 8])

    def test_existing_ids_falls_back_to_messages_get_messages(self):
        class FakeCli3:
            def __init__(self):
                self.invoked = []

            async def invoke(self, method, params=None, **kw):
                self.invoked.append(method)
                return {"_": "messages.messages", "messages": [
                    {"_": "message", "id": 6},
                ], "chats": [], "users": []}

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cli = FakeCli3()
            client = self._client(tmp, cli)
            alive = client.existing_ids("testentegal", [6, 7])
            client.close()
        self.assertEqual(alive, {6, 7})
        self.assertEqual(cli.invoked[0], "messages.getMessages")

    def test_pinned_message_id_uses_channel_full(self):
        class FakePeers:
            async def resolve(self, peer):
                return {"_": "inputPeerChannel", "channel_id": 5, "access_hash": 9}

        class FakePinCli:
            def __init__(self):
                self.peers = FakePeers()
                self.invoked = []

            async def invoke(self, method, params=None, **kw):
                self.invoked.append((method, params))
                return {"_": "messages.chatFull", "full_chat": {
                    "_": "channelFull", "pinned_msg_id": 42,
                }}

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cli = FakePinCli()
            client = self._client(tmp, cli)
            pin_id = client.get_pinned_message_id("testentegal")
            client.close()
        self.assertEqual(pin_id, 42)
        self.assertEqual(cli.invoked[0][0], "channels.getFullChannel")
        self.assertEqual(cli.invoked[0][1], {
            "channel": {"_": "inputChannel", "channel_id": 5, "access_hash": 9},
        })

    def test_missing_pinned_message_id_means_channel_is_unpinned(self):
        class FakePeers:
            async def resolve(self, peer):
                return {"_": "inputPeerChannel", "channel_id": 5, "access_hash": 9}

        class FakePinCli:
            peers = FakePeers()

            async def invoke(self, method, params=None, **kw):
                return {"_": "messages.chatFull", "full_chat": {"_": "channelFull"}}

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, FakePinCli())
            pin_id = client.get_pinned_message_id("testentegal")
            client.close()
        self.assertIsNone(pin_id)

    def test_fetch_post_by_id_reads_an_older_channel_post(self):
        class FakePeers:
            async def resolve(self, peer):
                return {"_": "inputPeerChannel", "channel_id": 5, "access_hash": 9}

        class FakePinCli:
            def __init__(self):
                self.peers = FakePeers()
                self.invoked = []

            async def invoke(self, method, params=None, **kw):
                self.invoked.append((method, params))
                return {"_": "messages.messages", "messages": [
                    tl_message(4, "پست سنجاق‌شده"),
                ], "chats": [], "users": []}

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cli = FakePinCli()
            client = self._client(tmp, cli)
            post = client.fetch_post("testentegal", 4)
            client.close()
        self.assertIsNotNone(post)
        self.assertEqual(post.id, 4)
        self.assertEqual(post.text, "پست سنجاق‌شده")
        self.assertEqual(cli.invoked[0][0], "channels.getMessages")
        self.assertEqual(cli.invoked[0][1]["id"], [{"_": "inputMessageID", "id": 4}])


# --------------------------------------------------------------------------
# 7) Bale client additions
# --------------------------------------------------------------------------

class BaleClientFeatureTests(unittest.TestCase):
    def _client(self):
        client = BaleClient("T")
        captured = []

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"ok": True, "result": {"message_id": 9}}).encode()

        def fake_urlopen(req, timeout=None):
            captured.append({"url": req.full_url, "body": req.data,
                             "ctype": req.headers.get("Content-type")})
            return FakeResp()

        return client, captured, mock.patch("urllib.request.urlopen", fake_urlopen)

    def test_media_group_lifts_files_to_attach_urls(self):
        client, captured, patcher = self._client()
        with patcher:
            client.send_media_group("@chan", [
                {"type": "photo", "data": b"JPEG", "filename": "a.jpg", "caption": "اول"},
                {"type": "video", "data": b"MP4", "filename": "b.mp4", "duration": 7},
            ])
        req = captured[0]
        self.assertTrue(req["url"].endswith("/botT/sendMediaGroup"))
        body = req["body"]
        self.assertIn(b'name="media"', body)
        self.assertIn(b"attach://file0", body)
        self.assertIn(b"attach://file1", body)
        self.assertIn(b'name="file0"; filename="a.jpg"', body)
        self.assertIn(b'name="file1"; filename="b.mp4"', body)
        self.assertIn(b'"type":"video"', body)
        self.assertIn(b'"duration":7', body)

    def test_album_caption_is_capped_at_the_input_media_limit(self):
        client, captured, patcher = self._client()
        with patcher:
            client.send_media_group("@chan", [
                {"type": "photo", "data": b"J", "filename": "a.jpg", "caption": "x" * 5000},
            ])
        body = captured[0]["body"].decode("utf-8", "replace")
        media_json = body.split('name="media"', 1)[1].split("\r\n\r\n", 1)[1].split("\r\n", 1)[0]
        entries = json.loads(media_json)
        self.assertEqual(len(entries[0]["caption"]), MAX_ALBUM_CAPTION_CHARS)

    def test_edit_and_delete_methods(self):
        client, captured, patcher = self._client()
        with patcher:
            client.edit_message_text("@chan", 5, "جدید")
            client.edit_message_caption("@chan", 5, "کپشن")
            client.delete_message("@chan", 5)
            client.pin_chat_message("@chan", 5)
            client.unpin_chat_message("@chan", 5)
        self.assertTrue(captured[0]["url"].endswith("/botT/editMessageText"))
        self.assertEqual(json.loads(captured[0]["body"]),
                         {"chat_id": "@chan", "message_id": 5, "text": "جدید"})
        self.assertTrue(captured[1]["url"].endswith("/botT/editMessageCaption"))
        self.assertEqual(json.loads(captured[1]["body"]),
                         {"chat_id": "@chan", "message_id": 5, "caption": "کپشن"})
        self.assertTrue(captured[2]["url"].endswith("/botT/deleteMessage"))
        self.assertEqual(json.loads(captured[2]["body"]),
                         {"chat_id": "@chan", "message_id": 5})
        self.assertTrue(captured[3]["url"].endswith("/botT/pinChatMessage"))
        self.assertEqual(json.loads(captured[3]["body"]), {
            "chat_id": "@chan", "message_id": 5, "disable_notification": True,
        })
        self.assertTrue(captured[4]["url"].endswith("/botT/unpinChatMessage"))
        self.assertEqual(json.loads(captured[4]["body"]), {"chat_id": "@chan", "message_id": 5})

    def test_location_and_contact(self):
        client, captured, patcher = self._client()
        with patcher:
            client.send_location("@chan", 35.7, 51.4)
            client.send_contact("@chan", "+98912", "علی", "رضایی")
        self.assertTrue(captured[0]["url"].endswith("/botT/sendLocation"))
        self.assertEqual(json.loads(captured[0]["body"]),
                         {"chat_id": "@chan", "latitude": 35.7, "longitude": 51.4})
        self.assertTrue(captured[1]["url"].endswith("/botT/sendContact"))
        self.assertEqual(json.loads(captured[1]["body"]),
                         {"chat_id": "@chan", "phone_number": "+98912",
                          "first_name": "علی", "last_name": "رضایی"})

    def test_animation_audio_voice_sticker_use_their_fields(self):
        client, captured, patcher = self._client()
        with patcher:
            client.send_animation("@chan", b"G", "g.mp4")
            client.send_audio("@chan", b"A", "a.mp3")
            client.send_voice("@chan", b"V", "v.ogg")
            client.send_sticker("@chan", b"S", "s.webp")
        urls = [c["url"].rsplit("/", 1)[-1] for c in captured]
        self.assertEqual(urls, ["sendAnimation", "sendAudio", "sendVoice", "sendSticker"])
        self.assertIn(b'name="animation"', captured[0]["body"])
        self.assertIn(b'name="audio"', captured[1]["body"])
        self.assertIn(b'name="voice"', captured[2]["body"])
        self.assertIn(b'name="sticker"', captured[3]["body"])


# --------------------------------------------------------------------------
# 8) Config switches
# --------------------------------------------------------------------------

class ConfigFeatureTests(unittest.TestCase):
    def test_defaults_enable_edit_and_delete_propagation(self):
        settings = Settings(channels=[ChannelPair("a", "@b")], bale_token="t")
        self.assertTrue(settings.propagate_edits)
        self.assertTrue(settings.propagate_deletes)
        self.assertTrue(settings.propagate_pins)
        self.assertEqual(settings.edit_window, 20)

    def test_env_overrides(self):
        with mock.patch.dict(os.environ, {
            "PROPAGATE_EDITS": "0", "PROPAGATE_DELETES": "false", "PROPAGATE_PINS": "0",
            "EDIT_WINDOW": "7", "BALE_BOT_TOKEN": "t", "RUBIKA_BOT_TOKEN": "rt",
        }):
            settings = load_settings("does-not-exist.json")
        self.assertFalse(settings.propagate_edits)
        self.assertFalse(settings.propagate_deletes)
        self.assertFalse(settings.propagate_pins)
        self.assertEqual(settings.edit_window, 7)
        self.assertEqual(settings.rubika_token, "rt")

    def test_missing_optional_rubika_secret_does_not_block_bale(self):
        settings = Settings(
            channels=[ChannelPair("a", "@b", "rubika-chat")],
            bale_token="bale-token",
        )
        settings.validate()


if __name__ == "__main__":
    unittest.main()
